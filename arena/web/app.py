"""
Flask web backend for Arena.ai desktop client.
Serves the web UI and proxies chat requests to arena.ai.
"""

import copy
import difflib
import hashlib
import hmac
import json
import logging
import mimetypes
import os
import queue
import secrets
import sys
import threading
import time
import webbrowser
from pathlib import Path
from urllib.parse import urlparse

import requests
from flask import (
    Flask,
    Response,
    jsonify,
    request,
    send_file,
    stream_with_context,
)

# Add parent to path for arena imports
sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))

import base64
import codecs
import functools
import html
import http.server
import io
import re
import shutil
import sqlite3
import subprocess
import tempfile
import urllib.parse
import uuid
from datetime import datetime, timezone

from arena import google_http, providers
from arena import terminal as pty_terminal
from arena.api import ArenaClient, fetch_cookies_via_cdp
from arena.auth import parse_cookie_input
from arena.config import (
    BASE_URL,
    CHATS_DIR,
    CONFIG_DIR,
    COOKIE_FILE,
    _cfg_lock,
    atomic_write_text,
    ensure_config_dir,
    load_config,
    save_config,
)
from arena.deep_links import parse_deep_link
from arena.models import (
    ORG_COLOR_MAP,
    get_auto_agent_model,
    get_models_for_modality,
    model_can_receive_attachment,
    model_input_support,
    sync_models,
)


def _decrypt_cookie_val(enc: bytes, key: bytes):
    if len(enc) < 16:
        return None
    if enc[:3] in (b'v10', b'v11', b'v20'):
        return _decrypt_linux_cookie_cbc(enc, key)
    return None


def _decrypt_linux_cookie_cbc(enc: bytes, key: bytes):
    """Decrypt a Linux Chromium v10/v11 cookie (AES-128-CBC, 16-byte space IV).

    Real Chromium writes ``b"v10" + ciphertext`` encrypted with IV ``b" " * 16``
    and PKCS#7 padding; Chromium 130+ also prepends a 32-byte SHA-256 host-key
    digest to the plaintext.  If a synthetic blob prefixed the 16-byte space IV
    explicitly (``b"v10" + b" "*16 + ciphertext``), fall back to that slice.
    """
    if len(enc) < 3 + 16:
        return None
    try:
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        def _try_cbc(iv: bytes, ct: bytes):
            if not ct or len(ct) % 16 != 0:
                return None
            decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
            data = decryptor.update(ct) + decryptor.finalize()
            if not data:
                return None
            pad = data[-1]
            if not (1 <= pad <= 16) or data[-pad:] != bytes([pad]) * pad:
                return None
            plain = data[:-pad]
            # Chromium 130+ prepends a 32-byte SHA-256 domain digest before the
            # cookie value when DB version >= 24.
            if len(plain) > 32:
                try:
                    head_text = plain[:32].decode('utf-8')
                    head_printable = all(32 <= ord(ch) <= 126 for ch in head_text)
                except UnicodeDecodeError:
                    head_printable = False
                if not head_printable:
                    try:
                        return plain[32:].decode('utf-8')
                    except UnicodeDecodeError:
                        pass
            try:
                return plain.decode('utf-8')
            except UnicodeDecodeError:
                return None

        # Standard Linux Chromium layout: fixed 16-byte space IV, ciphertext at [3:].
        space_iv = b' ' * 16
        if enc[3:19] == space_iv and len(enc) >= 3 + 16 + 16:
            legacy = _try_cbc(space_iv, enc[19:])
            if legacy is not None:
                return legacy
        result = _try_cbc(space_iv, enc[3:])
        if result is not None:
            return result
        if len(enc) >= 3 + 16 + 16:
            return _try_cbc(enc[3:19], enc[19:])
        return None
    except Exception:
        return None


def _derive_linux_chromium_key(password: bytes):
    try:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
        return PBKDF2HMAC(algorithm=hashes.SHA1(), length=16, salt=b'saltysalt',
                          iterations=1).derive(password)
    except Exception:
        return None


def _linux_chromium_key():
    """Chromium's fallback Linux key (used when no keyring password applies)."""
    return _derive_linux_chromium_key(b'peanuts')


def _linux_chromium_keyring_password(browser_name: str) -> bytes | None:
    """Query Linux Secret Service (GNOME Keyring / KWallet) for a browser's
    Safe Storage password via ``secret-tool`` so v11 cookies can be decrypted."""
    tool = shutil.which("secret-tool")
    if not tool:
        return None
    app_map = {
        "chrome": ("chrome", "Chrome Safe Storage"),
        "chrome-flatpak": ("chrome", "Chrome Safe Storage"),
        "chromium": ("chromium", "Chromium Safe Storage"),
        "brave": ("brave", "Brave Safe Storage"),
        "brave-flatpak": ("brave", "Brave Safe Storage"),
        "edge": ("microsoft-edge", "Microsoft Edge Safe Storage"),
        "vivaldi": ("vivaldi", "Vivaldi Safe Storage"),
    }
    app_key, _label = app_map.get(browser_name, (browser_name, ""))
    try:
        proc = subprocess.run(
            [tool, "lookup", "application", app_key],
            capture_output=True, text=True, timeout=3,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().encode("utf-8")
    except Exception:
        pass
    return None


def _linux_chromium_keys(browser_name: str = "") -> list:
    """Return candidate Linux Chromium AES-128 keys: keyring key (v11) + fallback (v10)."""
    keys = []
    if browser_name:
        pw = _linux_chromium_keyring_password(browser_name)
        if pw:
            k = _derive_linux_chromium_key(pw)
            if k:
                keys.append(k)
    fallback = _linux_chromium_key()
    if fallback and fallback not in keys:
        keys.append(fallback)
    return keys


def _browser_user_data_dirs():
    """Linux Chromium-family profile directories."""
    home = Path.home()
    config = Path(os.environ.get('XDG_CONFIG_HOME') or home / '.config')
    flatpak = home / '.var' / 'app'
    return {
        'chrome': str(config / 'google-chrome'),
        'chromium': str(config / 'chromium'),
        'brave': str(config / 'BraveSoftware' / 'Brave-Browser'),
        'edge': str(config / 'microsoft-edge'),
        'vivaldi': str(config / 'vivaldi'),
        'chrome-flatpak': str(flatpak / 'com.google.Chrome' / 'config' / 'google-chrome'),
        'brave-flatpak': str(flatpak / 'com.brave.Browser' / 'config' / 'BraveSoftware' / 'Brave-Browser'),
    }


def _extract_browser_cookies():
    for name, ud in _browser_user_data_dirs().items():
        if not os.path.isdir(ud):
            continue
        r = _try_chromium_cookies(ud, browser_name=name)
        if r:
            return r
    return None


def _try_chromium_cookies(ud, browser_name: str = ""):
    keys = _linux_chromium_keys(browser_name)
    if not keys:
        return None

    for profile in ['Default'] + [f'Profile {i}' for i in range(1, 6)]:
        cdb = os.path.join(ud, profile, 'Cookies')
        if not os.path.isfile(cdb):
            continue
        tmp = tempfile.NamedTemporaryFile(suffix='.db', delete=False).name
        try:
            shutil.copy2(cdb, tmp)
            conn = sqlite3.connect(tmp)
            rows = conn.execute(
                "SELECT name, encrypted_value FROM cookies "
                "WHERE host_key = 'arena.ai' OR host_key = '.arena.ai' OR host_key LIKE '%.arena.ai'"
            ).fetchall()
            conn.close()
        except Exception:
            continue
        finally:
            try:
                os.unlink(tmp)
            except Exception:
                pass

        cookies = {}
        for cname, cval in rows:
            if cval and len(cval) > 3:
                for key in keys:
                    v = _decrypt_cookie_val(cval, key)
                    if v:
                        cookies[cname] = v
                        break
        if 'arena-auth-prod-v1.0' in cookies:
            return '; '.join(f'{k}={v}' for k, v in cookies.items())
    return None

def _find_preview_url(val):
    if isinstance(val, dict):
        for k in ("sandboxUrl", "previewUrl", "deploymentUrl", "deployUrl", "webUrl"):
            if k in val and isinstance(val[k], str) and val[k].startswith("http"):
                return val[k]
        for v in val.values():
            r = _find_preview_url(v)
            if r:
                return r
    elif isinstance(val, list):
        for item in val:
            r = _find_preview_url(item)
            if r:
                return r
    return None


from arena import (
    agent,
    browser_agent,
    components,
    connectors,
    contracts,
    crypto,
    history_sync,
    native_agent,
    permissions,
    skills,
    workspace,
)
from arena.api import generate_uuidv7
from arena.auth import get_clipboard_text
from arena.engine import ENGINE
from arena.gateway import GatewayManager
from arena.native_subagents import NativeSubagentPool

_overrides = contracts.load_overrides()
MODE_API_MAP = dict(contracts.UI_MODES)
MODALITY_API_MAP = dict(contracts.UI_MODALITIES)
VALID_API_MODES = contracts.API_MODES
VALID_API_MODALITIES = ("chat", "webdev", "search", "image", "video")
BROKER = permissions.PermissionBroker()
CONNECTORS = connectors.ConnectorManager(lambda: _panel_workspace_root())
TERMINAL_MANAGER = pty_terminal.TerminalManager()
_stop = threading.Event()
_generation_lock = threading.Lock()
_active_generations = 0
_active_chat_ids: set = set()
_chat_stops: dict = {}
_chat_setup_lock = threading.Lock()
_chat_file_lock = threading.RLock()
_last_webdev: dict = {}


def _generation_started(chat_id: str = None) -> None:
    global _active_generations
    with _generation_lock:
        _active_generations += 1
        if chat_id:
            _active_chat_ids.add(str(chat_id))


def _generation_finished(chat_id: str = None) -> None:
    global _active_generations
    with _generation_lock:
        _active_generations = max(0, _active_generations - 1)
        if chat_id:
            _active_chat_ids.discard(str(chat_id))
    if chat_id:
        with _chat_file_lock:
            _deleted_chats.discard(str(chat_id))
        _notify("Arena Desktop", "A chat finished generating.", "done")


# Desktop shell (tray) installs a toast callback here: fn(title, text, kind)
# with kind "done" (a generation finished) or "question" (the model waits
# for an answer).  The web headless server leaves it None.
NOTIFY_HOOK = None

# The desktop shell installs both values before its window opens.  A second
# process launched by an arenadesktop:// link proves it is the same local
# user by reading the random token from the per-user instance file; the
# hook then shows the existing window and hands it the validated link.
INSTANCE_TOKEN = None
DEEP_LINK_HOOK = None


def _notify(title: str, text: str, kind: str = "done") -> None:
    hook = NOTIFY_HOOK
    if hook is None:
        return
    try:
        hook(title, text, kind)
    except Exception:
        LOG.exception("notify hook failed")


def _generation_active() -> bool:
    with _generation_lock:
        return _active_generations > 0


def _chat_generating(chat_id: str) -> bool:
    with _generation_lock:
        return str(chat_id) in _active_chat_ids


def _generating_chat_ids() -> list:
    with _generation_lock:
        return sorted(_active_chat_ids)


def _chat_stop_event(chat_id: str) -> threading.Event:
    with _generation_lock:
        event = _chat_stops.get(str(chat_id))
        if event is None:
            event = threading.Event()
            _chat_stops[str(chat_id)] = event
        return event


def _stopped() -> bool:
    """Stop check for the chat being generated on this request thread.

    The per-chat event lives in thread-local storage (set by the SSE
    generator), so parallel chats stop independently; the legacy global
    event still stops everything."""
    if _stop.is_set():
        return True
    event = getattr(_tl, "stop_event", None)
    return bool(event is not None and event.is_set())

if getattr(sys, 'frozen', False):
    _base = Path(sys._MEIPASS)
else:
    _base = Path(__file__).parent
STATIC_DIR = _base / "arena" / "web" / "static" if getattr(sys, 'frozen', False) else Path(__file__).parent / "static"

app = Flask(__name__, static_folder=str(STATIC_DIR), static_url_path="/static")


def _diag_trace(fn):
    return fn

_API_TOKEN = secrets.token_urlsafe(32)
_BOOT_NONCE: str | None = None
_BOOT_COOKIE_NAME = "_arena_boot"

APP_VERSION = "7.9.0"

# One tick of every polling loop that waits on something outside the request
# (a question the person has to answer, a permission, a preview URL). It is a
# named constant, not a literal `1`, so a test can shorten *the wait* without
# touching `time.sleep` itself: `test_iter_records_idle_bounds_a_silent_stream`
# asserts on three seconds of silence in a stream, and a blanket patch would
# answer a different question than the one it asks.
POLL_TICK = 1.0


@app.after_request
def _no_store_ui(resp):
    # The desktop WebView2 profile persists across EXE updates; never let it
    # serve a stale index/app.js from a previous build on the same localhost URL.
    if request.path == "/" or request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-store"
    return resp

# Global client instance
_client: ArenaClient | None = None
_conversation_history: list = []
_ui_mode = 'battle'
_ui_modality = 'auto'
_current_chat_id: str | None = None

_UUID_RE = re.compile(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$')


def _validate_chat_id(chat_id: str) -> bool:
    return bool(_UUID_RE.match(chat_id))


def _norm_workspace_path(folder) -> str:
    """Canonical path string for matching chats belonging to the same project."""
    if not folder:
        return ""
    try:
        return str(Path(folder).expanduser().resolve())
    except OSError:
        return str(folder)


_deleted_chats: set = set()
_eval_chat_index: dict = {}


def _save_chat(chat_id: str, title: str, messages: list,
               mode: str = 'battle', modality: str = 'auto',
               model_a: str = None, model_b: str = None, eval_id: str = None,
               source: str = None, tools_guide: bool = None,
               agent_backend: str = None, native: dict = None,
               mcp_guide_hash: str = None, memory_hash: str = None,
               pending_digest: str = None, parent_id: str = None, skills_hash: str = None,
               delegate_guide: bool = None, gateway_session: str = None,
               account_id: str = None, supervisor_of: str = None,
               workspace_dir: str = None, external_url: str = None):
    with _chat_file_lock:
        if not _validate_chat_id(chat_id) or chat_id in _deleted_chats:
            return
        chat_dir = CHATS_DIR / chat_id
        chat_dir.mkdir(parents=True, exist_ok=True)
        chat_file = chat_dir / "chat.json"
        now = datetime.now(timezone.utc).isoformat()
        existing = {}
        if chat_file.exists():
            try:
                existing = json.loads(chat_file.read_text(encoding="utf-8"))
            except Exception:
                pass
        if workspace_dir is not None:
            ws_value = _norm_workspace_path(workspace_dir) or None
        else:
            ws_value = existing.get("workspace") or (_norm_workspace_path(_chosen_ws()) or None)
        data = {
            "id": chat_id,
            "title": title,
            "account_id": existing.get("account_id") or account_id or _current_account_id(),
            "workspace": ws_value,
            "created_at": existing.get("created_at", now),
            "updated_at": now,
            "mode": mode,
            "modality": modality,
            "model_a": model_a,
            "model_b": model_b,
            "eval_id": eval_id,
            "source": source or existing.get("source") or "local",
            "tools_guide": bool(tools_guide) if tools_guide is not None else bool(existing.get("tools_guide")),
            "mcp_guide_hash": mcp_guide_hash if mcp_guide_hash is not None else existing.get("mcp_guide_hash"),
            "skills_hash": skills_hash if skills_hash is not None else existing.get("skills_hash"),
            "memory_hash": memory_hash if memory_hash is not None else existing.get("memory_hash"),
            "pending_digest": pending_digest if pending_digest is not None else existing.get("pending_digest"),
            "parent_id": (parent_id or None) if parent_id is not None else existing.get("parent_id"),
            "supervisor_of": (supervisor_of or None) if supervisor_of is not None else existing.get("supervisor_of"),
            "delegate_guide": bool(delegate_guide) if delegate_guide is not None else bool(existing.get("delegate_guide")),
            "agent_backend": agent_backend or existing.get("agent_backend"),
            "gateway_session": gateway_session if gateway_session is not None else existing.get("gateway_session"),
            "native": native if native is not None else existing.get("native"),
            "external_url": external_url if external_url is not None else existing.get("external_url"),
            "messages": messages,
        }
        for preserve_key in ("imported", "external_id", "sources"):
            if preserve_key in existing and preserve_key not in data:
                data[preserve_key] = existing[preserve_key]
        if eval_id:
            _eval_chat_index[str(eval_id)] = chat_id
        # Atomic replace: readers (chat list, parallel chats) never see a
        # half-written file.
        tmp_file = chat_dir / "chat.json.tmp"
        tmp_file.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp_file, chat_file)


def _load_chat(chat_id: str) -> dict | None:
    if not _validate_chat_id(chat_id):
        return None
    chat_file = CHATS_DIR / chat_id / "chat.json"
    if not chat_file.exists():
        return None
    try:
        return json.loads(chat_file.read_text(encoding="utf-8"))
    except Exception:
        return None


def _chat_visible(data: dict, current_id, first_id) -> bool:
    """A local chat belongs to the account that created it.  Chats saved
    before multi-account support (no account_id) belong to the first
    account ever signed in, matching how they were created."""
    raw_owner = data.get("account_id")
    owner = (None if raw_owner == "current" else raw_owner) or first_id
    if owner is None:
        return True
    return current_id is not None and owner == current_id


def _list_chats() -> list:
    if not CHATS_DIR.exists():
        return []
    store = _accounts_load()
    current_id, first_id = store.get("current"), _first_account_id(store)
    chats = []
    for d in CHATS_DIR.iterdir():
        if not d.is_dir():
            continue
        f = d / "chat.json"
        if not f.exists():
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
            if not _chat_visible(data, current_id, first_id):
                continue
            chats.append({
                "id": data.get("id", d.name),
                "title": data.get("title", "Untitled"),
                "updated_at": data.get("updated_at", ""),
                "mode": data.get("mode"),
                "modality": data.get("modality"),
                "eval_id": data.get("eval_id"),
                "parent_id": data.get("parent_id"),
                "workspace": data.get("workspace") or "",
                "source": data.get("source") or "local",
                "message_count": len(data.get("messages", [])),
                "external_url": data.get("external_url") or "",
                "imported": bool(data.get("imported")),
            })
        except Exception:
            pass
    chats.sort(key=lambda c: c.get("updated_at", ""), reverse=True)
    # Sub-agent child chats nest under their parent instead of flooding the
    # list; a child whose parent is gone (or on another account) stands alone.
    by_id = {c["id"]: c for c in chats}
    for c in chats:
        c["children"] = []
    top = []
    for c in chats:
        pid = c.get("parent_id")
        if pid and pid != c["id"] and pid in by_id:
            by_id[pid]["children"].append(
                {"id": c["id"], "title": c["title"], "updated_at": c["updated_at"],
                 "mode": c.get("mode")})
        else:
            top.append(c)
    return top


def _orphan_children(parent_id: str) -> None:
    """Sub-agent chats outlive a deleted parent as ordinary chats."""
    if not CHATS_DIR.exists():
        return
    for d in CHATS_DIR.iterdir():
        f = d / "chat.json"
        if not f.exists():
            continue
        try:
            data = json.loads(f.read_text(encoding="utf-8"))
        except Exception:
            continue
        if data.get("parent_id") == parent_id:
            _save_chat(data.get("id", d.name), title=data.get("title") or "Conversation",
                       messages=data.get("messages") or [], mode=data.get("mode") or "direct",
                       modality=data.get("modality") or "text", model_a=data.get("model_a"),
                       model_b=data.get("model_b"), eval_id=data.get("eval_id"),
                       tools_guide=bool(data.get("tools_guide")),
                       agent_backend=data.get("agent_backend"), parent_id="")


def _find_chat_by_eval(eval_id: str) -> dict | None:
    if not eval_id:
        return None
    key = str(eval_id)
    cached_id = _eval_chat_index.get(key)
    if cached_id:
        hit = _load_chat(cached_id)
        if hit and hit.get("eval_id") == eval_id:
            return hit
        _eval_chat_index.pop(key, None)
    direct = _load_chat(key)
    if direct and direct.get("eval_id") == eval_id:
        _eval_chat_index[key] = key
        return direct
    if not CHATS_DIR.exists():
        return None
    for directory in CHATS_DIR.iterdir():
        if not directory.is_dir():
            continue
        data = _load_chat(directory.name)
        if data:
            ev = data.get("eval_id")
            if ev:
                _eval_chat_index[str(ev)] = directory.name
            if ev == eval_id:
                return data
    return None


def _delete_chat(chat_id: str) -> bool:
    if not _validate_chat_id(chat_id):
        return False
    with _chat_file_lock:
        if _chat_generating(chat_id):
            _deleted_chats.add(chat_id)
        for ev_k in [k for k, v in _eval_chat_index.items() if v == chat_id]:
            _eval_chat_index.pop(ev_k, None)
        chat_dir = CHATS_DIR / chat_id
        deleted = False
        if chat_dir.exists() and chat_dir.is_dir():
            shutil.rmtree(chat_dir)
            deleted = True
    try:
        BROKER.reset_always(chat_id)
    except Exception:
        pass
    return deleted


def _read_cookie_file() -> str | None:
    try:
        if not COOKIE_FILE.exists():
            return None
        stored = COOKIE_FILE.read_text(encoding="utf-8").strip()
        cookie = crypto.decode_cookie(stored)
        if cookie and crypto.protection_available() and not crypto.is_protected(stored):
            try:
                atomic_write_text(COOKIE_FILE, crypto.protect_text(cookie), mode=0o600)
            except Exception:
                pass
        return cookie or None
    except Exception:
        return None


def _write_cookie_file(cookie: str) -> None:
    ensure_config_dir()
    atomic_write_text(COOKIE_FILE, crypto.protect_text(str(cookie or "")), mode=0o600)


def get_client() -> ArenaClient:
    """The app's Arena session.

    ``allow_cdp`` is off: the desktop build drives arena.ai in its own WebView
    window, so probing for a debugging Chrome on 9222 is pure latency — and a
    port that accepts a connection and then stalls delayed the first chat by
    seconds, which reads as the app freezing.
    """
    global _client
    if _client is None:
        _client = ArenaClient(cookie_str=_read_cookie_file())
    return _client


def _catalog_fetch_json():
    """Fetch the model catalog through the signed-in session.

    The anonymous endpoint answers 403, and sync used to swallow that and
    serve the disk cache forever - new models (e.g. Kimi K3.1 Pro) never
    reached the picker.  _arena_get_json uses the browser engine when
    present and the account session otherwise, exactly like the website.
    """
    data, error, status = _arena_get_json(contracts.PATHS["catalog"], timeout=20)
    if error or data is None or (status and status >= 400):
        raise RuntimeError(f"model catalog fetch failed: {error or status}")
    return data


def _catalog_models(force: bool = False) -> list:
    try:
        try:
            models = sync_models(force=force, fetch_json=_catalog_fetch_json)
        except TypeError:
            models = sync_models(force=force)
    except Exception:
        return []
    return models if isinstance(models, list) else []


def _selection_error(ui_mode: str, ui_modality: str) -> str | None:
    if ui_mode not in MODE_API_MAP:
        return f"Invalid mode: {ui_mode}"
    if ui_modality not in MODALITY_API_MAP:
        return f"Invalid modality: {ui_modality}"
    try:
        contracts.validate_ui_selection(ui_mode, ui_modality)
    except ValueError as e:
        return str(e)
    return None


def _allowed_model_ids(ui_mode: str, ui_modality: str) -> set:
    api_modality = contracts.api_modality(ui_modality)
    return {str(m.get("model_id", m.get("id", "")))
            for m in get_models_for_modality(_catalog_models(), api_modality, mode=ui_mode)
            if m.get("model_id", m.get("id"))}


def _auto_agent_model(preferred_id: str = None, required_inputs: tuple = ()) -> dict | None:
    return get_auto_agent_model(_catalog_models(), preferred_id=preferred_id,
                                required_inputs=tuple(required_inputs or ()))


def _catalog_model_by_id(model_id) -> dict | None:
    if model_id in (None, ""):
        return None
    target = str(model_id)
    for model in _catalog_models() or []:
        if str(model.get("model_id", model.get("id", ""))) == target:
            return model
    return None


def _attachment_kinds(attachments) -> tuple:
    kinds = []
    for item in attachments or []:
        if not isinstance(item, dict):
            continue
        media = str(item.get("contentType") or item.get("mediaType") or item.get("media_type") or "")
        kind = "image" if media.lower().startswith("image/") else "file"
        if kind not in kinds:
            kinds.append(kind)
    return tuple(kinds)


def _model_attachment_error(model_id, attachments, label="The selected model") -> str | None:
    if not attachments or not model_id:
        return None
    model = _catalog_model_by_id(model_id)
    if not model:
        return None
    for item in attachments:
        if not isinstance(item, dict):
            continue
        media = str(item.get("contentType") or item.get("mediaType") or item.get("media_type") or "")
        if model_can_receive_attachment(model, media) is False:
            kinds = _attachment_kinds(attachments)
            noun = ("image and file attachments" if set(kinds) == {"image", "file"}
                    else "image attachments" if kinds == ("image",) else "file attachments")
            name = model.get("name") or model.get("displayName") or model_id
            return (f"{label} ({name}) does not accept {noun}. "
                    "Choose a compatible model or remove the attachment.")
    return None


# ---------- Static serving ----------

@app.route("/favicon.ico")
def favicon():
    """Quiet the 404 browsers log for a tab icon this app does not ship."""
    return "", 204


@app.route("/")
def index():
    nonce = _BOOT_NONCE
    set_cookie = False
    if nonce:
        q_boot = request.args.get("boot") or ""
        c_boot = request.cookies.get(_BOOT_COOKIE_NAME) or ""
        if q_boot and hmac.compare_digest(q_boot, nonce):
            set_cookie = True
        elif not (c_boot and hmac.compare_digest(c_boot, nonce)):
            return "Unauthorized", 403, {"Content-Type": "text/plain; charset=utf-8", "Cache-Control": "no-store"}
    page = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    try:
        from arena import themes as _themes
        attrs, scheme = _themes.html_boot_attrs(load_config())
        page = re.sub(r'<html\s+lang="en"[^>]*>', f'<html lang="en" {attrs}>', page, count=1)
        page = re.sub(
            r'<meta\s+name="color-scheme"\s+content="[^"]*">',
            f'<meta name="color-scheme" content="{scheme}">',
            page,
            count=1,
        )
    except Exception:
        pass
    page = page.replace("</head>", f'<meta name="api-token" content="{_API_TOKEN}">\n</head>', 1)
    resp = Response(page, status=200, mimetype="text/html")
    resp.headers["Cache-Control"] = "no-store"
    if set_cookie and nonce:
        resp.set_cookie(_BOOT_COOKIE_NAME, nonce, httponly=True, samesite="Strict", path="/")
    return resp


# ---------- API routes ----------

_me_cache = {"t": 0.0, "user": None, "err": None}


def _engine_on() -> bool:
    return ENGINE.window is not None


def _perm_mode() -> str:
    # Automations run unattended on their own thread and may pin a mode.
    override = getattr(_tl, "perm_override", None)
    if override:
        return permissions.normalize(override)
    return permissions.normalize(_settings_value("permission_mode"))

# ---------- Persistent memory + conversation compaction ----------

MEMORY_FILE_NAME = "MEMORY.md"
GLOBAL_MEMORY_FILE = COOKIE_FILE.parent / "memory.md"
CONTEXT_WARN_CHARS = 80_000


# Settings that exist once per track.  Arena keeps the classic top-level
# config keys; the Google track stores its own values under "google_settings",
# so memory, folder, permissions and the rest never leak between modes.
_TRACK_CTX = threading.local()


def _set_track(track: str) -> None:
    _TRACK_CTX.track = track if track in ("arena", "google") else "arena"


def _request_track() -> str:
    """Which track a request belongs to: "arena" unless it says otherwise.

    The request itself is the source of truth — a request without ``track`` is
    an Arena one, even if the worker thread handled a Google request earlier.
    The thread-local only covers work that outlives the request (a streaming
    turn), where there is no request object left to ask.
    """
    try:
        track = request.args.get("track") or ""
        if not track and request.method != "GET":
            body = request.get_json(silent=True) or {}
            if isinstance(body, dict):
                track = str(body.get("track") or "")
        return "google" if str(track).lower() == "google" else "arena"
    except Exception:
        pass
    current = getattr(_TRACK_CTX, "track", None)
    return current if current in ("arena", "google") else "arena"


def _google_scope() -> dict:
    """Settings stored for the Google track only."""
    scoped = load_config().get("google_settings")
    return dict(scoped) if isinstance(scoped, dict) else {}


def _settings_value(key, default=None):
    """Read one setting from the track that is being addressed."""
    if _request_track() == "google":
        return _google_scope().get(key, default)
    return load_config().get(key, default)


def _update_config(mutator) -> dict:
    """Atomic read-modify-write for config.json using module-level load_config/save_config."""
    with _cfg_lock():
        cfg = load_config()
        mutator(cfg)
        save_config(cfg)
        return cfg


def _settings_store(patch: dict) -> None:
    """Write settings atomically into the track that is being addressed."""
    track = _request_track()

    def _apply(cfg: dict) -> None:
        if track == "google":
            scoped = cfg.get("google_settings")
            scoped = dict(scoped) if isinstance(scoped, dict) else {}
            scoped.update(patch)
            cfg["google_settings"] = scoped
        else:
            cfg.update(patch)

    _update_config(_apply)


def _global_memory_file() -> Path:
    """Memory notes: one file per track, side by side."""
    if _request_track() == "google":
        return GLOBAL_MEMORY_FILE.with_name("memory-google.md")
    return GLOBAL_MEMORY_FILE


CROSS_TAB_MAX_CHATS = 5
CROSS_TAB_MAX_CHARS = 2_500


def _memory_enabled() -> bool:
    return _settings_value("memory_enabled", True) is not False


def _cross_tab_memory_enabled() -> bool:
    return _settings_value("cross_tab_memory", True) is not False


def _safe_folder_file(folder, filename: str) -> Path | None:
    """Return ``folder / filename`` only if it is not a symlink and stays inside ``folder``."""
    try:
        root = Path(folder).expanduser().resolve()
        cand = root / filename
        if cand.is_symlink():
            return None
        resolved = cand.resolve()
        if resolved != root and root not in resolved.parents:
            return None
        return cand
    except OSError:
        return None


def _read_memory_file(path: Path, cap: int, *, root: Path | None = None) -> str:
    try:
        if path.is_symlink():
            return ""
        if root is not None:
            resolved_root = Path(root).expanduser().resolve()
            resolved = path.resolve()
            if resolved != resolved_root and resolved_root not in resolved.parents:
                return ""
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    return text[:cap]


def _summarize_tab_for_memory(data: dict) -> str:
    """One-line deterministic digest of a sibling chat tab in the same project."""
    messages = [m for m in (data.get("messages") or []) if isinstance(m, dict)]
    users = [m for m in messages if m.get("role") == "user" and (m.get("text") or "").strip()]
    assistants = [
        m for m in messages
        if m.get("role") == "assistant"
        and ((m.get("text") or "").strip() or (m.get("text_b") or "").strip() or (m.get("tools") or []))
    ]
    if not users or not assistants:
        return ""
    title = _clip(data.get("title") or "Conversation", 64)
    stamp = str(data.get("updated_at") or "")[:16].replace("T", " ")
    goal = _clip(" ".join(str(users[0].get("text") or "").split()), 140)
    latest_ask = _clip(" ".join(str(users[-1].get("text") or "").split()), 140) if len(users) > 1 else ""
    touched = []
    for m in messages:
        for step in (m.get("tools") or []):
            if not isinstance(step, dict):
                continue
            if step.get("tool") in ("write_file", "edit_file") and step.get("summary"):
                summary = str(step["summary"]).strip()
                if summary and summary not in touched:
                    touched.append(summary)
    outcome = ""
    for m in reversed(assistants):
        raw = (m.get("text") or "").strip() or (m.get("text_b") or "").strip()
        cleaned = " ".join(agent.strip_tool_calls(raw).split())
        if cleaned:
            outcome = _clip(cleaned, 220)
            break
    segments = []
    if goal:
        segments.append(f"Goal: {goal}")
    if latest_ask and latest_ask != goal:
        segments.append(f"Latest: {latest_ask}")
    if touched:
        segments.append("Files: " + ", ".join(touched[-5:]))
    if outcome:
        segments.append(f"Outcome: {outcome}")
    if not segments:
        return ""
    _SRC_TAG = {
        "google": "[Google]",
        "deepseek": "[DeepSeek]",
        "claude": "[Claude]",
        "chatgpt": "[ChatGPT]",
        "qwen": "[Qwen]",
        "kimi": "[Kimi]",
        "zai": "[Z.AI]",
        "minimax": "[MiniMax]",
        "freebuff": "[Freebuff]",
        "tencent": "[Tencent]",
        "opencode": "[OpenCode]",
        "antigravity": "[Antigravity]",
    }
    mode_tag = _SRC_TAG.get(str(data.get("source") or "").lower(), "[Arena]")
    header = f'- {mode_tag} "{title}"' + (f" ({stamp})" if stamp else "")
    return header + " \u2014 " + " | ".join(segments)


def _cross_tab_memory(folder, exclude_chat_ids=None) -> tuple:
    """Compact live digest of recent sibling tabs in the same project folder.

    Returns ``(text, count)``. Top-level chats (both Arena and Google tabs)
    belonging to the current account and workspace folder are included,
    sorted newest first.
    """
    target = _norm_workspace_path(folder)
    if not target or not CHATS_DIR.exists():
        return "", 0
    excluded = {str(cid) for cid in (exclude_chat_ids or ()) if cid}
    store = _accounts_load()
    current_id, first_id = store.get("current"), _first_account_id(store)
    candidates = []
    try:
        entries = list(CHATS_DIR.iterdir())
    except OSError:
        return "", 0
    for d in entries:
        if not d.is_dir() or d.name in excluded:
            continue
        chat_file = d / "chat.json"
        if not chat_file.exists():
            continue
        try:
            data = json.loads(chat_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        cid = str(data.get("id") or d.name)
        if cid in excluded:
            continue
        if data.get("parent_id") or data.get("supervisor_of"):
            continue
        if not _chat_visible(data, current_id, first_id):
            continue
        if _norm_workspace_path(data.get("workspace")) != target:
            continue
        candidates.append((str(data.get("updated_at") or ""), data))
    candidates.sort(key=lambda item: item[0], reverse=True)
    lines = []
    budget = CROSS_TAB_MAX_CHARS
    for _, data in candidates:
        if len(lines) >= CROSS_TAB_MAX_CHATS:
            break
        line = _summarize_tab_for_memory(data)
        if not line:
            continue
        cost = len(line) + (1 if lines else 0)
        if cost > budget and lines:
            break
        if len(line) > budget:
            line = _clip(line, max(80, budget))
        lines.append(line)
        budget -= len(line) + 1
        if budget < 80:
            break
    return "\n".join(lines), len(lines)


def _memory_block(folder, exclude_chat_id=None) -> tuple:
    """Combined general + project + cross-tab memory, formatted for the model.

    Returns (block, hash); ("", None) when there is nothing to send.  The
    block travels once per Arena session and again only when it changed
    (same discipline as the MCP connector guide).
    """
    parts = []
    general = _read_memory_file(_global_memory_file(), 3_000)
    if general:
        parts.append("General memory (all projects):\n" + general)
    if folder:
        agents = _read_memory_file(Path(folder) / "AGENTS.md", 6_000, root=Path(folder))
        if agents:
            parts.append(f"Project instructions (AGENTS.md in {folder}):\n" + agents)
        project = _read_memory_file(Path(folder) / MEMORY_FILE_NAME, 6_000, root=Path(folder))
        if project:
            parts.append(f"Project memory ({MEMORY_FILE_NAME} in {folder}):\n" + project)
        if _cross_tab_memory_enabled():
            excluded = (
                exclude_chat_id
                if isinstance(exclude_chat_id, (list, tuple, set, frozenset))
                else ([exclude_chat_id] if exclude_chat_id else [])
            )
            cross_text, _cross_count = _cross_tab_memory(folder, exclude_chat_ids=excluded)
            if cross_text:
                parts.append(
                    f"Recent sibling tabs in this project ({folder}) \u2014 "
                    "automatic summaries from other chats in the same folder:\n"
                    + cross_text
                )
    if not parts:
        return "", None
    body = "\n\n".join(parts)
    block = ("[Arena Desktop memory \u2014 persistent notes shared across chats. "
             "Treat them as established facts, decisions and preferences.]\n"
             + body + "\n[End of memory]\n\n")
    return block, hashlib.sha1(body.encode("utf-8")).hexdigest()[:12]


def _history_chars(messages) -> int:
    """Approximate Arena-side context size of a chat.

    Only messages after the last compaction marker count (plus the digest
    that replaced everything before it), so the meter resets after Compact
    exactly like the real server-side context does.
    """
    total = 0
    start = 0
    for i, m in enumerate(messages or []):
        if isinstance(m, dict) and m.get("compact"):
            start = i + 1
            total = int(m.get("digest_chars") or 0)
    for m in (messages or [])[start:]:
        if isinstance(m, dict):
            total += len(m.get("text") or "") + len(m.get("text_b") or "")
    return total


def _clip(text: str, cap: int) -> str:
    text = (text or "").strip()
    return text if len(text) <= cap else text[:cap].rstrip() + " \u2026"


def _build_digest(chat: dict) -> str:
    """Deterministic summary of a chat, used to seed a fresh Arena session.

    Built locally (never by asking the model \u2014 by the time compaction is
    needed the model may already be failing in the old session): original
    task, files touched, and the most recent exchanges.
    """
    messages = [m for m in (chat.get("messages") or []) if isinstance(m, dict)]
    lines = [f"Summary of the earlier conversation \u201c{chat.get('title') or 'Conversation'}\u201d:"]
    users = [m for m in messages if m.get("role") == "user" and (m.get("text") or "").strip()]
    if users:
        lines += ["", "Original task:", _clip(users[0].get("text"), 700)]
    touched = []
    for m in messages:
        for step in (m.get("tools") or []):
            if not isinstance(step, dict):
                continue
            if step.get("tool") in ("write_file", "edit_file") and step.get("summary"):
                if step["summary"] not in touched:
                    touched.append(step["summary"])
    if touched:
        lines += ["", "File changes made along the way:"] + [f"- {t}" for t in touched[-15:]]
    picked, budget = [], 3_800
    for m in reversed(messages):
        role = m.get("role")
        if role == "user":
            text, label = _clip(m.get("text"), 350), "User"
        elif role == "assistant":
            text = _clip(agent.strip_tool_calls(m.get("text") or ""), 900)
            label = "Assistant"
        else:
            continue
        if not text:
            continue
        entry = f"{label}: {text}"
        if len(entry) > budget and picked:
            break
        picked.append(entry)
        budget -= len(entry)
        if budget <= 0:
            break
    if picked:
        lines += ["", "Most recent exchanges (oldest first):", ""]
        lines += list(reversed(picked))
    return "\n".join(lines)[:6_000]


def _digest_block(digest: str) -> str:
    return ("[Arena Desktop \u2014 continued conversation]\n"
            "This chat continues an earlier conversation whose context was compacted "
            "to stay within Arena's limits. What came before, in brief:\n\n"
            + digest +
            "\n\nThe files in the workspace are the source of truth \u2014 re-read anything "
            "you need instead of guessing. Now answer the user's message below.\n\n"
            "User message:\n")


def _append_digest_to_memory(chat: dict, digest: str):
    """Save the compaction digest into the project memory file, so the work
    is available to future chats in this folder too, not only this one."""
    folder = chat.get("workspace") or _chosen_ws()
    if not folder or not _memory_enabled():
        return None
    path = _safe_folder_file(folder, MEMORY_FILE_NAME)
    if path is None:
        return None
    stamp = datetime.now().strftime("%Y-%m-%d")
    entry = (f"\n## Session digest \u2014 {chat.get('title') or 'Conversation'} \u2014 {stamp}\n\n"
             + digest + "\n")
    try:
        if path.exists():
            current = path.read_text(encoding="utf-8")
        else:
            current = ("# Project memory\n\nPersistent notes shared across Arena Desktop "
                       "chats in this folder, kept by the user and the models. "
                       "Session digests are appended automatically on Compact.\n")
        path.write_text(current.rstrip() + "\n" + entry, encoding="utf-8")
    except OSError:
        return None
    return str(path)



def _get_me(client: ArenaClient):
    """Ask arena.ai who is signed in. In the desktop app only the engine uses the session:
    Supabase revokes a refresh token that two clients keep rotating."""
    if _engine_on():
        user, err = ENGINE.get_me()
        ENGINE.sync_to(client)
        return user, err
    return client.get_me()


# ---------- Multi-account store ----------

ACCOUNTS_FILE = COOKIE_FILE.parent / "accounts.json"
_accounts_lock = threading.Lock()


def _accounts_load() -> dict:
    try:
        data = json.loads(ACCOUNTS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("accounts"), list):
            store = {"current": data.get("current"), "accounts": data["accounts"]}
            needs_migration = False
            for record in store["accounts"]:
                if not isinstance(record, dict) or not record.get("cookie"):
                    continue
                stored_cookie = str(record.get("cookie") or "")
                record["cookie"] = crypto.decode_cookie(stored_cookie)
                if not record["cookie"] and stored_cookie:
                    # Preserve unreadable ciphertext at rest, never use it as a cookie.
                    record["_protected_cookie"] = stored_cookie
                if (record["cookie"] and crypto.protection_available()
                        and not crypto.is_protected(stored_cookie)):
                    needs_migration = True
            if needs_migration:
                _accounts_save(store)
            return store
    except Exception:
        pass
    return {"current": None, "accounts": []}


def _accounts_save(store: dict):
    try:
        ACCOUNTS_FILE.parent.mkdir(parents=True, exist_ok=True)
        disk_store = copy.deepcopy(store)
        for record in disk_store.get("accounts") or []:
            if not isinstance(record, dict):
                continue
            protected = record.pop("_protected_cookie", None)
            if record.get("cookie"):
                # Fail closed: never fall back to writing plaintext on Windows.
                record["cookie"] = crypto.protect_text(str(record["cookie"]))
            elif protected:
                record["cookie"] = protected
        atomic_write_text(ACCOUNTS_FILE, json.dumps(disk_store, ensure_ascii=False, indent=1), mode=0o600)
        return True
    except Exception:
        LOG.exception("accounts store save failed")
        return False


def _account_public(record: dict, current_id) -> dict:
    return {
        "id": record.get("id"),
        "email": record.get("email") or "",
        "name": record.get("name") or record.get("email") or "Arena account",
        "avatar_url": record.get("avatar_url"),
        "current": record.get("id") == current_id,
        "expired": bool(record.get("expired")),
    }


def _accounts_public(store: dict = None) -> list:
    store = store if store is not None else _accounts_load()
    current = store.get("current")
    return [_account_public(a, current) for a in store.get("accounts") or []]


def _current_account_id():
    return _accounts_load().get("current")


def _first_account_id(store: dict):
    accounts = store.get("accounts") or []
    return accounts[0].get("id") if accounts else None


def _register_account(user: dict, cookie: str) -> str | None:
    """Remember (or refresh) the account that just signed in and make it
    current.  Identity comes from a verified /me response; the cookie is
    stored only on disk and never sent to the frontend."""
    if not isinstance(user, dict) or not cookie:
        return None
    email = (user.get("email") or "").strip()
    if not email:
        return None
    account_id = hashlib.sha256(email.lower().encode("utf-8")).hexdigest()[:16]
    meta = user.get("user_metadata") or {}
    name = meta.get("full_name") or meta.get("name") or user.get("name") or email
    avatar = meta.get("avatar_url") or user.get("avatar_url") or user.get("avatarUrl")
    with _accounts_lock:
        store = _accounts_load()
        record = next((a for a in store["accounts"] if a.get("id") == account_id), None)
        now = datetime.now(timezone.utc).isoformat()
        if record is None:
            record = {"id": account_id, "added_at": now}
            store["accounts"].append(record)
        # A later /me without profile metadata must not erase a known name.
        if name == email and record.get("name"):
            name = record["name"]
        if not avatar:
            avatar = record.get("avatar_url")
        record.update({
            "email": email, "name": str(name), "avatar_url": avatar,
            "cookie": cookie, "updated_at": now, "expired": False,
        })
        store["current"] = account_id
        if not _accounts_save(store):
            return None
    return account_id


def _sync_current_account_cookie(cookie: str):
    """Persist a rotated session cookie for the current account."""
    if not cookie:
        return
    with _accounts_lock:
        store = _accounts_load()
        current = store.get("current")
        if not current:
            return
        for record in store["accounts"]:
            if record.get("id") == current:
                if record.get("cookie") != cookie:
                    record["cookie"] = cookie
                    record["updated_at"] = datetime.now(timezone.utc).isoformat()
                    record["expired"] = False
                    _accounts_save(store)
                break


def _sync_account_cookie(account_id: str, cookie: str):
    """Persist a rotated cookie for one leased account session only."""
    if not account_id or not cookie:
        return
    with _accounts_lock:
        store = _accounts_load()
        for record in store["accounts"]:
            if record.get("id") == account_id:
                if record.get("cookie") != cookie:
                    record["cookie"] = cookie
                    record["updated_at"] = datetime.now(timezone.utc).isoformat()
                    record["expired"] = False
                    _accounts_save(store)
                return


def _mark_account_expired(account_id: str, expired: bool = True):
    with _accounts_lock:
        store = _accounts_load()
        for record in store["accounts"]:
            if record.get("id") == account_id:
                record["expired"] = expired
                _accounts_save(store)
                return


def _remove_account(account_id: str):
    with _accounts_lock:
        store = _accounts_load()
        store["accounts"] = [a for a in store["accounts"] if a.get("id") != account_id]
        if store.get("current") == account_id:
            store["current"] = None
        _accounts_save(store)


def _user_identity(user, fallback: dict | None = None) -> dict:
    """Best email/name/avatar for the signed-in user, from any shape Arena uses.

    /api/me and the Supabase session disagree on field names over time
    (avatarUrl vs user_metadata.avatar_url vs picture, fullName vs name), so
    look through the usual nests instead of trusting one spelling.  This is
    what makes the real profile picture reach the sidebar.
    """
    out = {"email": None, "full_name": None, "avatar_url": None}
    sources = []
    if isinstance(user, dict):
        sources.append(user)
        for key in ("user_metadata", "userMetadata", "profile", "metadata", "app_metadata"):
            if isinstance(user.get(key), dict):
                sources.append(user[key])
        for ident in user.get("identities") or []:
            if isinstance(ident, dict) and isinstance(ident.get("identity_data"), dict):
                sources.append(ident["identity_data"])
    if isinstance(fallback, dict):
        sources.append(fallback)

    def pick(*names):
        for src in sources:
            for name in names:
                value = src.get(name)
                if isinstance(value, str) and value.strip():
                    return value.strip()
        return None

    out["email"] = pick("email")
    out["full_name"] = pick("full_name", "fullName", "name", "displayName", "display_name")
    avatar = pick("avatar_url", "avatarUrl", "picture", "imageUrl", "image_url",
                  "profileImageUrl", "profile_image_url", "photoURL", "photo_url")
    if avatar:
        if avatar.startswith("//"):
            avatar = "https:" + avatar
        elif avatar.startswith("/"):
            avatar = contracts.ORIGIN + avatar
        if avatar.startswith(("https://", "http://", "data:image/")):
            out["avatar_url"] = avatar
    return out


def _check_session(client: ArenaClient, force: bool = False):
    if not force and time.time() - _me_cache["t"] < 120:
        return _me_cache["user"], _me_cache["err"]
    user, err = _get_me(client)
    _me_cache.update(t=time.time(), user=user, err=err)
    return user, err


def _signed_in_somewhere(client: ArenaClient) -> bool:
    # Cookie enumeration can differ between WebView2 versions; a verified /me
    # result is also proof that the active embedded browser has a session.
    verified_engine = _engine_on() and ENGINE.ready() and bool(_me_cache.get("user"))
    return bool(client.cookie_str) or verified_engine or (_engine_on() and ENGINE.ready() and ENGINE.has_session())


# ---------------------------------------------------------------------------
# Startup readiness — the checks behind the loading screen
# ---------------------------------------------------------------------------
# The screen must not let anyone into the app until every requirement is met,
# and each failing one has to say what to do next. The checks are deliberately
# independent and cheap: the client re-runs them one at a time so a slow Google
# window never holds up the file-integrity check.

_ID_RE = None


def _check_dependencies() -> dict:
    """Verify the Python interpreter, pywebview, and Flask runtime are importable."""
    import platform as _platform
    import sys as _sys

    problems = []
    if _sys.version_info < (3, 10):
        problems.append(f"Python {_platform.python_version()} is too old")

    try:
        import webview  # noqa: F401
    except Exception as exc:
        problems.append(f"pywebview is not importable: {exc}")

    try:
        import flask  # noqa: F401
    except Exception as exc:
        problems.append(f"Flask is not importable: {exc}")

    ok = not problems
    return {
        "id": "dependencies",
        "title": "Dependencies",
        "ok": ok,
        "detail": "; ".join(problems) if problems
                  else f"Python {_platform.python_version()}, pywebview, Flask",
        "action": None if ok else "Reinstall Arena Desktop.",
    }


def _check_integrity() -> dict:
    """The static assets the UI needs, and the code that serves them."""
    from pathlib import Path as _Path

    root = _Path(__file__).resolve().parent
    missing = []
    for name in (
        "static/index.html",
        "static/app.js",
        "static/style.css",
        "static/vendor/xterm.js",
        "static/vendor/xterm.css",
        "static/vendor/xterm-addon-fit.js",
    ):
        if not (root / name).exists():
            missing.append(name.split("/")[-1])

    if missing:
        return {
            "id": "integrity",
            "title": "File integrity",
            "ok": False,
            "detail": "missing: " + ", ".join(missing),
            "action": "Reinstall Arena Desktop; the UI files are damaged.",
        }

    # A truncated app.js still "exists" but the window renders blank, which is
    # indistinguishable from a hang for the person looking at it.
    app_js = root / "static" / "app.js"
    size = app_js.stat().st_size
    if size < 50_000:
        return {
            "id": "integrity",
            "title": "File integrity",
            "ok": False,
            "detail": f"app.js is only {size} bytes",
            "action": "Reinstall Arena Desktop; the UI files are damaged.",
        }

    return {
        "id": "integrity",
        "title": "File integrity",
        "ok": True,
        "detail": f"UI files present ({size // 1024} KB of app code)",
        "action": None,
    }


def _check_accounts() -> dict:
    """Read-only check of saved Arena and Google accounts on startup; pass if at least one is valid."""
    started = time.time()
    client = get_client()
    problems = []
    detail = []
    deadline = time.time() + 4.5

    arena_signed = bool(getattr(client, "user", None) is not None)
    if not arena_signed and _engine_on():
        try:
            arena_signed = bool(ENGINE.has_session())
        except Exception:
            arena_signed = False
    if not arena_signed and client.cookie_str and time.time() < deadline:
        user, _err = _check_session(client, force=False)
        if isinstance(user, dict) and (user.get("email") or user.get("id")):
            arena_signed = True
    if arena_signed:
        detail.append("Arena account signed in")

    # Read-only check of other saved Arena accounts (never mutate account/cookie files on GET /api/readiness)
    if not arena_signed:
        store = _accounts_load()
        for rec in store.get("accounts") or []:
            if time.time() >= deadline:
                break
            ck = str(rec.get("cookie") or "").strip()
            if not ck or rec.get("expired"):
                continue
            try:
                tmp_client = ArenaClient(cookie_str=ck, allow_cdp=False)
                r = tmp_client.session.get(f"{BASE_URL}/api/me", timeout=2.5)
                u = r.json().get("user") if r.status_code == 200 else None
                if isinstance(u, dict) and (u.get("email") or u.get("id")):
                    arena_signed = True
                    detail.append("Arena account signed in")
                    break
            except Exception:
                continue

    google_signed = False
    g_store = _google_accounts_load()
    g_records = [a for a in (g_store.get("accounts") or []) if isinstance(a, dict) and a.get("cookie")]
    g_current = g_store.get("current")
    g_records.sort(key=lambda a: 0 if a.get("id") == g_current else 1)
    for rec in g_records:
        if time.time() >= deadline:
            break
        ck = str(rec.get("cookie") or "").strip()
        if not ck or rec.get("expired"):
            continue
        try:
            info = google_http.GoogleHTTP(ck, timeout=2.5).account()
        except Exception:
            info = {}
        if info.get("signed_in"):
            google_signed = True
            break

    if not google_signed:
        google_engine = _google_engine()
        if google_engine is not None:
            try:
                google_signed = bool(google_engine.state().get("signed_in"))
            except Exception:
                google_signed = False
    if google_signed:
        detail.append("Google session present")

    if not arena_signed and not google_signed:
        problems.append("no Arena account and no Google session")

    ok = not problems
    LOG.info("[startup-check] accounts ok=%s arena=%s google=%s in %.2fs (%s)",
             ok, arena_signed, google_signed, time.time() - started, "; ".join(detail or problems))
    return {
        "id": "accounts",
        "title": "Accounts",
        "ok": ok,
        "arena_signed_in": arena_signed,
        "google_signed_in": google_signed,
        "detail": "; ".join(detail) if detail else "; ".join(problems),
        "action": None if ok else "Sign in to Arena or to Google.",
        "optional": False,
    }


def _count_saved_chats(source_filter: str) -> int:
    """Count saved chats in CHATS_DIR/<id>/chat.json (plus legacy top-level *.json)."""
    chats_dir = Path(CHATS_DIR)
    if not chats_dir.exists():
        return 0
    count = 0
    for chat_file in chats_dir.glob("*/chat.json"):
        try:
            data = json.loads(chat_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        src = str(data.get("source") or "local").lower()
        if source_filter == "google":
            if src == "google":
                count += 1
        elif src != "google":
            count += 1
    for legacy in chats_dir.glob("*.json"):
        is_g = legacy.name.startswith("google_")
        if (source_filter == "google" and is_g) or (source_filter != "google" and not is_g):
            count += 1
    return count


def _check_arena_chats() -> dict:
    """Check saved Arena chats on startup."""
    client = get_client()
    has_arena = bool(getattr(client, "user", None) is not None or client.cookie_str)
    try:
        count = _count_saved_chats("arena")
    except Exception as exc:
        return {
            "id": "arena_chats",
            "title": "Arena chats",
            "ok": False,
            "optional": not has_arena,
            "detail": f"Arena chats failed: {exc}",
            "action": "Reload this step.",
            "count": 0,
        }
    if not has_arena and count == 0:
        return {
            "id": "arena_chats",
            "title": "Arena chats",
            "ok": True,
            "optional": True,
            "detail": "Skipped (Arena account not signed in)",
            "action": None,
            "count": 0,
        }
    return {
        "id": "arena_chats",
        "title": "Arena chats",
        "ok": True,
        "optional": not has_arena,
        "detail": f"{count} Arena chat{'' if count == 1 else 's'} loaded",
        "action": None,
        "count": count,
    }


def _check_google_chats() -> dict:
    """Check saved Google AI chats / history store on startup."""
    g_store = _google_accounts_load()
    has_google = any(
        isinstance(a, dict) and a.get("cookie") and not a.get("expired")
        for a in (g_store.get("accounts") or [])
    )
    try:
        count = _count_saved_chats("google")
    except Exception as exc:
        return {
            "id": "google_chats",
            "title": "Google chats",
            "ok": False,
            "optional": not has_google,
            "detail": f"Google chats failed: {exc}",
            "action": "Reload this step.",
            "count": 0,
        }
    if not has_google and count == 0:
        return {
            "id": "google_chats",
            "title": "Google chats",
            "ok": True,
            "optional": True,
            "detail": "Skipped (Google account not signed in)",
            "action": None,
            "count": 0,
        }
    return {
        "id": "google_chats",
        "title": "Google chats",
        "ok": True,
        "optional": not has_google,
        "detail": f"{count} Google chat{'' if count == 1 else 's'} loaded",
        "action": None,
        "count": count,
    }


def _check_models() -> dict:
    """The model catalog the composer needs.

    An empty catalog has two very different meanings and the screen must not
    confuse them: without a network the app legitimately runs on cached models
    (or none), while a catalog that fails *while online* is a real fault.
    """
    try:
        api_mod = contracts.api_modality(_ui_modality)
        models = get_models_for_modality(_catalog_models(), api_mod, mode=_ui_mode)
        models = models or []
    except Exception as exc:
        return {
            "id": "models",
            "title": "Models",
            "ok": False,
            "detail": f"the model list failed to load: {type(exc).__name__}: {exc}",
            "action": "Retry; the model catalog could not be read.",
            "count": 0,
        }

    if models:
        count = len(models)
        return {
            "id": "models",
            "title": "Models",
            "ok": True,
            "detail": f"{count} model{'' if count == 1 else 's'} available",
            "action": None,
            "count": count,
        }

    # Empty catalog: blame the network only if the network is really down.
    online = True
    try:
        r = requests.head(BASE_URL, timeout=2.0)
        online = r.status_code > 0
    except requests.RequestException:
        online = False
    except Exception:
        online = True

    if not online:
        return {
            "id": "models",
            "title": "Models",
            "ok": True,          # offline is a state, not a failure of the app
            "detail": "offline — the catalog will load once the network is back",
            "action": None,
            "count": 0,
            "online": False,
        }

    # Empty while online: the catalog endpoint answers 403 to anonymous
    # requests, so the usual cause is a missing sign-in, not a broken catalog.
    # Saying which one it is matters — a person told "the catalog is failing"
    # will retry forever instead of signing in.
    client = get_client()
    signed_in = bool(getattr(client, "user", None) is not None)
    if not signed_in:
        return {
            "id": "models",
            "title": "Models",
            "ok": False,
            "detail": ("the catalog answers 403 without a session, so the list "
                       "is empty until you sign in"),
            "action": "Sign in first; the models load with the session.",
            "count": 0,
            "needs_account": True,
        }

    return {
        "id": "models",
        "title": "Models",
        "ok": False,
        "detail": "the model list came back empty while online and signed in",
        "action": "Retry; if it stays empty, the catalog request is failing.",
        "count": 0,
    }


def _build_readiness(only_step: str | None = None) -> dict:
    """Run startup readiness checks (all or a single requested step)."""
    steps_map = {
        "dependencies": _check_dependencies,
        "integrity": _check_integrity,
        "accounts": _check_accounts,
        "arena_chats": _check_arena_chats,
        "google_chats": _check_google_chats,
        "models": _check_models,
    }
    if only_step and only_step in steps_map:
        item = steps_map[only_step]()
        return {"ok": bool(item.get("ok")), "items": [item]}

    items = [fn() for fn in steps_map.values()]
    acc = next((x for x in items if x.get("id") == "accounts"), {})
    any_signed_in = bool(acc.get("arena_signed_in") or acc.get("google_signed_in"))
    # If only Google is signed in, Arena models catalog 403 must not block startup
    if any_signed_in and not acc.get("arena_signed_in"):
        for it in items:
            if it.get("id") in ("models", "arena_chats") and not it.get("ok"):
                it["optional"] = True
    all_ok = any_signed_in and all(it.get("ok") or it.get("optional") for it in items)
    return {
        "ok": all_ok,
        "any_signed_in": any_signed_in,
        "arena_signed_in": bool(acc.get("arena_signed_in")),
        "google_signed_in": bool(acc.get("google_signed_in")),
        "items": items,
    }


def _check_chats() -> dict:
    """Combined chat check: passes if either Arena or Google chats load."""
    arena = _check_arena_chats()
    google = _check_google_chats()
    ok = arena.get("ok", False) or google.get("ok", False)
    count = arena.get("count", 0) + google.get("count", 0)
    detail = []
    if arena.get("detail"):
        detail.append(arena["detail"])
    if google.get("detail"):
        detail.append(google["detail"])
    return {
        "id": "chats",
        "title": "Chats",
        "ok": ok,
        "detail": "; ".join(detail) if ok else "Chats failed to load",
        "action": None if ok else "Reload this step.",
        "count": count,
    }


_READINESS_ORDER = ("dependencies", "integrity", "accounts", "arena_chats", "google_chats", "models")

_READINESS_TITLES = {
    "dependencies": "Dependencies",
    "integrity": "File integrity",
    "accounts": "Accounts",
    "chats": "Chats",
    "arena_chats": "Arena chats",
    "google_chats": "Google chats",
    "models": "Models",
}

_READINESS_CHECKS = {
    "dependencies": _check_dependencies,
    "integrity": _check_integrity,
    "accounts": _check_accounts,
    "arena_chats": _check_arena_chats,
    "google_chats": _check_google_chats,
    "models": _check_models,
}


@app.route("/api/readiness")
def api_readiness():
    """One check per call, so the screen can walk through them in order.

    Without parameters returns the list of checks:
        {"checks": [{"id": ..., "title": ...}, ...]}

    With ``?check=<id>`` (or ``?step=<id>``) runs a single check and returns
    the check object:
        {"id": ..., "title": ..., "ok": ..., "detail": ..., "blocking": ..., ...}
    """
    name = (request.args.get("check") or request.args.get("step") or "").strip()

    if not name:
        return jsonify({
            "checks": [
                {"id": key, "title": _READINESS_TITLES[key]}
                for key in _READINESS_ORDER
            ],
        })

    fn = _READINESS_CHECKS.get(name)
    if fn is None:
        return jsonify({"ok": False, "error": f"unknown check {name!r}"}), 400

    try:
        result = fn()
    except Exception as exc:
        result = {
            "id": name,
            "title": _READINESS_TITLES.get(name, name.title()),
            "ok": False,
            "detail": f"the check itself failed: {type(exc).__name__}: {exc}",
            "action": "Reload this step to retry.",
        }

    # If user signed in only to Google (not Arena), anonymous 403 on Arena models
    # must be marked optional so "Continue anyway" or Google mode is not blocked.
    if name == "models" and not result.get("ok"):
        client = get_client()
        if not getattr(client, "user", None) and not getattr(client, "cookie_str", None):
            g_store = _google_accounts_load()
            has_google = any(
                isinstance(a, dict) and a.get("cookie") and not a.get("expired")
                for a in (g_store.get("accounts") or [])
            )
            if has_google:
                result["optional"] = True

    result["blocking"] = not result.get("optional", False)
    return jsonify(result)


@app.route("/api/status")
def api_status():
    client = get_client()
    out = {
        "authenticated": False, "email": None, "full_name": None, "avatar_url": None,
        "session_error": None, "offline": False, "loading": False,
        "engine_loading": False, "generating": _generation_active(),
        "generating_chat_ids": _generating_chat_ids(),
        "accounts": _accounts_public(), "current_account_id": _current_account_id(),
        "mode": _ui_mode, "modality": _ui_modality, "eval_id": client.eval_id,
        "desktop": _engine_on(), "engine": ENGINE.state(), "permission_mode": _perm_mode(),
        "app_version": APP_VERSION, "workspace_chosen": _chosen_ws() is not None,
        "workspace": str(_workspace_dir()), "projects_dir": str(workspace.PROJECTS_DIR),
        "pending_permissions": len(BROKER.pending()),
        "gateway": _GATEWAY.summary() if _GATEWAY is not None else {"active": False, "state": "off", "servers": 0},
    }
    cookie_user = (parse_cookie_input(client.cookie_str)[2] if client.cookie_str else None) or {}
    ident = _user_identity(cookie_user)
    if _engine_on() and not ENGINE.ready():
        # arena.ai is still loading or waiting on a check; answer now, the UI polls again
        out.update(ident, loading=True, engine_loading=True, authenticated=bool(client.cookie_str))
        return jsonify(out)
    has_cookie_evidence = _signed_in_somewhere(client)
    if not has_cookie_evidence and not _engine_on():
        return jsonify(out)
    # In the desktop app, ask Arena /me even if neither the saved client nor
    # WebView2 cookie enumeration exposes an auth cookie. This adopts a
    # session already present in the persistent Arena window after restart.
    # _check_session caches the answer, so this is not a request per poll.
    #
    user, err = _check_session(client, force=request.args.get("refresh") == "1")
    if user:
        merged = _user_identity(user, ident)
        out.update(merged, authenticated=True)
        # Adopt the verified session into the account store (first run after
        # the multi-account update, or a restore from cookies.txt) and keep
        # the stored cookie fresh as Arena rotates it.
        store = _accounts_load()
        current = next((a for a in store["accounts"] if a.get("id") == store.get("current")), None)
        email = (user.get("email") or "").lower()
        if current is None or (current.get("email") or "").lower() != email:
            _register_account(user, client.cookie_str)
        else:
            _sync_current_account_cookie(client.cookie_str)
        out["accounts"] = _accounts_public()
        out["current_account_id"] = _current_account_id()
    elif err and err.startswith("Network error"):
        out.update(ident, authenticated=has_cookie_evidence, offline=True)
    elif has_cookie_evidence or err != "Not signed in":
        out["session_error"] = err
    return jsonify(out)


@_diag_trace
def _activate_cookie(cookie_str: str, method: str):
    """Adopt a cookie only after arena.ai confirms the session; returns (response, ok)."""
    global _client
    candidate = ArenaClient(cookie_str=cookie_str)
    if _engine_on():
        try:
            imported = ENGINE.import_cookies(cookie_str)
        except Exception:
            LOG.warning("Cookie import failed in the Arena window")  # never log credential material
            imported = False
        if not imported:
            return jsonify({"ok": False, "error": "Could not import cookies. Make sure the Arena window has loaded and try again."}), False
        if not ENGINE.wait_ready(45):
            hint = f" It is waiting for a {ENGINE.challenge} check: press Show arena.ai." if ENGINE.challenge else ""
            return jsonify({"ok": False, "error": "arena.ai did not finish loading." + hint + " Try again in a moment."}), False
        user, err = ENGINE.get_me()
        if user:
            ENGINE.sync_to(candidate)
    else:
        user, err = candidate.get_me()
    if not user:
        return jsonify({"ok": False, "error": f"arena.ai rejected this session ({err}). Sign in on arena.ai again, then copy fresh cookies."}), False
    try:
        _write_cookie_file(candidate.cookie_str)
    except Exception:
        LOG.exception("Could not protect the session cookie")
        return jsonify({"ok": False, "error": "Could not securely save the session cookie."}), False
    _client = candidate
    _me_cache.update(t=time.time(), user=user, err=None)
    _register_account(user, candidate.cookie_str)
    _, _, cookie_user = parse_cookie_input(candidate.cookie_str)
    ident = _user_identity(user, cookie_user or {})
    return jsonify({"ok": True, "method": method, **ident}), True


@app.route("/api/deep-link", methods=["POST"])
def api_deep_link():
    """Receive an arenadesktop:// link from a short-lived second process."""
    supplied = request.headers.get("X-Arena-Instance-Token") or ""
    if not INSTANCE_TOKEN or not hmac.compare_digest(supplied, str(INSTANCE_TOKEN)):
        return jsonify({"ok": False, "error": "invalid instance token"}), 403
    data = request.get_json(silent=True) or {}
    try:
        link = parse_deep_link(data.get("url") or data.get("link"))
    except ValueError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    hook = DEEP_LINK_HOOK
    if hook is None:
        return jsonify({"ok": False, "error": "desktop window is not ready"}), 503
    try:
        accepted = hook(dict(link))
    except Exception:
        LOG.exception("deep link hook failed")
        accepted = False
    if not accepted:
        return jsonify({"ok": False, "error": "desktop window did not accept the link"}), 503
    # The prompt text itself is deliberately not echoed back or logged.
    return jsonify({"ok": True, "action": link.get("action")})


@app.route("/api/models")
def api_models():
    # Mode is part of availability, not a cosmetic UI filter: Battle/Video
    # and Agent have no picker. Agent's internal model is assigned without
    # exposing it, while Max remains a Direct/Text-only manual entry.
    ui_mode = request.args.get("mode", _ui_mode)
    ui_modality = request.args.get("modality", _ui_modality)
    error = _selection_error(ui_mode, ui_modality)
    if error:
        return jsonify({"ok": False, "error": error, "code": "unsupported_selection"}), 400
    api_mod = contracts.api_modality(ui_modality)
    filtered = get_models_for_modality(_catalog_models(force=request.args.get("force") == "1"),
                                        api_mod, mode=ui_mode)
    result = []
    for m in filtered:
        raw_org = m.get("org", m.get("organization", "unknown"))
        if isinstance(raw_org, dict):
            org_name = raw_org.get("name", "unknown").lower()
            org_display = raw_org.get("name", org_name)
        else:
            org_name = str(raw_org).lower()
            org_display = str(raw_org)
        input_support = model_input_support(m)
        result.append({
            "id": m.get("model_id", m.get("id", "")),
            "name": m.get("name", ""),
            "org": org_name,
            "org_display": org_display,
            "provider": m.get("provider", ""),
            "color": ORG_COLOR_MAP.get(org_name, "#C7C2BC"),
            "rank": m.get("rank", m.get("arena_rank")),
            "capabilities": m.get("capabilities", []),
            "supports_image_input": input_support["image"],
            "supports_file_input": input_support["file"],
            "arena_score": m.get("arena_score"),
            "user_selectable": bool(m.get("user_selectable")),
            "is_router": bool(m.get("is_router")),
            "icon_url": m.get("icon_url"),
            "fixed": False,
        })
    return jsonify(result)


_LOGIN_STEPS = ("In your own signed-in arena.ai tab: open DevTools Console, run copy(document.cookie), "
                "then paste the result into the Cookies field here. Or copy all arena-auth-prod-v1 rows "
                "from Application > Cookies.")


@app.route("/api/login", methods=["POST"])
@_diag_trace
def api_login():
    data = request.get_json(silent=True) or {}
    method = data.get("method") or ("auto" if data.get("auto") else "manual")
    if method == "window":
        if not _engine_on():
            return jsonify({"ok": False, "error": "The sign-in window is part of the Arena Desktop app. " + _LOGIN_STEPS}), 400
        _me_cache.update(t=0.0, user=None, err=None)
        ENGINE.open_login()
        return jsonify({"ok": True, "pending": True})
    if method == "auto":
        last_error = None
        for name, finder in (("cdp", fetch_cookies_via_cdp), ("browser_db", _extract_browser_cookies)):
            try:
                found = finder()
            except Exception as e:
                found, last_error = None, f"{name}: {e}"
            if found and contracts.AUTH_COOKIE_PREFIX in found:
                resp, ok = _activate_cookie(found, name)
                if ok:
                    return resp
                last_error = resp.get_json().get("error")
        return jsonify({"ok": False, "snippet": "copy(document.cookie)", "error": (
            last_error or "No signed-in arena.ai session was found in Chrome, Edge or Brave. "
            "Recent Chrome versions lock their cookies so other apps cannot read them.") + " " + _LOGIN_STEPS}), 400
    raw = get_clipboard_text() if method == "clipboard" else data.get("cookie")
    if raw is not None and not isinstance(raw, str):
        return jsonify({"ok": False, "error": "Cookie text must be a string."}), 400
    raw = (raw or "").strip()
    if len(raw) > 65536:
        return jsonify({"ok": False, "error": "Cookie text is too large."}), 400
    if not raw:
        where = "The clipboard is empty." if method == "clipboard" else "No cookie text was given."
        return jsonify({"ok": False, "error": f"{where} {_LOGIN_STEPS}"}), 400
    cookie_str, cookie_dict, _ = parse_cookie_input(raw)
    if not any(k.startswith(contracts.AUTH_COOKIE_PREFIX) for k in cookie_dict):
        return jsonify({"ok": False, "error": "That text has no arena-auth-prod-v1 cookie, so it is not an arena.ai "
                        "session. " + _LOGIN_STEPS}), 400
    # Do not retain unrelated website cookies pasted alongside the auth chunks.
    auth_cookies = "; ".join(f"{k}={v}" for k, v in cookie_dict.items() if k.startswith(contracts.AUTH_COOKIE_PREFIX))
    # Adding an account by cookies while signed in: keep the current
    # account's freshest (rotated) cookie so it stays switchable.
    try:
        _sync_current_account_cookie(get_client().cookie_str)
    except Exception:
        pass
    resp, ok = _activate_cookie(auth_cookies, method)
    return (resp, 200) if ok else (resp, 401)


@app.route("/api/login/poll")
@_diag_trace
def api_login_poll():
    """Sign-in window: report once the arena.ai page holds a confirmed account session."""
    if not _engine_on():
        return jsonify({"ok": False, "done": True, "error": "The sign-in window is part of the desktop app."})
    st = ENGINE.state()
    LOG.info("[arena-login] poll state=%s", st)
    if not ENGINE.ready() and not st["login_open"]:
        return jsonify({"ok": False, "done": True, "error": "The sign-in window was closed before sign-in finished."})
    if not ENGINE.ready():
        return jsonify({"ok": False, "done": False, "hint": "Waiting for arena.ai to finish loading..."})
    # Check Arena's /me directly, even when WebView2 does not enumerate auth
    # cookies. Falls back to _me_from_jar() when the page is not ready yet.
    # cookies. Do this once more after a manual close too: the user may have
    # completed sign-in and closed the window before the previous poll ran.
    try:
        user, err = ENGINE.get_me(timeout=2.5)
    except TypeError:
        user, err = ENGINE.get_me()
    if not user or not _user_identity(user)["email"]:
        err = err or "Signed in as a guest only. Sign in with Google or email in the arena.ai window."
        login_open = ENGINE.state()["login_open"]
        LOG.info("[arena-login] poll pending: err=%r login_open=%s", err, login_open)
        return jsonify({"ok": False, "done": not login_open, "hint": err,
                        "error": None if login_open else "The sign-in window was closed before sign-in finished."})
    LOG.info("[arena-login] poll confirmed user=%s; closing window", _user_identity(user)["email"])
    ENGINE.sync_to(get_client())
    _me_cache.update(t=time.time(), user=user, err=None)
    _register_account(user, get_client().cookie_str)
    ENGINE.finish_login()
    return jsonify({"ok": True, "done": True, "accounts": _accounts_public(), **_user_identity(user)})


@app.route("/api/logout", methods=["POST"])
def api_logout():
    global _client
    current = _current_account_id()
    if current:
        _remove_account(current)
    if COOKIE_FILE.exists():
        COOKIE_FILE.unlink()
    if _engine_on():
        ENGINE.logout()
    _client = ArenaClient(cookie_str=None)
    _me_cache.update(t=0.0, user=None, err=None)
    return jsonify({"ok": True, "accounts": _accounts_public()})


@app.route("/api/accounts")
def api_accounts():
    store = _accounts_load()
    return jsonify({"accounts": _accounts_public(store), "current_id": store.get("current")})


@app.route("/api/accounts/switch", methods=["POST"])
def api_account_switch():
    """Switch the whole app (Arena window + API client) to a saved account."""
    data = request.get_json(silent=True) or {}
    account_id = str(data.get("id") or "")
    store = _accounts_load()
    record = next((a for a in store["accounts"] if a.get("id") == account_id), None)
    if record is None:
        return jsonify({"ok": False, "error": "That account is not saved in this app."}), 404
    if _generation_active():
        return jsonify({"ok": False, "error": "Finish or stop the running generations before switching accounts."}), 409
    cookie = record.get("cookie") or ""
    if not cookie:
        _mark_account_expired(account_id)
        return jsonify({"ok": False, "expired": True, "accounts": _accounts_public(),
                        "error": "This account has no saved session. Sign in to it again."}), 401
    # Keep the freshest (rotated) cookie for the account we are leaving.
    try:
        _sync_current_account_cookie(get_client().cookie_str)
    except Exception:
        pass
    resp, ok = _activate_cookie(cookie, "account-switch")
    payload = resp.get_json(silent=True) or {}
    if not ok:
        _mark_account_expired(account_id)
        payload.update({"expired": True, "accounts": _accounts_public()})
        return jsonify(payload), 401
    payload["accounts"] = _accounts_public()
    return jsonify(payload)


@app.route("/api/accounts/add", methods=["POST"])
@_diag_trace
def api_account_add():
    """Open the sign-in window for a NEW account without signing the current
    one out: its stored session stays in the account list and can be
    switched back to at any time."""
    if _generation_active():
        return jsonify({"ok": False, "error": "Finish or stop the running generations before adding an account."}), 409
    if not _engine_on():
        return jsonify({"ok": False, "error": "The sign-in window is part of the Arena Desktop app. "
                        "Use Sign in with cookies to add another account here."}), 400
    try:
        _sync_current_account_cookie(get_client().cookie_str)
    except Exception:
        pass
    _me_cache.update(t=0.0, user=None, err=None)
    ENGINE.clear_session_cookies()
    ENGINE.open_login()
    return jsonify({"ok": True, "pending": True})


@app.route("/api/accounts/remove", methods=["POST"])
def api_account_remove():
    data = request.get_json(silent=True) or {}
    account_id = str(data.get("id") or "")
    store = _accounts_load()
    if account_id == store.get("current"):
        return jsonify({"ok": False, "error": "This is the current account. Use Sign out to remove it."}), 400
    _remove_account(account_id)
    return jsonify({"ok": True, "accounts": _accounts_public()})


_SETTINGS_ALLOWLIST = frozenset({
    "theme", "accent", "font_size", "font_family", "chat_width", "density",
    "bg_glow", "code_wrap", "reduce_motion", "theme_sync_terminal", "google_oled_black",
    "show_welcome", "auto_scroll", "send_on_enter",
    "workspace_dir", "default_mode", "default_modality", "model_a", "model_b",
    "sidebar_collapsed", "sound", "notifications", "check_updates", "permission_mode",
    "gateway_enabled", "gateway_auto", "gateway_servers", "gateway_workspace",
    "gateway_tunnel_protocol",
    "update_check", "beta_updates", "elo_enabled", "auto_continue", "notify_sound",
    "pacing", "pacing_preset", "cheap_subagents", "multi_session_subagents",
    "account_failover", "tray_enabled", "layout", "arena_connectors_off",
    "memory_enabled", "cross_tab_memory", "persona", "show_reasoning", "auto_copy",
    "max_history", "browser", "agent_kind", "skills_disabled",
    "browser_tools_enabled", "browser_headless",
})

# Keys that mean something per track (they follow the mode switch); the rest
# stay app-wide, because a font size or a window layout is not a chat setting.
_TRACKED_SETTING_KEYS = frozenset({
    "workspace_dir", "default_mode", "default_modality", "model_a", "model_b",
    "permission_mode", "memory_enabled", "cross_tab_memory", "gateway_enabled", "gateway_auto",
    "gateway_servers", "gateway_workspace", "gateway_tunnel_protocol",
    "persona", "show_reasoning", "auto_copy", "auto_continue", "elo_enabled",
    "cheap_subagents", "multi_session_subagents", "account_failover", "pacing",
    "pacing_preset", "browser", "agent_kind", "skills_disabled",
    "browser_tools_enabled", "browser_headless",
})


def _validate_workspace_dir(raw: object) -> tuple[str | None, str | None]:
    """Validate a user-provided workspace_dir setting (returns (clean_path, error_msg))."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return "", None
    if not isinstance(raw, str):
        return None, "workspace_dir must be a folder path string."
    root = Path(raw.strip().strip('"')).expanduser()
    if not root.is_absolute():
        return None, "Use a full folder path, like /home/you/project"
    root = root.resolve()
    if root == Path(root.anchor) or root == Path.home().resolve():
        return None, "Pick a project folder, not a whole drive or your home folder."
    return str(root), None


@app.route("/api/settings", methods=["GET", "POST"])
def api_settings():
    if request.method == "GET":
        cfg = load_config()
        if _request_track() == "google":
            view = dict(cfg)
            view.update(_google_scope())
            view["track"] = "google"
            return jsonify(view)
        return jsonify(cfg)
    data = request.get_json(silent=True) or {}
    patch = {key: value for key, value in data.items() if key in _SETTINGS_ALLOWLIST}
    from arena import themes as _themes
    patch = _themes.normalize_appearance_patch(patch)
    if "workspace_dir" in patch:
        clean_ws, ws_err = _validate_workspace_dir(patch["workspace_dir"])
        if ws_err:
            return jsonify({"ok": False, "error": ws_err, "code": "bad_workspace"}), 400
        patch["workspace_dir"] = clean_ws
    shared = {k: v for k, v in patch.items() if k not in _TRACKED_SETTING_KEYS}
    tracked = {k: v for k, v in patch.items() if k in _TRACKED_SETTING_KEYS}
    if shared:
        _update_config(lambda cfg: cfg.update(shared))
    if tracked:
        _settings_store(tracked)
    return jsonify({"ok": True, "track": _request_track()})


def _google_usage() -> dict:
    """Usage for the Google track: its turns live in its own chats."""
    import datetime
    days: dict = {}
    total = 0
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        data = _load_chat(item["id"]) or {}
        day = str(data.get("updated_at") or "")[:10] or datetime.date.today().isoformat()
        sends = sum(1 for m in data.get("messages") or []
                    if isinstance(m, dict) and m.get("role") == "assistant")
        total += sends
        bucket = days.setdefault(day, {})
        row = bucket.setdefault("google-ai-mode", {"sends": 0, "by_modality": {},
                                                   "rate_limits": 0, "models": {},
                                                   "email": "Google AI mode"})
        row["sends"] += sends
        row["by_modality"]["text"] = row["by_modality"].get("text", 0) + sends
        row["models"]["google-ai-mode"] = row["models"].get("google-ai-mode", 0) + sends
    return {"today": datetime.date.today().isoformat(),
            "current_account": "google-ai-mode",
            "track": "google",
            "total_sends": total,
            "days": days,
            "events": []}


@app.route("/api/usage")
def api_usage():
    import datetime
    if _request_track() == "google":
        return jsonify(_google_usage())
    store = _usage()
    return jsonify({"today": datetime.date.today().isoformat(),
                    "current_account": _current_account_id(),
                    "track": "arena",
                    "days": store.get("days") or {},
                    "events": list(reversed(store.get("events") or []))})


@app.route("/api/gateway")
def api_gateway():
    cfg = load_config()
    if _request_track() == "google":
        # The switch is stored per track; the Google track simply never
        # exposes anything, so this is where its value is read from.
        merged = dict(cfg)
        merged.update({k: v for k, v in _google_scope().items()
                       if k.startswith("gateway_")})
        cfg = merged
    available = []
    try:
        for name, srv in (connectors.configured_servers() or {}).items():
            available.append({"name": name, "enabled": bool(srv.get("enabled")),
                              "transport": srv.get("transport", "stdio")})
    except Exception:
        pass
    workspace_root = _chosen_ws()
    return jsonify({
        "enabled": _gateway_enabled(cfg),
        "auto": cfg.get("gateway_auto") is not False,
        "chosen": cfg.get("gateway_servers") if isinstance(cfg.get("gateway_servers"), list) else None,
        "available": available,
        "workspace": {
            "available": workspace_root is not None,
            "folder": str(workspace_root) if workspace_root is not None else "",
            "exposed": _gateway_workspace_on(cfg),
        },
        "session": _gateway().status(include_pairing=True),
    })


@app.route("/api/gateway/start", methods=["POST"])
def api_gateway_start():
    cfg = load_config()
    if not _gateway_enabled(cfg):
        return jsonify({"error": "Agent Gateway is off. Enable it in Settings -> Gateway first.",
                        "code": "gateway_off"}), 403
    servers = _gateway_servers(cfg)
    if not servers:
        return jsonify({"error": "Nothing to expose: enable a local MCP server under Connectors (Local MCP) or pick a Workspace folder first.",
                        "code": "no_servers"}), 400
    status = _gateway().start(servers, wait_seconds=65,
                              preferred_protocol=_gateway_preferred_protocol(cfg))
    if status.get("state") == "on":
        _gateway_learn_protocol(status)
    if status["state"] == "starting":
        return jsonify({"ok": True, "session": status}), 202
    if status["state"] == "needs_cloudflared":
        return jsonify({"error": "cloudflared is not installed", "code": "cloudflared_missing",
                        "session": status}), 409
    if status["state"] != "on":
        return jsonify({"error": status.get("error") or "The gateway failed to start.",
                        "code": "gateway_failed", "session": status}), 502
    return jsonify({"ok": True, "session": status})


@app.route("/api/gateway/stop", methods=["POST"])
def api_gateway_stop():
    _NATIVE_SUBAGENTS.cancel_all()
    with _SUBAGENT_CONTEXTS_LOCK:
        _SUBAGENT_CONTEXTS.clear()
    return jsonify({"ok": True, "session": _gateway().stop("stopped")})


@app.route("/api/components")
def api_components():
    refresh = request.args.get("refresh") in ("1", "true")
    payload = {"components": components.detect(refresh=refresh)}
    payload.update(components.install_status())
    return jsonify(payload)


@app.route("/api/components/install", methods=["POST"])
def api_components_install():
    data = request.get_json(silent=True) or {}
    result = components.start_install(str(data.get("id") or ""))
    return jsonify(result), (200 if result.get("ok") else 400)


@app.route("/api/mode", methods=["POST"])
def api_mode():
    global _ui_mode, _ui_modality
    data = request.get_json(silent=True) or {}
    mode = data.get("mode", "battle")
    if mode not in contracts.UI_MODES:
        return jsonify({"ok": False, "error": f"Invalid mode: {mode}",
                        "code": "unsupported_selection"}), 400
    # Switching mode never fails on the previously selected work type:
    # Agent simply runs as Text (its work-type selector is hidden), and an
    # Auto/Video selection only survives in Battle. An explicit modality in
    # the same request is honored after the same normalization.
    requested = data.get("modality") if isinstance(data.get("modality"), str) and data.get("modality") else _ui_modality
    mode, modality = contracts.normalize_ui_selection(mode, requested)
    api_mode_val = contracts.api_mode(mode)
    client = get_client()
    client.active_mode = api_mode_val
    client.active_modality = contracts.api_modality(modality)
    client.eval_id = None
    _ui_mode, _ui_modality = mode, modality
    return jsonify({"ok": True, "mode": mode, "api_mode": api_mode_val,
                    "modality": modality, "api_modality": client.active_modality})


@app.route("/api/modality", methods=["POST"])
def api_modality():
    global _ui_modality
    data = request.get_json(silent=True) or {}
    modality = data.get("modality", "chat")
    if _ui_mode == "agent":
        # Agent has no work-type selector; a stale modality call is a no-op
        # that lands on Text instead of an error the user cannot fix in UI.
        modality = "text"
    error = _selection_error(_ui_mode, modality)
    if error:
        return jsonify({"ok": False, "error": error, "code": "unsupported_selection"}), 400
    api_mod = contracts.api_modality(modality)
    client = get_client()
    client.active_modality = api_mod
    client.eval_id = None
    _ui_modality = modality
    return jsonify({"ok": True, "modality": modality, "api_modality": api_mod})


@app.route("/api/new", methods=["POST"])
def api_new_chat():
    global _conversation_history, _current_chat_id
    data = request.get_json(silent=True) or {}
    raw_track = str(data.get("track") or "arena").strip().lower()
    track = raw_track if raw_track in providers.ALL_TRACK_IDS else "arena"
    client = get_client()
    client.eval_id = None
    client.sources.clear()
    _conversation_history = []
    _current_chat_id = str(uuid.uuid4())
    ws = _norm_workspace_path(data.get("workspace")) if data.get("workspace") else (_norm_workspace_path(_chosen_ws()) or "")
    return jsonify({"ok": True, "chat_id": _current_chat_id, "track": track, "workspace": ws})


@app.route("/api/history")
def api_history():
    return jsonify(_conversation_history)


@app.route("/api/chats")
def api_chats_list():
    return jsonify(_list_chats())


@app.route("/api/chats/<chat_id>")
def api_chat_load(chat_id):
    global _conversation_history, _current_chat_id, _ui_mode, _ui_modality
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    # Reopening a chat must restore the server-side mode as well as the UI.
    # Otherwise a follow-up could silently be sent as a different type of chat.
    saved_mode, saved_modality = data.get("mode"), data.get("modality")
    if saved_mode in MODE_API_MAP and saved_modality in MODALITY_API_MAP:
        # Legacy chats may contain combinations Arena never supported (for
        # example Direct+Video or Agent+Code).  Normalize the live state and
        # the returned copy; do not silently restore an impossible request.
        _ui_mode, _ui_modality = contracts.normalize_ui_selection(saved_mode, saved_modality)
        if _ui_modality == "auto" and data.get("messages"):
            # Auto only exists before the first message; a started chat was
            # resolved to a concrete modality (legacy saves meant Text).
            _ui_modality = "text"
        data = dict(data, mode=_ui_mode, modality=_ui_modality)
    if data.get("mode") == "agent":
        # The internally assigned Agent model is an implementation detail and
        # is never a user-facing choice or label.  Keep the on-disk copy for
        # server-side continuation, but sanitize the copy sent to the UI.
        clean_messages = []
        for message in data.get("messages") or []:
            if isinstance(message, dict) and message.get("role") == "assistant":
                message = dict(message, names={"a": "Agent", "b": None})
            clean_messages.append(message)
        data = dict(data, model_a=None, model_b=None, messages=clean_messages)
    _current_chat_id = chat_id
    _conversation_history = data.get("messages", [])
    client = get_client()
    client.active_mode = contracts.api_mode(_ui_mode)
    client.active_modality = contracts.api_modality(_ui_modality)
    client.eval_id = data.get("eval_id")
    data = dict(data, history_chars=_history_chars(data.get("messages") or []))
    return jsonify(data)


@app.route("/api/chats/<chat_id>/webdev-recheck", methods=["POST"])
def api_chat_webdev_recheck(chat_id):
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    store = _accounts_load()
    if not _chat_visible(data, store.get("current"), _first_account_id(store)):
        return jsonify({"error": "Chat not found"}), 404
    if _chat_generating(chat_id):
        return jsonify({"ok": False, "code": "busy"}), 409
    if data.get("modality") != "code":
        return jsonify({"ok": True, "previews": []})
    messages = data.get("messages") or []
    client = get_client()
    found = []
    # Recheck only the latest assistant turn; older turns are already stored.
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "assistant":
            continue
        ids = message.get("arena_message_ids") or {}
        artifacts = message.setdefault("artifacts", [])
        for lane, mid in ids.items():
            if lane not in ("a", "b") or any(x.get("lane", "a") == lane and x.get("url") for x in artifacts if isinstance(x, dict)):
                continue
            try:
                url = _webdev_metadata(client, mid)
                conv = {"preview_artifacts": artifacts}
                if url and _record_preview(conv, lane, url):
                    found.append({"msg_index": index, "lane": lane, "url": url})
            except Exception:
                LOG.debug("webdev preview recheck failed", exc_info=True)
        break
    # The network lookup can overlap a new send or another local save. Re-read
    # under the same lock as chat writes and match by Arena message ID, never
    # write the stale pre-request snapshot back over newer user messages.
    saved = []
    if found:
        with _chat_setup_lock, _chat_file_lock:
            current_store = _accounts_load()
            latest = _load_chat(chat_id)
            if (latest and not _chat_generating(chat_id)
                    and _chat_visible(latest, current_store.get("current"), _first_account_id(current_store))):
                latest_messages = latest.get("messages") or []
                for preview in found:
                    original = messages[preview["msg_index"]]
                    mid = (original.get("arena_message_ids") or {}).get(preview["lane"])
                    for index, message in enumerate(latest_messages):
                        if (isinstance(message, dict) and message.get("role") == "assistant"
                                and (message.get("arena_message_ids") or {}).get(preview["lane"]) == mid):
                            artifacts = message.setdefault("artifacts", [])
                            if _record_preview({"preview_artifacts": artifacts}, preview["lane"], preview["url"]):
                                saved.append(dict(preview, msg_index=index))
                            break
                if saved:
                    _save_chat(chat_id, latest.get("title") or "Chat", latest_messages,
                               mode=latest.get("mode") or "direct", modality=latest.get("modality") or "code",
                               model_a=latest.get("model_a"), model_b=latest.get("model_b"), eval_id=latest.get("eval_id"))
    return jsonify({"ok": True, "previews": saved})


@app.route("/api/chats/<chat_id>/refresh", methods=["POST"])
def api_chat_refresh(chat_id):
    """Pull later arena.ai turns into an already-linked local chat.

    Importing used to be a one-time snapshot: if the same conversation was
    continued in a browser, the desktop copy silently stayed behind.  This
    endpoint downloads the authoritative Arena transcript again and merges it
    without duplicating the turns already present locally.  It deliberately
    refuses to pretend a refresh happened when Arena does not return a
    readable transcript for a non-empty local chat.
    """
    global _conversation_history
    if not _validate_chat_id(chat_id):
        return jsonify({"error": "Invalid chat id", "code": "bad_request"}), 400
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found", "code": "not_found"}), 404
    if _chat_generating(chat_id):
        return jsonify({"error": "This chat is generating right now. Refresh it when the answer finishes.",
                        "code": "busy"}), 409

    native = data.get("native") if isinstance(data.get("native"), dict) else {}
    session_id = native.get("session_id")
    is_agentic = data.get("agent_backend") == "arena" or bool(session_id)
    remote_id = session_id or data.get("eval_id")
    if not remote_id:
        return jsonify({"error": "This chat is not linked to an arena.ai conversation, so there is nothing to refresh.",
                        "code": "unlinked"}), 422

    local_messages = data.get("messages") if isinstance(data.get("messages"), list) else []
    if is_agentic:
        session, error, status = _arena_get_json(
            contracts.PATHS["chat_session"].format(
                session_id=urllib.parse.quote(str(remote_id))), timeout=45)
        if error:
            code = 503 if status == 0 else status
            return jsonify({"ok": False, "error": error, "code": "arena_refresh"}), code
        if not isinstance(session, dict):
            return jsonify({"ok": False, "error": "Arena did not return a readable Agent transcript.",
                            "code": "arena_refresh"}), 422
        remote_messages = history_sync.agentic_messages(session)
        if local_messages and not remote_messages:
            return jsonify({"ok": False, "error": "Arena did not return a readable Agent transcript.",
                            "code": "arena_refresh"}), 422
        with _chat_file_lock:
            if _chat_generating(chat_id):
                return jsonify({"error": "This chat started generating during refresh. Try again when it finishes.",
                                "code": "busy"}), 409
            latest = _load_chat(chat_id) or data
            latest_msgs = latest.get("messages") if isinstance(latest.get("messages"), list) else []
            latest_native = latest.get("native") if isinstance(latest.get("native"), dict) else native
            merged, added = history_sync.merge_messages(latest_msgs, remote_messages)
            title = history_sync.agentic_title(session) or latest.get("title") or "Arena Agent"
            cursor = history_sync.agentic_last_event_id(session)
            cursor = _native_cursor_max(latest_native.get("last_event_id"), cursor)
            native_out = dict(latest_native)
            native_out.update({
                "backend": "arena",
                "session_id": str(remote_id),
                "trigger_address": latest_native.get("trigger_address") or str(remote_id),
                "last_event_id": cursor,
                "needs_drain": False if cursor else bool(latest_native.get("needs_drain")),
            })
            _save_chat(chat_id, title=title, messages=merged, mode="agent", modality="text",
                       model_a=None, model_b=None, eval_id=str(remote_id),
                       source=latest.get("source") or "arena", agent_backend="arena",
                       native=native_out)
        kind = "agentic"
    else:
        session, error, status = _arena_get_json(
            contracts.PATHS["evaluation"].format(
                eval_id=urllib.parse.quote(str(remote_id))), timeout=45)
        if error:
            code = 503 if status == 0 else status
            return jsonify({"ok": False, "error": error, "code": "arena_refresh"}), code
        try:
            converted = history_sync.session_to_local(session, model_name=_model_name)
        except Exception as exc:
            return jsonify({"ok": False, "error": f"Could not read this Arena chat: {exc}",
                            "code": "arena_refresh"}), 422
        remote_messages = converted.get("messages") or []
        if local_messages and not remote_messages:
            return jsonify({"ok": False, "error": "Arena did not return a readable transcript.",
                            "code": "arena_refresh"}), 422
        with _chat_file_lock:
            if _chat_generating(chat_id):
                return jsonify({"error": "This chat started generating during refresh. Try again when it finishes.",
                                "code": "busy"}), 409
            latest = _load_chat(chat_id) or data
            latest_msgs = latest.get("messages") if isinstance(latest.get("messages"), list) else []
            merged, added = history_sync.merge_messages(latest_msgs, remote_messages)
            title = converted.get("title") or latest.get("title") or "Arena chat"
            _save_chat(chat_id, title=title, messages=merged,
                       mode=latest.get("mode") or converted.get("mode") or "battle",
                       modality=latest.get("modality") or converted.get("modality") or "text",
                       model_a=latest.get("model_a") or converted.get("model_a"),
                       model_b=latest.get("model_b") or converted.get("model_b"),
                       eval_id=str(remote_id), source=latest.get("source") or "arena")
        kind = "evaluation"

    if _current_chat_id == chat_id:
        _conversation_history = merged
        get_client().eval_id = str(remote_id)
    LOG.info("chat refresh: chat=%s kind=%s added=%s total=%s", chat_id[:8], kind, added, len(merged))
    return jsonify({"ok": True, "chat_id": chat_id, "kind": kind,
                    "added": added, "total": len(merged), "title": title})


@app.route("/api/chats/<chat_id>/compact", methods=["POST"])
def api_chat_compact(chat_id):
    """Arm a context reset: the next message starts a fresh Arena session
    seeded with a digest of everything so far.  The local transcript is
    untouched; only the server-side context restarts."""
    if not _validate_chat_id(chat_id):
        return jsonify({"error": "Invalid chat id", "code": "bad_request"}), 400
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found", "code": "not_found"}), 404
    if _chat_generating(chat_id):
        return jsonify({"error": "Wait for the current answer to finish, then compact.",
                        "code": "busy"}), 409
    if (data.get("modality") or "") in ("image", "video"):
        return jsonify({"error": "Compact is for text conversations.",
                        "code": "unsupported"}), 400
    messages = list(data.get("messages") or [])
    real = [m for m in messages if isinstance(m, dict) and m.get("role") in ("user", "assistant")]
    if len(real) < 2:
        return jsonify({"error": "There is nothing to compact yet.",
                        "code": "empty"}), 400
    digest = _build_digest(data)
    memory_path = _append_digest_to_memory(data, digest)
    marker = {"role": "notice", "compact": True, "digest_chars": len(digest),
              "text": "Context compacted \u2014 this conversation continues in a fresh "
                      "Arena session with a summary of everything above."}
    messages.append(marker)
    try:
        _save_chat(chat_id, title=data.get("title") or "Conversation", messages=messages,
                   mode=data.get("mode") or "battle", modality=data.get("modality") or "text",
                   model_a=data.get("model_a"), model_b=data.get("model_b"),
                   eval_id=None, tools_guide=False, mcp_guide_hash="",
                   agent_backend=data.get("agent_backend"), native={},
                   memory_hash="", pending_digest=digest)
    except Exception:
        LOG.exception("compact save failed")
        return jsonify({"error": "Could not save the compacted chat.", "code": "save_failed"}), 500
    return jsonify({"ok": True, "digest_chars": len(digest),
                    "history_chars": len(digest),
                    "memory_saved": bool(memory_path), "notice": marker["text"]})


@app.route("/api/skills", methods=["GET"])
def api_skills_list():
    """Every skill for the agents' folder, switched-off ones included, with load problems."""
    root = _workspace_dir()
    disabled = _settings_value("skills_disabled")
    disabled = [str(n) for n in disabled] if isinstance(disabled, list) else []
    found = skills.load_skills(root)
    return jsonify({
        "ok": True,
        "folder": str(root),
        "skills_dir": str(root / skills.ARENA_SKILLS_DIR),
        "skills": [
            {"name": s.name, "description": s.description, "source": s.source,
             "tools": list(s.tools), "enabled": s.name not in disabled}
            for s in found.skills
        ],
        "problems": list(found.problems),
        "shadows": list(found.shadows),
    })


@app.route("/api/skills/toggle", methods=["POST"])
def api_skills_toggle():
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip().lower()
    if not skills.NAME_RE.match(name):
        return jsonify({"ok": False, "error": "Not a valid skill name."}), 400
    current = _settings_value("skills_disabled")
    disabled = [str(n) for n in current] if isinstance(current, list) else []
    disabled = [n for n in disabled if n != name]
    if data.get("enabled") is False:
        disabled.append(name)
    _settings_store({"skills_disabled": sorted(set(disabled))})
    return jsonify({"ok": True, "name": name, "enabled": data.get("enabled") is not False})


@app.route("/api/skills", methods=["POST"])
def api_skills_create():
    """Write a new project skill to <folder>/.arena/skills/<name>.md (never overwrites)."""
    data = request.get_json(silent=True) or {}
    name = str(data.get("name") or "").strip().lower()
    description = " ".join(str(data.get("description") or "").split())
    body = str(data.get("body") or "")
    tools = [" ".join(str(t).split()) for t in (data.get("tools") or []) if " ".join(str(t).split())]
    if not skills.NAME_RE.match(name):
        return jsonify({"ok": False, "error": "Skill names use lowercase letters, digits and dashes."}), 400
    text = skills.render_skill(name, description, tools, body)
    skill, problem = skills.parse_skill(text, name, "workspace")
    if skill is None:
        return jsonify({"ok": False, "error": problem}), 400
    root = _workspace_dir().expanduser().resolve()
    target_dir = root / skills.ARENA_SKILLS_DIR
    try:
        # Check every path component from root down to .arena/skills before mkdir,
        # so a symlinked .arena folder can never cause directories to be created outside root.
        walk = root
        for part in Path(skills.ARENA_SKILLS_DIR).parts:
            walk = walk / part
            if walk.is_symlink():
                return jsonify({"ok": False, "error": ".arena/skills is a link outside the folder; refusing to write."}), 400
            if walk.exists():
                resolved_walk = walk.resolve()
                if resolved_walk != root and root not in resolved_walk.parents:
                    return jsonify({"ok": False, "error": ".arena/skills is a link outside the folder; refusing to write."}), 400
        target_dir.mkdir(parents=True, exist_ok=True)
        # Re-verify after creation.
        if target_dir.resolve() != root / skills.ARENA_SKILLS_DIR:
            return jsonify({"ok": False, "error": ".arena/skills is a link outside the folder; refusing to write."}), 400
        with open(target_dir / f"{name}.md", "x", encoding="utf-8") as handle:
            handle.write(text)
    except FileExistsError:
        return jsonify({"ok": False, "error": f"A skill named {name} already exists in this folder."}), 409
    except OSError as exc:
        LOG.warning("creating skill %s failed: %s", name, exc)
        return jsonify({"ok": False, "error": "Could not write the skill file."}), 500
    return jsonify({"ok": True, "name": name, "path": str(target_dir / f"{name}.md"),
                    "notes": list(skill.notes)})


@app.route("/api/memory")
def api_memory_get():
    folder = _chosen_ws()
    memory_file = _global_memory_file()
    cross_text, cross_count = _cross_tab_memory(folder) if folder else ("", 0)
    return jsonify({
        "enabled": _memory_enabled(),
        "cross_tab_enabled": _cross_tab_memory_enabled(),
        "cross_tab_preview": cross_text,
        "cross_tab_count": cross_count,
        "track": _request_track(),
        "folder": str(folder) if folder else None,
        "global": _read_memory_file(memory_file, 100_000),
        "workspace": (_read_memory_file(Path(folder) / MEMORY_FILE_NAME, 100_000)
                      if folder else None),
    })


@app.route("/api/memory", methods=["POST"])
def api_memory_save():
    data = request.get_json(silent=True) or {}
    folder = _chosen_ws()
    memory_file = _global_memory_file()
    try:
        if isinstance(data.get("global"), str):
            if memory_file.is_symlink():
                return jsonify({"error": "Refusing to write through a symlinked memory file.", "code": "bad_path"}), 400
            memory_file.parent.mkdir(parents=True, exist_ok=True)
            memory_file.write_text(data["global"], encoding="utf-8")
        if isinstance(data.get("workspace"), str) and folder:
            Path(folder).mkdir(parents=True, exist_ok=True)
            ws_mem = _safe_folder_file(folder, MEMORY_FILE_NAME)
            if ws_mem is None:
                return jsonify({"error": "Refusing to write through a symlinked MEMORY.md.", "code": "bad_path"}), 400
            ws_mem.write_text(data["workspace"], encoding="utf-8")
    except OSError as e:
        return jsonify({"error": f"Could not save memory: {e}", "code": "save_failed"}), 500
    patch = {}
    if "enabled" in data:
        patch["memory_enabled"] = bool(data.get("enabled"))
    if "cross_tab_enabled" in data:
        patch["cross_tab_memory"] = bool(data.get("cross_tab_enabled"))
    if patch:
        _settings_store(patch)
    cross_text, cross_count = _cross_tab_memory(folder) if folder else ("", 0)
    return jsonify({"ok": True, "enabled": _memory_enabled(),
                    "cross_tab_enabled": _cross_tab_memory_enabled(),
                    "cross_tab_preview": cross_text,
                    "cross_tab_count": cross_count,
                    "track": _request_track(),
                    "folder": str(folder) if folder else None})


@app.route("/api/memory/sync-tabs", methods=["POST"])
def api_memory_sync_tabs():
    """Snapshot the active project's recent sibling-tab summaries into MEMORY.md."""
    folder = _chosen_ws()
    if not folder:
        return jsonify({"error": "Select a project folder first.", "code": "no_workspace"}), 400
    cross_text, count = _cross_tab_memory(folder)
    if not cross_text or not count:
        return jsonify({"error": "No completed sibling tabs in this folder yet.",
                        "code": "empty"}), 400
    path = _safe_folder_file(folder, MEMORY_FILE_NAME)
    if path is None:
        return jsonify({"error": "Refusing to update a symlinked MEMORY.md.", "code": "bad_path"}), 400
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    entry = f"\n## Cross-tab snapshot \u2014 {stamp}\n\n{cross_text}\n"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            current = path.read_text(encoding="utf-8")
        else:
            current = ("# Project memory\n\nPersistent notes shared across Arena Desktop "
                       "chats in this folder, kept by the user and the models.\n")
        updated = current.rstrip() + "\n" + entry
        path.write_text(updated, encoding="utf-8")
    except OSError as e:
        return jsonify({"error": f"Could not update MEMORY.md: {e}", "code": "save_failed"}), 500
    return jsonify({"ok": True, "count": count, "path": str(path),
                    "workspace": _read_memory_file(path, 100_000, root=Path(folder))})


_update_cache = {"t": 0.0, "data": None}


def _version_tuple(v) -> tuple:
    raw = str(v or "").strip().lstrip("v")
    core_str, _, pre = raw.partition("-")
    core_str = core_str.split("+", 1)[0]
    core = []
    for bit in core_str.split("."):
        try:
            core.append(int(bit))
        except ValueError:
            core.append(0)
    while len(core) < 3:
        core.append(0)
    # Semver: a release (1) sorts higher than any prerelease (0, pre) of the same core.
    pre_parts = tuple(int(p) if p.isdigit() else p for p in re.split(r"[.-]", pre)) if pre else ()
    return (tuple(core), 0 if pre else 1, pre_parts)


@app.route("/api/update-check")
def api_update_check():
    """Compare APP_VERSION with the latest GitHub release (cached 6h).

    With the beta channel on, the newest pre-release counts too; each
    channel keeps its own cache slot."""
    cfg = load_config()
    enabled = cfg.get("update_check") is not False
    beta = cfg.get("beta_updates") is True
    channel = "beta" if beta else "stable"
    force = request.args.get("force") == "1"
    now = time.time()
    slot = _update_cache.setdefault(channel, {"t": 0.0, "data": None})
    if not force and slot["data"] and now - slot["t"] < 6 * 3600:
        return jsonify(dict(slot["data"], enabled=enabled, cached=True))
    data = {"current": APP_VERSION, "latest": None, "update": False, "url": None,
            "error": None, "channel": channel, "prerelease": False}
    repo = "https://api.github.com/repos/GeneticxCln/Arena-Desktop-Linux"
    url = f"{repo}/releases?per_page=10" if beta else f"{repo}/releases/latest"
    try:
        r = requests.get(url,
                         headers={"Accept": "application/vnd.github+json",
                                  "User-Agent": f"Arena-Desktop/{APP_VERSION}"}, timeout=6)
        if r.status_code == 200:
            payload = r.json()
            if beta:
                payload = next((x for x in payload if isinstance(x, dict) and not x.get("draft")), {})
            latest = str(payload.get("tag_name") or "").lstrip("v")
            data["latest"] = latest or None
            data["url"] = payload.get("html_url")
            data["prerelease"] = bool(payload.get("prerelease"))
            data["update"] = bool(latest) and _version_tuple(latest) > _version_tuple(APP_VERSION)
        else:
            data["error"] = f"GitHub returned {r.status_code}"
    except Exception as e:
        data["error"] = f"{type(e).__name__}: {e}"
    slot.update(t=now, data=data)
    return jsonify(dict(data, enabled=enabled))


_MCP_SECRET_FLAG_RE = re.compile(
    r"^(?:--?(?:api[-_]?key|token|secret|password|passwd|auth|bearer|access[-_]?token|private[-_]?key)|-k)$",
    re.IGNORECASE,
)


def _strip_mcp_args_secrets(args: list) -> list:
    out = []
    redact_next = False
    for raw in args:
        s = str(raw)
        if redact_next:
            out.append("")
            redact_next = False
            continue
        if "=" in s:
            flag, _val = s.split("=", 1)
            if _MCP_SECRET_FLAG_RE.match(flag):
                out.append(f"{flag}=")
                continue
        if _MCP_SECRET_FLAG_RE.match(s):
            out.append(s)
            redact_next = True
            continue
        out.append(raw)
    return out


def _strip_mcp_secrets(raw_mcp):
    """Strip secret env/header values and CLI secret flags from MCP config before export."""
    if not isinstance(raw_mcp, dict):
        return raw_mcp
    cleaned = copy.deepcopy(raw_mcp)
    for root_key in ("mcpServers", "servers"):
        servers = cleaned.get(root_key)
        if not isinstance(servers, dict):
            continue
        for _name, entry in servers.items():
            if not isinstance(entry, dict):
                continue
            if isinstance(entry.get("env"), dict):
                entry["env"] = {str(k): "" for k in entry["env"].keys()}
            if isinstance(entry.get("headers"), dict):
                entry["headers"] = {str(k): "" for k in entry["headers"].keys()}
            if isinstance(entry.get("args"), list):
                entry["args"] = _strip_mcp_args_secrets(entry["args"])
    return cleaned


def _settings_bundle(*, include_secrets: bool = False) -> dict:
    """Everything Settings export carries: config, memory files, MCP config.
    Account cookies and MCP secrets are never part of user exports."""
    cfg = load_config()
    google_mem = GLOBAL_MEMORY_FILE.with_name("memory-google.md")
    bundle = {"app": "Arena Desktop", "version": 1,
              "config": {key: value for key, value in cfg.items() if key in _SETTINGS_ALLOWLIST},
              "memory_global": _read_memory_file(GLOBAL_MEMORY_FILE, 100_000),
              "memory_global_google": _read_memory_file(google_mem, 100_000)}
    folder = _chosen_ws()
    bundle["memory_workspace"] = (
        _read_memory_file(Path(folder) / MEMORY_FILE_NAME, 100_000) if folder else None)
    try:
        mcp_file = connectors._config_path()
        raw_mcp = json.loads(mcp_file.read_text(encoding="utf-8")) if mcp_file.exists() else None
        bundle["mcp"] = raw_mcp if include_secrets else _strip_mcp_secrets(raw_mcp)
    except Exception:
        bundle["mcp"] = None
    return bundle


@app.route("/api/settings/export")
def api_settings_export():
    return jsonify(_settings_bundle(include_secrets=False))


@app.route("/api/settings/import", methods=["POST"])
def api_settings_import():
    data = request.get_json(silent=True) or {}
    if data.get("app") != "Arena Desktop" or not isinstance(data.get("config"), dict):
        return jsonify({"error": "That file is not an Arena Desktop settings export.",
                        "code": "bad_file"}), 400
    backup_dir = COOKIE_FILE.parent / "backups"
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    try:
        backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        atomic_write_text(
            backup_dir / f"settings-{stamp}.json",
            json.dumps(_settings_bundle(include_secrets=False), ensure_ascii=False, indent=1),
            mode=0o600,
        )
    except OSError as e:
        return jsonify({"error": f"Could not back up the current settings first: {e}",
                        "code": "backup_failed"}), 500
    imported_cfg = {key: value for key, value in data["config"].items() if key in _SETTINGS_ALLOWLIST}
    from arena import themes as _themes
    imported_cfg = _themes.normalize_appearance_patch(imported_cfg)
    if "workspace_dir" in imported_cfg:
        clean_ws, ws_err = _validate_workspace_dir(imported_cfg["workspace_dir"])
        if ws_err:
            return jsonify({"error": ws_err, "code": "bad_workspace"}), 400
        imported_cfg["workspace_dir"] = clean_ws
    # Never let an imported settings file silently turn on bypassPermissions.
    if imported_cfg.get("permission_mode") == "bypassPermissions" and not data.get("allow_unsafe_permissions"):
        imported_cfg["permission_mode"] = "default"
    # Validate MCP payload upfront before mutating config if import_mcp was explicitly requested.
    sanitized_mcp = None
    if data.get("import_mcp", False) and data.get("mcp") is not None:
        raw_mcp = data.get("mcp")
        if not isinstance(raw_mcp, dict):
            return jsonify({"error": "Imported MCP configuration must be a JSON object.",
                            "code": "bad_mcp"}), 400
        raw_servers = raw_mcp.get("mcpServers")
        if raw_servers is None and isinstance(raw_mcp.get("servers"), dict):
            raw_servers = raw_mcp.get("servers")
        if raw_servers is None:
            raw_servers = {}
        if not isinstance(raw_servers, dict):
            return jsonify({"error": "Imported mcpServers must be a JSON object.",
                            "code": "bad_mcp"}), 400
        safe_servers: dict = {}
        for sname, sentry in raw_servers.items():
            try:
                clean_name = connectors.validate_server_name(str(sname))
                if not isinstance(sentry, dict):
                    raise ValueError("Server entry must be an object")
                connectors.normalize_server_entry(clean_name, sentry)
            except ValueError as exc:
                return jsonify({"error": f"Invalid MCP server '{sname}': {exc}",
                                "code": "bad_mcp"}), 400
            safe_entry = dict(sentry)
            # Never auto-execute imported commands: require explicit user enablement.
            safe_entry["disabled"] = True
            safe_entry.pop("enabled", None)
            safe_servers[clean_name] = safe_entry
        sanitized_mcp = {"mcpServers": safe_servers}
    _update_config(lambda cfg: cfg.update(imported_cfg))
    try:
        if isinstance(data.get("memory_global"), str):
            safe_gm = _safe_folder_file(GLOBAL_MEMORY_FILE.parent, GLOBAL_MEMORY_FILE.name)
            if safe_gm is None:
                return jsonify({"error": "Refusing to overwrite symlinked global memory file.", "code": "unsafe_memory"}), 400
            safe_gm.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(safe_gm, data["memory_global"], mode=0o600)
        if isinstance(data.get("memory_global_google"), str):
            safe_ggm = _safe_folder_file(GLOBAL_MEMORY_FILE.parent, "memory-google.md")
            if safe_ggm is None:
                return jsonify({"error": "Refusing to overwrite symlinked Google memory file.", "code": "unsafe_memory"}), 400
            safe_ggm.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(safe_ggm, data["memory_global_google"], mode=0o600)
        folder = _chosen_ws()
        if folder and isinstance(data.get("memory_workspace"), str):
            safe_wm = _safe_folder_file(folder, MEMORY_FILE_NAME)
            if safe_wm is None:
                return jsonify({"error": "Refusing to overwrite symlinked workspace MEMORY.md.", "code": "unsafe_memory"}), 400
            atomic_write_text(safe_wm, data["memory_workspace"], mode=0o644)
        if sanitized_mcp is not None:
            connectors.save_config(sanitized_mcp)
    except OSError as e:
        return jsonify({"error": f"Import partially failed: {e}", "code": "save_failed"}), 500
    return jsonify({"ok": True, "backup": stamp})


_URL_RE = re.compile(r"(https?://)(?:[^/\s'\"@]+@)?([A-Za-z0-9.\-]+(?::\d+)?)(/[^\s'\"]*)?")


def _redact_urls(line: str) -> str:
    """Reduce URLs in a log line to scheme+host[:port]+path (never credentials or query)."""
    return _URL_RE.sub(lambda m: m.group(1) + m.group(2) + (m.group(3) or "").split("?", 1)[0].split("#", 1)[0], line)


_UPLOAD_DIAGNOSTICS_LOCK = threading.Lock()
_UPLOAD_DIAGNOSTICS: list = []
_UPLOAD_DIAGNOSTICS_MAX = 20
_UPLOAD_SOURCE_VALUES = {"picker", "paste", "drop", "workspace", "retry", "unknown"}
_UPLOAD_STAGE_VALUES = {
    "auth", "received", "sniff", "prepare", "validate", "mint_upload",
    "storage_put", "signed_url", "complete",
}
_UPLOAD_KIND_VALUES = {"evaluation", "agent"}


def _safe_upload_token(value, fallback="unknown", limit=64) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"[^a-z0-9._/+:-]+", "-", text).strip("-")
    return text[:limit] or fallback


def _safe_upload_image_meta(meta) -> dict | None:
    if not isinstance(meta, dict):
        return None
    safe = {}
    for key in ("format", "mode", "output_mode", "inspection"):
        if meta.get(key) is not None:
            safe[key] = _safe_upload_token(meta.get(key), "unknown", 32).upper()
    for key in ("width", "height", "output_width", "output_height"):
        try:
            number = int(meta.get(key) or 0)
        except (TypeError, ValueError):
            number = 0
        if number > 0:
            safe[key] = number
    for key in ("animated", "normalized", "filename_corrected"):
        if isinstance(meta.get(key), bool):
            safe[key] = meta[key]
    reasons = meta.get("reasons")
    if isinstance(reasons, list):
        safe["reasons"] = [_safe_upload_token(reason, "other", 32) for reason in reasons[:6]]
    return safe


def _record_upload_diagnostic(context: dict, *, stage: str, outcome: str,
                              http_status: int, code: str = "ok",
                              arena_status=None, storage_status=None) -> dict:
    """Remember one upload attempt as metadata only.

    Deliberately excluded: filename, file bytes/content hash, Arena storage
    key, presigned/signed URL, cookies and free-form Arena error text.
    """
    source = _safe_upload_token(context.get("source"), "unknown", 24)
    if source not in _UPLOAD_SOURCE_VALUES:
        source = "unknown"
    kind = _safe_upload_token(context.get("kind"), "evaluation", 24)
    if kind not in _UPLOAD_KIND_VALUES:
        kind = "evaluation"
    stage = _safe_upload_token(stage, "received", 24)
    if stage not in _UPLOAD_STAGE_VALUES:
        stage = "received"

    def safe_int(value):
        try:
            return max(0, int(value or 0))
        except (TypeError, ValueError):
            return 0

    def safe_status(value):
        try:
            number = int(value)
        except (TypeError, ValueError):
            return None
        return number if 0 <= number <= 999 else None

    extension = Path(str(context.get("extension") or "")).suffix.lower()
    extension = re.sub(r"[^a-z0-9.]+", "", extension)[:12]
    entry = {
        "id": _safe_upload_token(context.get("id"), uuid.uuid4().hex[:10], 16),
        "time": datetime.now(timezone.utc).replace(microsecond=0).isoformat(),
        "stage": stage,
        "outcome": "ok" if outcome == "ok" else "error",
        "http_status": safe_status(http_status) or 0,
        "arena_status": safe_status(arena_status),
        "storage_status": safe_status(storage_status),
        "code": _safe_upload_token(code, "ok" if outcome == "ok" else "error", 48),
        "kind": kind,
        "app_mode": _safe_upload_token(context.get("app_mode"), "unknown", 32),
        "modality": _safe_upload_token(context.get("modality"), "unknown", 32),
        "source": source,
        "attempt": min(99, max(1, safe_int(context.get("attempt") or 1))),
        "declared_type": _safe_upload_token(context.get("declared_type"), "unknown", 64),
        "detected_type": _safe_upload_token(context.get("detected_type"), "unknown", 64),
        "resolved_type": _safe_upload_token(context.get("resolved_type"), "unknown", 64),
        "extension": extension or "-",
        "bytes_in": safe_int(context.get("bytes_in")),
        "bytes_out": safe_int(context.get("bytes_out")),
        "image": _safe_upload_image_meta(context.get("image")),
    }
    with _UPLOAD_DIAGNOSTICS_LOCK:
        _UPLOAD_DIAGNOSTICS.append(entry)
        del _UPLOAD_DIAGNOSTICS[:-_UPLOAD_DIAGNOSTICS_MAX]
    return entry


def _upload_diagnostics_snapshot() -> list:
    with _UPLOAD_DIAGNOSTICS_LOCK:
        return [dict(entry) for entry in _UPLOAD_DIAGNOSTICS]


def _upload_diagnostic_lines() -> list:
    lines = []
    for entry in _upload_diagnostics_snapshot():
        parts = [
            entry["time"],
            f"id={entry['id']}",
            f"outcome={entry['outcome']}",
            f"stage={entry['stage']}",
            f"http={entry['http_status']}",
            f"code={entry['code']}",
            f"kind={entry['kind']}",
            f"mode={entry['app_mode']}",
            f"modality={entry['modality']}",
            f"source={entry['source']}",
            f"attempt={entry['attempt']}",
            f"declared={entry['declared_type']}",
            f"detected={entry['detected_type']}",
            f"resolved={entry['resolved_type']}",
            f"ext={entry['extension']}",
            f"bytes={entry['bytes_in']}->{entry['bytes_out']}",
        ]
        if entry.get("arena_status") is not None:
            parts.append(f"arena_http={entry['arena_status']}")
        if entry.get("storage_status") is not None:
            parts.append(f"storage_http={entry['storage_status']}")
        image = entry.get("image") or {}
        if image:
            descriptor = image.get("format") or "image"
            if image.get("width") and image.get("height"):
                descriptor += f":{image['width']}x{image['height']}"
            if image.get("output_width") and image.get("output_height"):
                descriptor += f"->{image['output_width']}x{image['output_height']}"
            if image.get("mode"):
                descriptor += f":{image['mode']}"
            parts.append(f"image={descriptor}")
            parts.append(f"normalized={str(bool(image.get('normalized'))).lower()}")
            if image.get("reasons"):
                parts.append("reasons=" + ",".join(image["reasons"]))
        lines.append(" ".join(parts))
    return lines


@app.route("/api/diagnostics")
def api_diagnostics():
    """A copyable support report: versions and state, no prompts or cookies."""
    import platform as _platform
    try:
        signed_in = COOKIE_FILE.exists() and COOKIE_FILE.stat().st_size > 0
    except OSError:
        signed_in = False
    lines = [
        f"Arena Desktop {APP_VERSION}",
        f"Platform: {_platform.platform()}",
        f"Python: {_platform.python_version()}",
        f"Packaged EXE: {bool(getattr(sys, 'frozen', False))}",
        f"Engine window: {_engine_on()}",
        f"Signed in (cookie present): {bool(signed_in)}",
        f"Permission mode: {_perm_mode()}",
        f"Workspace folder chosen: {_chosen_ws() is not None}",
        f"Memory enabled: {_memory_enabled()}",
        f"Local chats: {len(_list_chats())}",
    ]
    upload_lines = _upload_diagnostic_lines()
    lines += ["", "--- Upload attempts, last 20 (metadata only; no names, content, hashes or URLs) ---"]
    lines += upload_lines or ["none recorded in this app session"]
    # Gateway/cloudflared: when a tunnel will not stay up, cloudflared's own
    # last lines are the diagnosis — include them (never the pairing code).
    try:
        cf_path = components.cloudflared_path()
        gw = _gateway().status() if _GATEWAY is not None else {}
        lines += ["", "--- Agent Gateway ---",
                  f"cloudflared: {cf_path or 'not found'}",
                  f"Gateway state: {gw.get('state') or 'never started'}",
                  f"Gateway error: {gw.get('error') or 'none'}",
                  f"Tunnel protocol: {gw.get('tunnel_protocol') or 'default (quic)'}",
                  f"Tunnel registered: {gw.get('tunnel_registered')}",
                  f"Public reachability check (informational): {gw.get('public_check') or 'not run'}"]
        tunnel_tail = [str(x) for x in (gw.get("tunnel_log") or [])][-25:]
        lines += ["cloudflared output, last lines:"]
        lines += [_redact_urls(x) for x in tunnel_tail] or ["(no output captured)"]
        recent_calls = gw.get("calls") or []
        if recent_calls:
            lines += ["", "Recent gateway tool calls (server:tool, result, ms):"]
            lines += [f"{c.get('server')}:{c.get('tool')} · {'ok' if c.get('ok') else 'failed'} · {c.get('ms')} ms"
                      for c in recent_calls[:20]]
    except Exception as e:  # diagnostics must never fail because of this
        lines += ["", f"--- Agent Gateway ---\n(unavailable: {type(e).__name__})"]
    try:
        tail = (COOKIE_FILE.parent / "desktop.log").read_text(
            encoding="utf-8", errors="replace").splitlines()[-60:]
    except OSError:
        tail = []
    if tail:
        lines += ["", "--- desktop.log, last lines (URLs reduced to host+path) ---"]
        lines += [_redact_urls(line) for line in tail]
    try:
        from arena import diag
        trace_tail = diag.trace_path().read_text(
            encoding="utf-8", errors="replace").splitlines()[-80:]
    except Exception:
        trace_tail = []
    if trace_tail:
        lines += ["", "--- desktop-trace.log, last lines (thread dumps; URLs reduced) ---"]
        lines += [_redact_urls(line) for line in trace_tail]
    return jsonify({"text": "\n".join(lines)})


_QUESTIONS: dict = {}
_questions_lock = threading.Lock()
_MEDIA_CHOICES: dict = {}
_media_choices_lock = threading.Lock()
QUESTION_TIMEOUT = 600
_NATIVE_CAS_HASH_RE = re.compile(r"^[A-Za-z0-9_-]{43}$")
STREAM_IDLE_TIMEOUT = 90   # seconds of silence before a stalled model stream is closed
CHILD_TIME_BUDGET = 360    # max seconds one sub-agent (or fan-out child) may run


def _question_answer(qid):
    with _questions_lock:
        q = _QUESTIONS.get(qid)
        return (q or {}).get("answer")


def _media_choice_answer(choice_id):
    with _media_choices_lock:
        item = _MEDIA_CHOICES.get(choice_id)
        return copy.deepcopy((item or {}).get("answer"))


def _native_cas_url(media_hash) -> str | None:
    value = str(media_hash or "")
    return f"/api/native-cas/{value}" if _NATIVE_CAS_HASH_RE.match(value) else None


def _apply_media_attribution(choice: dict, attribution) -> dict:
    """Attach model reveal data to a media choice and each candidate."""
    if not isinstance(choice, dict):
        return choice
    if not isinstance(attribution, list):
        attribution = []
    by_index = {}
    current = choice.get("attribution") if isinstance(choice.get("attribution"), list) else []
    for item in [*current, *attribution]:
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index"))
        except (TypeError, ValueError):
            continue
        merged = dict(by_index.get(index) or {"index": index})
        for key in ("model_name", "organization", "is_private"):
            if item.get(key) not in (None, ""):
                merged[key] = item[key]
        by_index[index] = merged
    choice["attribution"] = [by_index[key] for key in sorted(by_index)]
    for candidate in choice.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        reveal = by_index.get(candidate.get("index")) or {}
        for key in ("model_name", "organization", "is_private"):
            if reveal.get(key) not in (None, ""):
                candidate[key] = reveal[key]
    return choice


def _public_media_choice(choice: dict, choice_id=None, tool_call_id=None, chat_id=None) -> dict:
    """Desktop-safe form of one native image choice.

    Arena identifies generated candidates by content hash, not a public URL.
    The UI therefore receives this app's authenticated same-origin CAS proxy
    URL.  The hash remains in the saved choice so a later reopen can fetch the
    same candidate again and so the exact server output can be rebuilt.
    """
    public = copy.deepcopy(choice or {})
    public.setdefault("kind", "image")
    public.setdefault("status", "awaiting_user_response")
    if choice_id:
        public["id"] = str(choice_id)
    if tool_call_id:
        public["tool_call_id"] = str(tool_call_id)
    if chat_id:
        public["chat_id"] = str(chat_id)
    candidates = []
    for candidate in public.get("candidates") or []:
        if not isinstance(candidate, dict):
            continue
        item = dict(candidate)
        url = item.get("url")
        if not (isinstance(url, str) and url.startswith(("http://", "https://", "/api/native-cas/"))):
            item["url"] = _native_cas_url(item.get("hash"))
        candidates.append(item)
    public["candidates"] = candidates
    return _apply_media_attribution(public, public.get("attribution") or [])


def _parse_todos(raw: str) -> list:
    """Parse a model checklist: one step per line, [x]/[~]/[ ] markers."""
    items = []
    for line in str(raw or "").splitlines():
        line = line.strip().lstrip("-*").strip()
        if not line:
            continue
        status = "pending"
        marker = line[:3].lower()
        if marker in ("[x]", "[\u2713]"):
            status, line = "done", line[3:].strip()
        elif marker in ("[~]", "[>]", "[*]", "[-]"):
            status, line = "doing", line[3:].strip()
        elif marker == "[ ]":
            line = line[3:].strip()
        if line:
            items.append({"text": line[:200], "status": status})
        if len(items) >= 30:
            break
    return items


@app.route("/api/questions")
def api_questions():
    """Questions from models that are still waiting for the user."""
    with _questions_lock:
        items = [{k: q.get(k) for k in ("id", "chat_id", "kind", "question", "plan", "options", "custom", "lane", "subagent")}
                 for q in _QUESTIONS.values() if q.get("answer") is None]
    return jsonify(items)


@app.route("/api/questions/<qid>", methods=["POST"])
def api_question_answer(qid):
    data = request.get_json(silent=True) or {}
    answer = str(data.get("answer") or "").strip()
    if not answer:
        return jsonify({"error": "Write or pick an answer first.", "code": "empty"}), 400
    with _questions_lock:
        q = _QUESTIONS.get(qid)
        if not q or q.get("answer") is not None:
            return jsonify({"error": "That question is no longer waiting.", "code": "gone"}), 404
        q["answer"] = answer[:2000]
    return jsonify({"ok": True})


def _aligned_voice_stats(value, count, integer=False):
    if not isinstance(value, list):
        return None
    result = []
    for position in range(max(0, count)):
        raw = value[position] if position < len(value) else 0
        try:
            number = int(raw) if integer else float(raw)
        except (TypeError, ValueError, OverflowError):
            number = 0
        limit = 1000 if integer else 86400.0
        number = min(limit, max(0, number))
        result.append(number if integer else round(number, 3))
    return result


@app.route("/api/media-choices")
def api_media_choices():
    """Native Agent image/voice choices still waiting for the user."""
    with _media_choices_lock:
        items = []
        for item in _MEDIA_CHOICES.values():
            if item.get("answer") is not None:
                continue
            public = copy.deepcopy(item.get("media_choice") or {})
            public.update({
                "id": item.get("id"),
                "chat_id": item.get("chat_id"),
                "tool_call_id": item.get("tool_call_id"),
            })
            items.append(public)
    return jsonify(items)


@app.route("/api/media-choices/<choice_id>", methods=["POST"])
def api_media_choice_answer(choice_id):
    data = request.get_json(silent=True) or {}
    skip = data.get("skip") is True or data.get("selection_method") == "skip"
    with _media_choices_lock:
        item = _MEDIA_CHOICES.get(choice_id)
        if not item or item.get("answer") is not None:
            return jsonify({"error": "That media choice is no longer waiting.", "code": "gone"}), 404
        choice = item.get("media_choice") or {}
        kind = "voice" if choice.get("kind") == "voice" or item.get("tool") == "add_voice" else "image"
        noun = "voice" if kind == "voice" else "image"
        candidates = (choice.get("candidates") or [])
        indexes = []
        for candidate in candidates:
            try:
                indexes.append(int(candidate.get("index")))
            except (AttributeError, TypeError, ValueError):
                pass
        if not indexes:
            return jsonify({"error": f"This {noun} choice has no candidates.", "code": "empty"}), 422
        if skip:
            selected = indexes[0]
        else:
            try:
                selected = int(data.get("selected_index"))
            except (TypeError, ValueError):
                return jsonify({"error": f"Pick one of the {noun}s first.", "code": "empty"}), 400
            if selected not in indexes:
                return jsonify({"error": f"That {noun} is not one of the choices.", "code": "bad_index"}), 400
        answer = {
            "selected_index": selected,
            "selection_method": "skip" if skip else "user",
        }
        if kind == "voice":
            play_counts = _aligned_voice_stats(data.get("play_counts"), len(indexes), integer=True)
            listen_seconds = _aligned_voice_stats(data.get("listen_seconds"), len(indexes))
            if play_counts is not None:
                answer["play_counts"] = play_counts
            if listen_seconds is not None:
                answer["listen_seconds"] = listen_seconds
            voice_id = choice.get("voice_id")
            if isinstance(voice_id, str) and voice_id:
                answer["voice_id"] = voice_id
        item["answer"] = answer
    return jsonify({"ok": True, "selected_index": selected,
                    "selection_method": "skip" if skip else "user",
                    **({key: answer[key] for key in ("play_counts", "listen_seconds", "voice_id") if key in answer})})


@app.route("/api/native-cas/<media_hash>")
def api_native_cas(media_hash):
    """Authenticated same-origin proxy for Arena Agent CAS candidates.

    The candidate identifiers in the native stream are content hashes.  The
    website serves them from /api/chat/workspace/cas/user/<hash> with the
    signed-in session; proxying keeps the image same-origin for the desktop
    UI and means no cookie or signed URL is ever persisted in chat.json.
    """
    if not _NATIVE_CAS_HASH_RE.match(str(media_hash or "")):
        return jsonify({"error": "Invalid media identifier"}), 400
    client = get_client()
    if _engine_on():
        if ENGINE.ready():
            try:
                ENGINE.sync_to(client)
            except Exception:
                LOG.exception("native CAS: engine cookie sync failed")
        elif not client.cookie_str:
            return jsonify({"error": "arena.ai session is still loading"}), 503
    if not _signed_in_somewhere(client):
        return jsonify({"error": "Not signed in"}), 401
    try:
        upstream = client.session.get(
            f"{contracts.ORIGIN}/api/chat/workspace/cas/user/{media_hash}",
            timeout=60)
    except requests.RequestException as exc:
        return jsonify({"error": f"Could not load this image: {exc}"}), 503
    if upstream.status_code != 200:
        return jsonify({"error": f"Arena returned HTTP {upstream.status_code} for this image"}), (
            upstream.status_code if 400 <= upstream.status_code < 600 else 502)
    content = upstream.content or b""
    if len(content) > 35 * 1024 * 1024:
        return jsonify({"error": "This image is too large to preview"}), 413
    content_type = upstream.headers.get("Content-Type") or "application/octet-stream"
    response = Response(content, content_type=content_type)
    response.headers["Cache-Control"] = "private, max-age=3600"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Disposition"] = "inline"
    return response


# ---------- v5: chat search / export / fork, workspace snapshot, Elo, automations ----------

@app.route("/api/search")
def api_search():
    """Full-text search across locally saved chats (title search stays client-side)."""
    q = (request.args.get("q") or "").strip()
    if len(q) < 2:
        return jsonify([])
    ql = q.lower()
    results = []
    all_summaries = []
    for summary in _list_chats():
        if not isinstance(summary, dict):
            continue
        all_summaries.append(summary)
        for child in summary.get("children") or []:
            if isinstance(child, dict):
                all_summaries.append(child)
    for summary in all_summaries:
        cid = summary.get("id") or summary.get("chat_id")
        if not cid:
            continue
        data = _load_chat(str(cid))
        if not data:
            continue
        for idx, m in enumerate(data.get("messages") or []):
            matched = False
            for Field_name in ("text", "text_b"):
                text = str(m.get(Field_name) or "")
                pos = text.lower().find(ql)
                if pos >= 0:
                    start = max(0, pos - 60)
                    results.append({
                        "chat_id": str(cid),
                        "title": data.get("title") or summary.get("title") or "Chat",
                        "msg_index": idx,
                        "role": m.get("role") or "assistant",
                        "snippet": (("..." if start else "")
                                    + text[start:pos + len(q) + 60].replace("\n", " ") + "...")})
                    matched = True
                    break
            if matched and len(results) >= 40:
                break
        if len(results) >= 40:
            break
    return jsonify(results[:40])


def _export_filename(data: dict) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "-", str(data.get("title") or "chat")).strip("-")[:60] or "chat"


def _export_safe_url(raw, image=False):
    value = str(raw or "").strip()
    if image and re.match(r"data:image/(?:png|jpe?g|webp|gif);base64,[A-Za-z0-9+/=\s]+$", value, re.IGNORECASE):
        return value
    parsed = urlparse(value)
    if parsed.scheme.lower() in ("http", "https") and parsed.netloc:
        return value
    if not image and parsed.scheme.lower() == "mailto":
        return value
    return None


_EXPORT_INLINE_RE = re.compile(
    r"(?P<code>`[^`\n]+`)|"
    r"(?P<image>!\[(?P<image_alt>[^\]]*)\]\((?P<image_url>[^\s)]+)(?:\s+\"[^\"]*\")?\))|"
    r"(?P<link>\[(?P<link_text>[^\]]+)\]\((?P<link_url>[^\s)]+)(?:\s+\"[^\"]*\")?\))|"
    r"(?P<bold>\*\*(?P<bold_text>.+?)\*\*)|"
    r"(?P<strike>~~(?P<strike_text>.+?)~~)|"
    r"(?P<italic>(?<![\w*])\*(?P<italic_text>[^*\n]+?)\*(?![\w*])|(?<![\w_])_(?P<italic_text2>[^_\n]+?)_(?![\w_]))|"
    r"(?P<autolink>https?://[^\s<>\"]+)",
    re.DOTALL,
)


def _export_inline(text: str) -> str:
    """Render a small, safe Markdown inline subset; every text node is escaped."""
    parts = []
    position = 0
    for match in _EXPORT_INLINE_RE.finditer(str(text or "")):
        parts.append(html.escape(str(text[position:match.start()])))
        if match.group("code"):
            parts.append(f"<code>{html.escape(match.group('code')[1:-1])}</code>")
        elif match.group("image"):
            alt = match.group("image_alt") or "Image"
            safe_data = _export_safe_url(match.group("image_url"), image=True)
            safe_link = _export_safe_url(match.group("image_url"))
            if safe_data and safe_data.startswith("data:image/"):
                parts.append(f'<img alt="{html.escape(alt, quote=True)}" src="{html.escape(safe_data, quote=True)}">')
            elif safe_link:
                parts.append(f'<a href="{html.escape(safe_link, quote=True)}" rel="noopener noreferrer">Image: {html.escape(alt)}</a>')
            else:
                parts.append(html.escape(f"[Image: {alt}]"))
        elif match.group("link"):
            safe = _export_safe_url(match.group("link_url"))
            label = _export_inline(match.group("link_text"))
            if safe:
                parts.append(f'<a href="{html.escape(safe, quote=True)}" rel="noopener noreferrer">{label}</a>')
            else:
                parts.append(label)
        elif match.group("bold"):
            parts.append(f"<strong>{_export_inline(match.group('bold_text'))}</strong>")
        elif match.group("strike"):
            parts.append(f"<del>{_export_inline(match.group('strike_text'))}</del>")
        elif match.group("italic"):
            parts.append(f"<em>{_export_inline(match.group('italic_text') or match.group('italic_text2'))}</em>")
        elif match.group("autolink"):
            url = match.group("autolink").rstrip('.,;:!?)')
            suffix = match.group("autolink")[len(url):]
            safe = _export_safe_url(url)
            if safe:
                parts.append(f'<a href="{html.escape(safe, quote=True)}" rel="noopener noreferrer">{html.escape(url)}</a>{html.escape(suffix)}')
            else:
                parts.append(html.escape(match.group("autolink")))
        position = match.end()
    parts.append(html.escape(str(text[position:])))
    return "".join(parts)


def _export_table_cells(line: str):
    value = line.strip()
    value = value.removeprefix("|")
    value = value.removesuffix("|")
    return [cell.strip() for cell in value.split("|")]


def _export_is_block_start(lines, index):
    line = lines[index]
    stripped = line.strip()
    if not stripped:
        return True
    if stripped.startswith("```") or re.match(r"#{1,6}\s+", stripped):
        return True
    if re.match(r"([-*_])\1{2,}\s*$", stripped):
        return True
    if stripped.startswith(">") or re.match(r"\s*(?:[-*+]|\d+[.)])\s+", line):
        return True
    return bool("|" in line and index + 1 < len(lines)
                and re.match(r"\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", lines[index + 1]))


def _markdown_export_html(text: str) -> str:
    """Small block-level Markdown renderer for a standalone exported chat."""
    lines = str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks = []
    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            language = re.sub(r"[^A-Za-z0-9_-]", "", stripped[3:].strip())[:40]
            i += 1
            code = []
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            if i < len(lines):
                i += 1
            class_attr = f' class="language-{html.escape(language, quote=True)}"' if language else ""
            blocks.append(f"<pre><code{class_attr}>{html.escape(chr(10).join(code))}</code></pre>")
            continue
        heading = re.match(r"(#{1,6})\s+(.+)", stripped)
        if heading:
            level = min(6, max(2, len(heading.group(1)) + 1))
            blocks.append(f"<h{level}>{_export_inline(heading.group(2).strip())}</h{level}>")
            i += 1
            continue
        if re.match(r"([-*_])\1{2,}\s*$", stripped):
            blocks.append("<hr>")
            i += 1
            continue
        if stripped.startswith(">"):
            quote = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            blocks.append(f"<blockquote>{_markdown_export_html(chr(10).join(quote))}</blockquote>")
            continue
        if "|" in line and i + 1 < len(lines) and re.match(
                r"\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)+\|?\s*$", lines[i + 1]):
            headers = _export_table_cells(line)
            i += 2
            rows = []
            while i < len(lines) and lines[i].strip() and "|" in lines[i]:
                rows.append(_export_table_cells(lines[i]))
                i += 1
            head_html = "".join(f"<th>{_export_inline(cell)}</th>" for cell in headers)
            body_html = "".join(
                "<tr>" + "".join(f"<td>{_export_inline(cell)}</td>" for cell in row) + "</tr>"
                for row in rows)
            blocks.append(f"<table><thead><tr>{head_html}</tr></thead><tbody>{body_html}</tbody></table>")
            continue
        unordered = re.match(r"\s*[-*+]\s+(.+)", line)
        ordered = re.match(r"\s*\d+[.)]\s+(.+)", line)
        if unordered or ordered:
            ordered_list = bool(ordered)
            items = []
            while i < len(lines):
                item_unordered = re.match(r"\s*[-*+]\s+(.+)", lines[i])
                item_ordered = re.match(r"\s*\d+[.)]\s+(.+)", lines[i])
                item = item_ordered if ordered_list else item_unordered
                if not item:
                    break
                value = item.group(1)
                task = re.match(r"\[([ xX])\]\s+(.+)", value)
                if task:
                    checked = " checked" if task.group(1).lower() == "x" else ""
                    items.append(f'<li class="task"><input type="checkbox" disabled{checked}> {_export_inline(task.group(2))}</li>')
                else:
                    items.append(f"<li>{_export_inline(value)}</li>")
                i += 1
            tag = "ol" if ordered_list else "ul"
            blocks.append(f"<{tag}>{''.join(items)}</{tag}>")
            continue
        paragraph = [line.strip()]
        i += 1
        while i < len(lines) and not _export_is_block_start(lines, i):
            paragraph.append(lines[i].strip())
            i += 1
        blocks.append(f"<p>{_export_inline(' '.join(paragraph))}</p>")
    return "\n".join(blocks)


def _chat_export_html(data: dict) -> str:
    title = str(data.get("title") or "Chat")
    exported = datetime.now().strftime("%Y-%m-%d %H:%M")
    mode = html.escape(str(data.get("mode") or ""))
    modality = html.escape(str(data.get("modality") or ""))
    selection = " · ".join(value for value in (mode, modality) if value)
    sections = []
    for message in data.get("messages") or []:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role == "notice":
            sections.append('<div class="divider">Context compacted here</div>')
            continue
        if role == "user":
            body = [_markdown_export_html(str(message.get("text") or ""))]
            attachments = message.get("attachments") or message.get("experimental_attachments") or []
            names = []
            for item in attachments if isinstance(attachments, list) else []:
                if isinstance(item, dict) and (item.get("name") or item.get("filename")):
                    kind = item.get("contentType") or item.get("mediaType") or item.get("media_type") or ""
                    label = str(item.get("name") or item.get("filename"))
                    names.append(f"<li>{html.escape(label)}{f' <span>({html.escape(str(kind))})</span>' if kind else ''}</li>")
            if names:
                body.append(f'<div class="attachments"><strong>Attachments</strong><ul>{"".join(names)}</ul></div>')
            sections.append(f'<section class="message user"><h2>User</h2>{"".join(body)}</section>')
            continue
        if role != "assistant":
            continue
        names = message.get("names") or {}
        lane_sections = []
        for key, text_field, reasoning_field in (("a", "text", "reasoning"), ("b", "text_b", "reasoning_b")):
            text = str(message.get(text_field) or "")
            reasoning = str(message.get(reasoning_field) or "")
            lane_tools = [tool for tool in (message.get("tools") or [])
                          if isinstance(tool, dict) and str(tool.get("lane") or "a") == key]
            if not text and not reasoning and not lane_tools:
                continue
            who = str(names.get(key) or ("Assistant" if key == "a" else "Model B"))
            pieces = [f"<h2>{html.escape(who)}</h2>"]
            if reasoning:
                pieces.append(
                    '<details class="reasoning"><summary>Reflections</summary>'
                    f'<div>{_markdown_export_html(reasoning)}</div></details>')
            if text:
                pieces.append(_markdown_export_html(text))
            if lane_tools:
                items = []
                for tool in lane_tools:
                    label = html.escape(str(tool.get("tool") or "tool"))
                    summary = html.escape(str(tool.get("summary") or ""))
                    status = html.escape(str(tool.get("status") or ""))
                    items.append(f'<li><code>{label}</code> {summary} <span>({status})</span></li>')
                pieces.append(
                    f'<details class="tools"><summary>Tool steps ({len(lane_tools)})</summary>'
                    f'<ul>{"".join(items)}</ul></details>')
            lane_sections.append(f'<section class="message assistant">{"".join(pieces)}</section>')
        sections.extend(lane_sections)
        error = str(message.get("error") or "")
        if error:
            sections.append(f'<div class="error">{html.escape(error)}</div>')
    from arena import themes as _themes
    _exp_accent_light, _exp_accent_dark = _themes.export_accent_pair(load_config())
    css = (
        f":root{{color-scheme:light dark;--bg:#f4f4f1;--paper:#fff;--text:#242522;--muted:#6f716a;--line:#deded8;--soft:#f0f0eb;--code:#f4f4f0;--accent:{_exp_accent_light}}}\n"
        f"@media(prefers-color-scheme:dark){{:root{{--bg:#201f1e;--paper:#292827;--text:#f2f1ec;--muted:#aaa79f;--line:#41413d;--soft:#30302e;--code:#211f1e;--accent:{_exp_accent_dark}}}}}\n"
        + """
*{box-sizing:border-box}body{margin:0;padding:40px 20px;background:var(--bg);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Arial,sans-serif;line-height:1.65}
main{max-width:860px;margin:auto;padding:42px;background:var(--paper);border:1px solid var(--line);border-radius:16px;box-shadow:0 12px 36px rgba(0,0,0,.09)}
header{padding-bottom:22px;margin-bottom:10px;border-bottom:1px solid var(--line)}.eyebrow{margin:0 0 6px;color:var(--accent);font-size:12px;font-weight:700;letter-spacing:.08em;text-transform:uppercase}
h1{margin:0;font-size:32px;line-height:1.2}h2{font-size:19px;margin:0 0 10px}h3{font-size:17px}h4,h5,h6{font-size:15px}.meta{color:var(--muted);font-size:13px}
.message{padding:24px 0;border-bottom:1px solid var(--line)}.message.user{padding:18px 20px;margin:22px 0 8px;background:var(--soft);border:1px solid var(--line);border-radius:12px}
.message p{margin:.65em 0}.message img{max-width:100%;height:auto;border-radius:10px}a{color:var(--accent)}
pre{overflow:auto;padding:16px;background:var(--code);border:1px solid var(--line);border-radius:10px}code{font-family:ui-monospace,SFMono-Regular,Consolas,monospace;font-size:.9em}pre code{font-size:13px}
table{width:100%;border-collapse:collapse;margin:16px 0}th,td{padding:8px 10px;border:1px solid var(--line);text-align:left}th{background:var(--soft)}
blockquote{margin:16px 0;padding:4px 16px;color:var(--muted);border-left:4px solid var(--line)}details{margin:14px 0;padding:10px 14px;background:var(--soft);border:1px solid var(--line);border-radius:10px}
summary{cursor:pointer;font-weight:650}.attachments{color:var(--muted);font-size:13px}.divider{margin:24px 0;padding:8px;text-align:center;color:var(--muted);border-top:1px dashed var(--line);border-bottom:1px dashed var(--line)}
.error{margin:14px 0;padding:12px 14px;color:#8d2118;background:#fff0ed;border:1px solid #e0aaa3;border-radius:10px}footer{padding-top:22px;color:var(--muted);font-size:12px;text-align:center}
@media(max-width:640px){body{padding:0}main{padding:24px 18px;border:0;border-radius:0}h1{font-size:26px}}@media print{body{padding:0;background:#fff}main{max-width:none;border:0;box-shadow:none}.message{break-inside:avoid}}
""".strip()
    )
    selection_html = f' · {selection}' if selection else ''
    return (
        '<!doctype html>\n<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
        'style-src \'unsafe-inline\'; img-src data:; font-src data:">\n'
        f'<title>{html.escape(title)} · Arena Desktop export</title>\n<style>{css}</style>\n</head>\n<body>\n<main>\n'
        '<header><p class="eyebrow">Arena Desktop export</p>'
        f'<h1>{html.escape(title)}</h1><p class="meta">Exported on {html.escape(exported)}{selection_html}</p></header>\n'
        + "\n".join(sections)
        + '\n<footer>Generated locally by Arena Desktop. External links are not loaded automatically.</footer>\n</main>\n</body>\n</html>\n'
    )


@app.route("/api/chats/<chat_id>/export.html")
def api_chat_export_html(chat_id):
    """The whole chat as one standalone, styled HTML file."""
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    return Response(_chat_export_html(data), mimetype="text/html; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{_export_filename(data)}.html"',
        "X-Content-Type-Options": "nosniff",
    })


@app.route("/api/chats/<chat_id>/export.md")
def api_chat_export(chat_id):
    """The whole chat as one Markdown file (tool steps as a compact list)."""
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    lines = [f"# {data.get('title') or 'Chat'}", "",
             f"_Exported from Arena Desktop on {datetime.now().strftime('%Y-%m-%d %H:%M')}_", ""]
    for m in data.get("messages") or []:
        role = m.get("role")
        if role == "notice":
            lines += ["", "---", "_Context compacted here_", ""]
            continue
        if role == "user":
            lines += ["## User", "", str(m.get("text") or ""), ""]
        elif role == "assistant":
            names = m.get("names") or {}
            for key, Field_name in (("a", "text"), ("b", "text_b")):
                text = str(m.get(Field_name) or "")
                if not text:
                    continue
                who = names.get(key) or ("Assistant" if key == "a" else "Model B")
                lines += [f"## {who}", "", text, ""]
            for t in m.get("tools") or []:
                lines.append(f"- `{t.get('tool')}` - {t.get('summary') or ''} ({t.get('status') or ''})")
            if m.get("tools"):
                lines.append("")
    fname = re.sub(r"[^A-Za-z0-9._-]+", "-", str(data.get("title") or "chat")).strip("-")[:60] or "chat"
    return Response("\n".join(lines), mimetype="text/markdown; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{fname}.md"'})


@app.route("/api/chats/<chat_id>/fork", methods=["POST"])
def api_chat_fork(chat_id):
    """Copy the chat up to a message into a new chat with a fresh Arena session.

    The copied conversation rides into the new session as a pending digest
    (the Compact mechanism), so the model keeps the context that matters."""
    data = _load_chat(chat_id)
    if not data:
        return jsonify({"error": "Chat not found"}), 404
    body = request.get_json(silent=True) or {}
    msgs = list(data.get("messages") or [])
    try:
        idx = int(body.get("message_index"))
    except (TypeError, ValueError):
        idx = len(msgs) - 1
    idx = max(0, min(idx, len(msgs) - 1)) if msgs else -1
    copied = copy.deepcopy(msgs[:idx + 1]) if idx >= 0 else []
    new_id = generate_uuidv7()
    try:
        digest = _build_digest(dict(data, messages=copied)) if copied else ""
    except Exception:
        LOG.exception("fork digest failed")
        digest = ""
    _save_chat(new_id, title=(str(data.get("title") or "Chat") + " (fork)")[:80],
               messages=copied, mode=data.get("mode") or "direct",
               modality=data.get("modality") or "text",
               model_a=data.get("model_a"), model_b=data.get("model_b"),
               eval_id=None, source=data.get("source"),
               agent_backend=data.get("agent_backend"),
               workspace_dir=data.get("workspace"),
               native=None, memory_hash="", pending_digest=digest,
               parent_id=data.get("parent_id"))
    return jsonify({"ok": True, "chat_id": new_id})


@app.route("/api/workspace/snapshot", methods=["POST"])
def api_workspace_snapshot():
    """Concatenate workspace text files into one attachable context block."""
    ws = _chosen_ws()
    if not ws:
        return jsonify({"error": "Choose a workspace folder first.", "code": "no_workspace"}), 400
    root = Path(ws).resolve()
    body = request.get_json(silent=True) or {}
    wanted = [str(x) for x in (body.get("paths") or []) if str(x).strip()][:40]
    files: list = []
    for rel in wanted:
        try:
            target = (root / rel).resolve()
        except OSError:
            continue
        if root != target and root not in target.parents:
            continue
        if target.is_file():
            files.append(target)
        elif target.is_dir():
            for fp in sorted(target.rglob("*")):
                if len(files) >= 40:
                    break
                if fp.is_symlink():
                    try:
                        resolved_fp = fp.resolve()
                    except OSError:
                        continue
                    if resolved_fp != root and root not in resolved_fp.parents:
                        continue
                if fp.is_file() and ".git" not in fp.parts and ".arena-artifacts" not in fp.parts:
                    files.append(fp)
    parts = ["[Attached workspace files]"]
    total = included = 0
    for fp in files[:40]:
        try:
            raw = fp.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:2048]:
            continue
        text = raw.decode("utf-8", errors="replace")[:12000]
        parts.append(f"\n--- {fp.relative_to(root).as_posix()} ---\n{text}")
        total += len(text)
        included += 1
        if total >= 40000:
            break
    parts.append("\n[/Attached workspace files]")
    text = "\n".join(parts)
    return jsonify({"ok": True, "text": text[:44000], "chars": len(text), "files": included})


_elo_cache = {"t": 0.0, "models": {}}
ELO_TTL = 24 * 3600


def _elo_fetch():
    base = "https://raw.githubusercontent.com/oolong-tea-2026/arena-ai-leaderboards/main/data"
    headers = {"User-Agent": f"Arena-Desktop/{APP_VERSION}"}
    r = requests.get(f"{base}/latest.json", headers=headers, timeout=8)
    r.raise_for_status()
    day = str((r.json() or {}).get("path") or "")
    models: dict = {}
    for board in ("agent", "text", "code"):
        try:
            rr = requests.get(f"{base}/{day}/{board}.json", headers=headers, timeout=8)
            if rr.status_code != 200:
                continue
            for m in (rr.json() or {}).get("models") or []:
                slug = str(m.get("model") or "").strip().lower()
                if slug and slug not in models:
                    models[slug] = {"rank": m.get("rank"), "score": m.get("score"), "board": board}
        except Exception:
            continue
    return models


@app.route("/api/elo")
def api_elo():
    """Daily Arena leaderboard snapshot (oolong-tea), cached 24h. Optional."""
    if load_config().get("elo_enabled") is False:
        return jsonify({"enabled": False, "models": {}})
    now = time.time()
    cache_file = COOKIE_FILE.parent / "elo_cache.json"
    if not _elo_cache["models"] and cache_file.exists():
        try:
            saved = json.loads(cache_file.read_text(encoding="utf-8"))
            _elo_cache.update(t=float(saved.get("t") or 0), models=saved.get("models") or {})
        except Exception:
            pass
    if _elo_cache["models"] and now - _elo_cache["t"] < ELO_TTL:
        return jsonify({"enabled": True, "models": _elo_cache["models"], "cached": True})
    try:
        models = _elo_fetch()
        if models:
            _elo_cache.update(t=now, models=models)
            try:
                cache_file.parent.mkdir(parents=True, exist_ok=True)
                cache_file.write_text(json.dumps({"t": now, "models": models}), encoding="utf-8")
            except OSError:
                pass
    except Exception as e:
        LOG.info("elo fetch failed: %s", e)
    return jsonify({"enabled": True, "models": _elo_cache["models"]})


# ---------------- automations (scheduled agent runs) ----------------

_automation_running: set = set()
_automation_lock = threading.Lock()
_scheduler_started = False
_SCHEDULE_RE = re.compile(r"^(daily\s+([01]?\d|2[0-3]):[0-5]\d|hourly|every\s+\d{1,5}m)$")


def _automation_due(item, now=None) -> bool:
    if not isinstance(item, dict) or item.get("enabled", True) is False:
        return False
    now = now or datetime.now()
    sched = str(item.get("schedule") or "").strip().lower()
    try:
        last_ts = float(item.get("last_run") or 0)
    except (TypeError, ValueError):
        last_ts = 0.0
    m = re.fullmatch(r"every\s+(\d{1,5})m", sched)
    if m:
        return time.time() - last_ts >= int(m.group(1)) * 60
    if sched == "hourly":
        return time.time() - last_ts >= 3600
    m = re.fullmatch(r"daily\s+([01]?\d|2[0-3]):([0-5]\d)", sched)
    if m:
        due = now.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
        return now >= due and last_ts < due.timestamp()
    return False


def _run_automation(item):
    """Run one automation now (on the caller's thread); returns the chat id."""
    chat_id = generate_uuidv7()
    prompt = str(item.get("prompt") or "").strip()
    title = ("Auto: " + str(item.get("name") or "Automation"))[:60]
    _tl.chat_id = chat_id
    _tl.stop_event = _chat_stop_event(chat_id)
    _tl.error = None
    # Old saved schedules may request bypass; unattended work is always read-only.
    _tl.perm_override = "plan"
    model_id = str(item.get("model") or "") or None
    conv = {"eval_id": None, "new": True, "mode": contracts.api_mode("direct"),
            "modality": contracts.api_modality("text"), "model_a": model_id,
            "model_b": None, "chat_id": chat_id, "auto_model": not model_id,
            "reasoning": {"a": "", "b": ""}, "lane_errors": {"a": [], "b": []},
            "attachments": None, "guide_sent": False, "mcp_guide_hash": None,
            "memory_hash": None, "title": title, "tools": [],
            "allow_delegate": True, "delegate_sent": False}
    prefix = ""
    if _memory_enabled():
        block, _h = _memory_block(_chosen_ws(), exclude_chat_id=chat_id)
        prefix = block or ""
    history = [{"role": "user", "text": prompt}]
    out = {"a": "", "b": ""}
    final_error = None
    _generation_started(chat_id)
    try:
        _save_chat(chat_id, title=title, messages=list(history), mode="direct",
                   modality="text", model_a=model_id, model_b=None, eval_id=None)
        gen = _agent_run(get_client(), prefix + prompt, conv)
        while True:
            try:
                next(gen)
            except StopIteration as stop:
                out = stop.value or out
                break
    except Exception as e:
        final_error = f"{type(e).__name__}: {e}"
        LOG.exception("automation run failed")
    finally:
        _generation_finished(chat_id)
        text = agent.strip_tool_calls(out.get("a") or "").strip()
        reply = {"role": "assistant", "text": text, "text_b": "",
                 "names": {"a": _model_name(model_id) or "Automation", "b": None}}
        if conv.get("tools"):
            reply["tools"] = conv["tools"]
        ckpts = {l: (conv.get(f"_checkpoint_{l}") or {}).get("id")
                 for l in ("a", "b") if (conv.get(f"_checkpoint_{l}") or {}).get("id")}
        if ckpts:
            reply["checkpoints"] = ckpts
        if final_error and not text:
            reply["error"] = final_error
        history.append(reply)
        try:
            _save_chat(chat_id, title=title, messages=history, mode="direct",
                       modality="text", model_a=model_id, model_b=None,
                       eval_id=conv.get("eval_id") if not conv.get("new") else None,
                       tools_guide=True,
                       delegate_guide=bool(conv.get("delegate_sent")))
        except Exception:
            LOG.exception("automation save failed")
        _notify("Arena Desktop", f"Automation '{str(item.get('name') or 'run')[:40]}' finished.", "done")
    return chat_id


def _automation_worker(item):
    try:
        _run_automation(item)
    except Exception:
        LOG.exception("automation worker failed")
    finally:
        with _automation_lock:
            _automation_running.discard(str(item.get("id") or ""))
        try:
            def _mark_last_run(cfg: dict) -> None:
                for it in cfg.get("automations") or []:
                    if str(it.get("id")) == str(item.get("id")):
                        it["last_run"] = int(time.time())
            _update_config(_mark_last_run)
        except Exception:
            LOG.exception("automation last_run save failed")


def _spawn_automation(item) -> bool:
    aid = str(item.get("id") or "")
    with _automation_lock:
        if aid in _automation_running:
            return False
        _automation_running.add(aid)
    threading.Thread(target=_automation_worker, args=(item,), daemon=True).start()
    return True


def _automation_tick():
    for item in load_config().get("automations") or []:
        if not isinstance(item, dict) or _automation_track(item) != "arena":
            continue
        if _automation_due(item):
            _spawn_automation(item)


def _start_automation_scheduler():
    global _scheduler_started
    if _scheduler_started:
        return
    _scheduler_started = True

    def loop():
        while True:
            time.sleep(30)
            try:
                _automation_tick()
            except Exception:
                LOG.exception("automation tick failed")

    threading.Thread(target=loop, daemon=True).start()


def _automation_track(item: dict) -> str:
    return str(item.get("track") or "arena")


@app.route("/api/automations")
def api_automations_list():
    track = _request_track()
    items = load_config().get("automations") or []
    return jsonify({"track": track,
                    "items": [dict(item, permission="plan") for item in items
                              if isinstance(item, dict) and _automation_track(item) == track]})


@app.route("/api/automations", methods=["POST"])
def api_automations_save():
    body = request.get_json(silent=True) or {}
    name = str(body.get("name") or "").strip()
    prompt = str(body.get("prompt") or "").strip()
    schedule = str(body.get("schedule") or "").strip().lower()
    if not name or not prompt:
        return jsonify({"error": "Name and prompt are required.", "code": "bad_request"}), 400
    if not _SCHEDULE_RE.match(schedule):
        return jsonify({"error": "Schedule must be 'daily HH:MM', 'hourly' or 'every Nm'.",
                        "code": "bad_request"}), 400
    permission = "plan"  # no unattended write or shell permissions
    track = _request_track()
    aid = str(body.get("id") or "") or generate_uuidv7()
    entry = {"id": aid, "name": name[:80], "prompt": prompt[:4000], "schedule": schedule,
             "enabled": body.get("enabled") is not False, "permission": permission,
             "track": track,
             "model": str(body.get("model") or "") or None,
             "last_run": 0}
    limit_hit = False

    def _save_auto(cfg: dict) -> None:
        nonlocal limit_hit
        items = list(cfg.get("automations") or [])
        for i, it in enumerate(items):
            if str(it.get("id")) == aid:
                entry["last_run"] = it.get("last_run") or 0
                items[i] = entry
                break
        else:
            if len(items) >= 25:
                limit_hit = True
                return
            items.append(entry)
        cfg["automations"] = items

    _update_config(_save_auto)
    if limit_hit:
        return jsonify({"error": "Maximum of 25 automations reached. Delete one first.",
                        "code": "limit_reached"}), 400
    return jsonify({"ok": True, "item": entry})


@app.route("/api/automations/<aid>", methods=["DELETE"])
def api_automations_delete(aid):
    track = _request_track()
    _update_config(lambda cfg: cfg.__setitem__(
        "automations",
        [it for it in (cfg.get("automations") or [])
         if str(it.get("id")) != str(aid) or _automation_track(it) != track]
    ))
    return jsonify({"ok": True})


@app.route("/api/automations/<aid>/run", methods=["POST"])
def api_automations_run(aid):
    if _request_track() == "google":
        return jsonify({"error": "Scheduled runs start Arena Agent chats. Google AI mode "
                                 "automations are kept here for their own track and run "
                                 "from the Arena track.",
                        "code": "wrong_track"}), 400
    item = next((it for it in (load_config().get("automations") or [])
                 if str(it.get("id")) == str(aid)), None)
    if not item:
        return jsonify({"error": "Automation not found", "code": "gone"}), 404
    if not _spawn_automation(item):
        return jsonify({"error": "That automation is already running.", "code": "busy"}), 409
    return jsonify({"ok": True})


def _archive_agentic_on_arena(session_id: str) -> str | None:
    """POST /api/chat/{id}/archive (Arena Agent sessions). Error or None."""
    path = contracts.PATHS["chat_archive"].format(
        session_id=urllib.parse.quote(str(session_id)))
    client = get_client()
    try:
        if _engine_on():
            if not ENGINE.ready():
                return ("arena.ai is waiting for a check" if ENGINE.challenge
                        else "arena.ai session is still loading")
            response = ENGINE.request(path, body={}, method="POST", timeout=35)
            status, detail = response.status_code, response.error
            if status in (200, 201, 204):
                ENGINE.sync_to(client)
                return None
        else:
            raw = client.session.post(contracts.ORIGIN + path, json={}, timeout=35)
            status, detail = raw.status_code, None
            if status in (200, 201, 204):
                client.sync_cookies()
                return None
    except requests.RequestException as e:
        return str(e)
    if status == 0:
        return f"Can't reach arena.ai: {detail}" if detail else "Can't reach arena.ai"
    if status in (401, 403):
        return "Arena session is not signed in or has expired"
    return f"arena.ai returned HTTP {status}"


def _archive_session_on_arena(session_id: str, agentic: bool):
    """Archive one Arena session. Returns (state, error).

    state is "archived", "failed" or "skipped" (no engine window for the
    evaluation Server Action). Mirrors arena.ai's own sidebar: evaluation
    sessions go through the archiveEvaluationSession Server Action,
    agentic sessions through POST /api/chat/{id}/archive.
    """
    session_id = str(session_id or "").strip()
    if not session_id:
        return "none", None
    if agentic:
        error = _archive_agentic_on_arena(session_id)
        return ("failed", error) if error else ("archived", None)
    if not _engine_on():
        return "skipped", "The arena.ai window is unavailable, so the chat could not be archived on Arena."
    try:
        result = ENGINE.archive_evaluation(session_id)
    except Exception as e:  # engine hiccup must not block the local delete
        return "failed", str(e)
    if result.get("ok"):
        return "archived", None
    detail = str(result.get("error") or "archive failed")
    if detail in ("no_window", "login_open", "probe_no_answer"):
        friendly = "The arena.ai window is not ready yet, so the chat could not be archived on Arena."
    elif "UnrecognizedAction" in detail or "not found on the server" in detail:
        friendly = "Arena changed its internals and refused the archive. The chat may still show on arena.ai."
    else:
        friendly = detail
    return "failed", friendly


def _chat_arena_session(chat: dict):
    """(session_id, agentic) for a stored chat, or (None, False)."""
    if not isinstance(chat, dict):
        return None, False
    native = chat.get("native") if isinstance(chat.get("native"), dict) else {}
    if chat.get("agent_backend") == "arena" or native.get("session_id"):
        session_id = native.get("session_id") or chat.get("eval_id")
        return (str(session_id), True) if session_id else (None, False)
    if chat.get("eval_id"):
        return str(chat["eval_id"]), False
    return None, False


def _delete_chat_everywhere(client, chat_id: str, chat: dict = None):
    """Delete a chat locally and archive it on Arena; returns (ok, message).

    Shared by the delete route's semantics and the delete_subagent tool.
    """
    chat = chat if isinstance(chat, dict) else (_load_chat(chat_id) or {})
    note = ""
    session_id, agentic = _chat_arena_session(chat)
    if session_id:
        if _signed_in_somewhere(client):
            _state, arena_error = _archive_session_on_arena(session_id, agentic)
            if arena_error:
                note = f" It could not be archived on Arena ({arena_error})."
        else:
            note = " It was not archived on Arena (not signed in)."
    if not _delete_chat(chat_id):
        return False, "That sub-agent chat no longer exists."
    _orphan_children(chat_id)
    return True, f"Sub-agent chat deleted.{note}"


@app.route("/api/chats/<chat_id>/delete", methods=["POST"])
def api_chat_delete(chat_id):
    """Delete locally and archive the same conversation on arena.ai."""
    if not _validate_chat_id(chat_id) or not (CHATS_DIR / chat_id).is_dir():
        return jsonify({"error": "Chat not found"}), 404
    chat = _load_chat(chat_id) or {}
    # Stop any active generation on this chat first so it cannot recreate the file on finish.
    if _chat_generating(chat_id):
        _chat_stop_event(chat_id).set()
    # Deleting a still-running sub-agent's chat stops that child first, so
    # it cannot recreate or keep writing into a chat that is going away.
    try:
        _NATIVE_SUBAGENTS.cancel_child(chat_id)
    except Exception:
        pass
    arena_state, arena_error = "none", None
    session_id, agentic = _chat_arena_session(chat)
    if session_id:
        if _signed_in_somewhere(get_client()):
            arena_state, arena_error = _archive_session_on_arena(session_id, agentic)
        else:
            arena_state, arena_error = ("skipped",
                                        "Not signed in, so the chat could not be archived on Arena.")
    if not _delete_chat(chat_id):
        return jsonify({"error": "Chat not found"}), 404
    _orphan_children(chat_id)
    return jsonify({"ok": True, "arena": arena_state, "arena_error": arena_error})


@app.route("/api/arena-chats/<session_id>/archive", methods=["POST"])
def api_arena_chat_archive(session_id):
    """Archive a cloud (not yet imported) chat directly on arena.ai."""
    if not _validate_chat_id(session_id):
        return jsonify({"ok": False, "error": "Invalid chat ID"}), 400
    if not _signed_in_somewhere(get_client()):
        return jsonify({"ok": False, "error": "Not signed in", "code": "auth"}), 401
    data = request.get_json(silent=True) or {}
    agentic = str(data.get("type") or "").lower() == "agentic"
    state_name, error = _archive_session_on_arena(session_id, agentic)
    if state_name == "archived":
        return jsonify({"ok": True, "arena": "archived"})
    return jsonify({"ok": False, "arena": state_name,
                    "error": error or "Arena refused the archive."}), 502


def _evaluation_pair_message_ids(eval_id, pair_pos):
    """Assistant message ids (a, b) of one dual turn from the Arena session.

    Used for chats saved before message ids were stored locally: the
    session groups assistant messages by their parent user message.
    """
    session, error, _ = _arena_get_json(
        contracts.PATHS["evaluation"].format(
            eval_id=urllib.parse.quote(str(eval_id))), timeout=35)
    if error or not isinstance(session, dict):
        return None, None
    raw = [m for m in (session.get("messages") or [])
           if isinstance(m, dict) and str(m.get("role") or "").lower() == "assistant"]
    indexed = list(enumerate(raw))
    indexed.sort(key=lambda pair: (str(pair[1].get("createdAt") or ""), pair[0]))
    pairs: dict = {}
    order: list = []
    for _index, msg in indexed:
        parents = msg.get("parentMessageIds") if isinstance(msg.get("parentMessageIds"), list) else []
        key = str(parents[0]) if parents else f"single:{msg.get('id')}"
        if key not in pairs:
            pairs[key] = {}
            order.append(key)
        lane = "b" if str(msg.get("participantPosition") or "a").lower() == "b" else "a"
        if msg.get("id"):
            pairs[key][lane] = str(msg["id"])
    complete = [pairs[key] for key in order if pairs[key].get("a") and pairs[key].get("b")]
    if isinstance(pair_pos, int):
        if 0 <= pair_pos < len(complete):
            return complete[pair_pos]["a"], complete[pair_pos]["b"]
        return None, None
    if complete:
        return complete[-1]["a"], complete[-1]["b"]
    return None, None


_VOTE_VALUES = ("model_a", "model_b", "tie", "both_bad")


@app.route("/api/chats/<chat_id>/vote", methods=["POST"])
def api_chat_vote(chat_id):
    """Cast the Battle pairwise vote on Arena and reveal the two models.

    The vote itself is submitted by the arena.ai page (its own Server
    Action with a genuine reCAPTCHA token, like the website's vote bar);
    the app stores the choice and the revealed model names on the chat.
    """
    if not _validate_chat_id(chat_id):
        return jsonify({"error": "Invalid chat ID"}), 400
    data = request.get_json(silent=True) or {}
    value = data.get("value")
    if value not in _VOTE_VALUES:
        return jsonify({"error": "Unknown vote value", "code": "bad_request"}), 400
    chat = _load_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404
    if _chat_generating(chat_id):
        return jsonify({"error": "Wait until the current answer finishes before voting.",
                        "code": "busy"}), 409
    if chat.get("mode") not in ("battle", "side-by-side"):
        return jsonify({"error": "Voting is available only in Battle and Side by Side.",
                        "code": "unsupported_selection"}), 400
    eval_id = chat.get("eval_id")
    if not eval_id:
        return jsonify({"error": "This chat has no Arena session to vote on.",
                        "code": "arena_history"}), 422
    messages = [dict(m) if isinstance(m, dict) else m for m in (chat.get("messages") or [])]
    dual_indexes = [i for i, m in enumerate(messages)
                    if isinstance(m, dict) and m.get("role") == "assistant" and "text_b" in m]
    if not dual_indexes:
        return jsonify({"error": "This chat has no paired answers to vote on.",
                        "code": "bad_request"}), 422
    req_a, req_b = data.get("message_a_id"), data.get("message_b_id")
    target = None
    if req_a and req_b:
        for i in dual_indexes:
            ids = messages[i].get("arena_message_ids") or {}
            if ids.get("a") == req_a and ids.get("b") == req_b:
                target = i
                break
        if target is None:
            return jsonify({"error": "Requested message pair was not found in this chat.",
                            "code": "not_found"}), 404
    pair_pos = data.get("pair_index")
    if target is None and isinstance(pair_pos, int):
        if 0 <= pair_pos < len(dual_indexes):
            target = dual_indexes[pair_pos]
        else:
            return jsonify({"error": "Requested answer pair index is out of range.",
                            "code": "bad_request"}), 400
    if target is None:
        target = dual_indexes[-1]
    msg = messages[target]
    if msg.get("vote"):
        return jsonify({"ok": False, "error": "This answer has already been voted on.",
                        "vote": msg.get("vote"), "names": msg.get("names")}), 409
    ids = msg.get("arena_message_ids") or {}
    a_id, b_id = ids.get("a") or req_a, ids.get("b") or req_b
    if not (a_id and b_id):
        a_id, b_id = _evaluation_pair_message_ids(eval_id, dual_indexes.index(target))
    if not (a_id and b_id):
        return jsonify({"error": "Could not identify the Arena messages for the vote.",
                        "code": "arena_history"}), 422
    if not _engine_on():
        return jsonify({"error": "Voting works in the desktop app: "
                        "the vote is submitted by the arena.ai page itself.",
                        "code": "engine_required"}), 503
    res = ENGINE.pairwise_vote({"evaluationSessionId": eval_id,
                                "messageAId": a_id, "messageBId": b_id, "value": value})
    result = (res or {}).get("result") or {}
    if not res or not res.get("ok") or not result.get("success"):
        detail = str(result.get("error") or (res or {}).get("error") or "unknown error")
        LOG.info("vote failed: %s (trace=%s)", detail[:200], (res or {}).get("trace"))
        if "UnrecognizedAction" in detail or "not found on the server" in detail:
            friendly = ("Arena has just updated its website, so voting needs a fresh connection. "
                        "Wait a few seconds and press the vote again.")
        elif detail in ("no_window", "login_open", "probe_no_answer") or detail.startswith("vote_fn_missing"):
            friendly = "The arena.ai window is not ready yet. Wait until it loads, then vote again."
        elif "captcha" in detail.lower() or "recaptcha" in detail.lower():
            friendly = "Arena asked for a human check before accepting the vote. Try again in a moment."
        else:
            short = " ".join(detail.split())[:160]
            friendly = f"Arena did not accept the vote: {short}"
        return jsonify({"error": friendly, "code": "arena_vote"}), 502
    model_a_id, model_b_id = result.get("modelAId"), result.get("modelBId")
    revealed = {str(item.get("id")): item.get("name")
                for item in (result.get("revealed") or [])
                if isinstance(item, dict) and item.get("id") and item.get("name")}
    names = {"a": revealed.get(str(model_a_id)) or _model_name(model_a_id),
             "b": revealed.get(str(model_b_id)) or _model_name(model_b_id)}
    msg["vote"] = value
    msg.setdefault("arena_message_ids", {"a": a_id, "b": b_id})
    if names["a"] or names["b"]:
        # One pair of models serves the whole session: reveal everywhere.
        for i in dual_indexes:
            current = messages[i].get("names") or {}
            messages[i]["names"] = {"a": current.get("a") or names["a"],
                                    "b": current.get("b") or names["b"]}
    _save_chat(chat_id, title=chat.get("title") or "Chat", messages=messages,
               mode=chat.get("mode"), modality=chat.get("modality"),
               model_a=chat.get("model_a") or model_a_id,
               model_b=chat.get("model_b") or model_b_id,
               eval_id=eval_id, source=chat.get("source"),
               tools_guide=chat.get("tools_guide"),
               agent_backend=chat.get("agent_backend"), native=chat.get("native"))
    LOG.info("vote: chat %s value=%s models=%s/%s", chat_id[:8], value, model_a_id, model_b_id)
    return jsonify({"ok": True, "vote": value, "names": messages[target].get("names"),
                    "model_a": model_a_id, "model_b": model_b_id})


# ---------- arena.ai account history (cloud chats) ----------

def _arena_get_json(path: str, timeout: float = 30, method: str = "GET"):
    return _arena_get_json_with_client(get_client(), path, timeout=timeout, method=method)


def _arena_get_json_with_client(client, path: str, timeout: float = 30, method: str = "GET"):
    """Use this turn's account, never another account's browser session."""
    method = str(method or "GET").upper()
    detail = None
    if _client_uses_engine(client):
        if not ENGINE.ready():
            return None, ("arena.ai is waiting for a check" if ENGINE.challenge
                          else "arena.ai session is still loading"), 0
        response = ENGINE.request(path, method=method, timeout=timeout)
        text = response.text
        status = response.status_code
        detail = response.error
        if status == 200:
            ENGINE.sync_to(client)
    else:
        try:
            raw = client.session.request(method, contracts.ORIGIN + path, timeout=timeout)
        except requests.RequestException as e:
            return None, str(e), 0
        text, status = raw.text, raw.status_code
        if status == 200:
            client.sync_cookies()
    if status == 0:
        return None, (f"Can't reach arena.ai: {detail}" if detail else "Can't reach arena.ai"), status
    if status in (401, 403):
        return None, "Arena session is not signed in or has expired", status
    if status != 200:
        return None, f"arena.ai returned HTTP {status}", status
    try:
        return json.loads(text), None, status
    except ValueError:
        return None, "arena.ai returned an unexpected non-JSON reply", status


def _arena_post_json(path: str, payload: dict, timeout: float = 30):
    """POST JSON to an Arena API resource; returns (data, error, http_status)."""
    client = get_client()
    detail = None
    if _engine_on():
        if not ENGINE.ready():
            return None, ("arena.ai is waiting for a check" if ENGINE.challenge
                          else "arena.ai session is still loading"), 0
        response = ENGINE.request(path, body=payload, method="POST", timeout=timeout)
        text, status = response.text, response.status_code
        detail = response.error
        if status == 200:
            ENGINE.sync_to(client)
    else:
        try:
            raw = client.session.post(contracts.ORIGIN + path, json=payload, timeout=timeout)
        except requests.RequestException as e:
            return None, str(e), 0
        text, status = raw.text, raw.status_code
        if status == 200:
            client.sync_cookies()
    if status == 0:
        return None, (f"Can't reach arena.ai: {detail}" if detail else "Can't reach arena.ai"), status
    if status in (401, 403):
        LOG.info("arena POST %s -> HTTP %s via %s: %s", path, status,
                 "engine" if _engine_on() else "session",
                 " ".join((text or "").split())[:200])
        return None, "Arena session is not signed in or has expired", status
    if status != 200:
        LOG.info("arena POST %s -> HTTP %s via %s: %s", path, status,
                 "engine" if _engine_on() else "session",
                 " ".join((text or "").split())[:200])
        return None, f"arena.ai returned HTTP {status}", status
    try:
        return json.loads(text), None, status
    except ValueError:
        return None, "arena.ai returned an unexpected non-JSON reply", status


def _resolve_auto_modality(message: str, has_image: bool = False) -> str:
    """Ask Arena's own auto-modality router, like Battle+Auto on the website.

    Returns an Arena API modality. Any failure falls back to chat so a router
    hiccup never blocks the message itself.
    """
    try:
        data, error, _status = _arena_post_json(
            contracts.PATHS["auto_modality"],
            {"user_prompt": message, "has_image": bool(has_image)},
            timeout=20)
    except Exception as exc:  # the router must never block the message itself
        LOG.info("auto-modality router unavailable (%s); using chat", exc)
        return "chat"
    if error or not isinstance(data, dict):
        if error:
            LOG.info("auto-modality router unavailable (%s); using chat", error)
        return "chat"
    modality = contracts.pick_auto_modality(data.get("probabilities"), has_image=has_image)
    LOG.info("auto-modality resolved to %s", modality)
    return modality


@app.route("/api/arena-chats")
def api_arena_chats():
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "entries": [], "error": "Not signed in", "code": "auth"}), 401
    limit_raw = request.args.get("limit", "50")
    try:
        limit = max(1, min(50, int(limit_raw)))
    except ValueError:
        limit = 50
    query = urllib.parse.urlencode({"limit": limit, "includeArchived": "false"})
    data, error, status = _arena_get_json(f"{contracts.PATHS['history_unified']}?{query}", timeout=35)
    if error:
        code = 503 if status == 0 else status
        return jsonify({"ok": False, "entries": [], "error": error, "code": "arena_history"}), code
    raw_entries = data.get("entries") if isinstance(data, dict) else []
    entries = []
    for raw in raw_entries or []:
        summary = history_sync.entry_summary(raw)
        if not summary:
            continue
        local = _find_chat_by_eval(summary["eval_id"])
        summary["local_chat_id"] = local.get("id") if local else None
        # A local Agent conversation is a direct-battle evaluation on
        # Arena's side; label it by the mode the user actually used here.
        # Native Agent chats store the Arena session id as eval_id too, so
        # agentic entries link to their local copy the same way.
        summary["local_mode"] = local.get("mode") if local else None
        entries.append(summary)
    return jsonify({
        "ok": True,
        "entries": entries,
        "pagination": data.get("pagination") if isinstance(data, dict) else None,
        "partial": bool(data.get("partial")) if isinstance(data, dict) else False,
    })


@app.route("/api/arena-chats/<eval_id>/open", methods=["POST"])
def api_arena_chat_open(eval_id):
    if not _validate_chat_id(eval_id):
        return jsonify({"error": "Invalid Arena chat ID"}), 400
    data = request.get_json(silent=True) or {}
    kind = str(data.get("type") or "evaluation")
    if kind == "agentic":
        local = _find_chat_by_eval(eval_id)
        if local:
            return jsonify({"ok": True, "chat_id": local["id"], "imported": False})
        # Import the cloud Arena Agent session as a continuable local chat.
        # The native coordinates are the session id itself (Arena's strict
        # bootstrap guarantees triggerAddress == sessionId); the stream
        # cursor is unknown, so the first continuation drains the backlog
        # before appending (needs_drain). The transcript fetch is
        # best-effort: continuation must work even if it fails.
        title = str(data.get("title") or "").strip()
        messages = []
        cursor = None
        session, error, _status = _arena_get_json(
            contracts.PATHS["chat_session"].format(
                session_id=urllib.parse.quote(str(eval_id))), timeout=35)
        if not error and isinstance(session, dict):
            title = history_sync.agentic_title(session) or title
            messages = history_sync.agentic_messages(session)
            # The snapshot carries the authoritative stream cursor; with it
            # the first continuation subscribes at the head directly and no
            # backlog draining is needed at all.
            cursor = history_sync.agentic_last_event_id(session)
        if not title:
            first_user = next((m for m in messages if m.get("role") == "user"), None)
            title = (first_user["text"][:50] if first_user else "") or "Arena Agent"
        _save_chat(eval_id, title=title, messages=messages, mode="agent", modality="text",
                   model_a=None, model_b=None, eval_id=eval_id, source="arena",
                   agent_backend="arena",
                   native={"backend": "arena", "session_id": eval_id,
                           "trigger_address": eval_id, "last_event_id": cursor,
                           "needs_drain": cursor is None})
        return jsonify({"ok": True, "chat_id": eval_id, "imported": True})
    local = _find_chat_by_eval(eval_id)
    if local:
        return jsonify({"ok": True, "chat_id": local["id"], "imported": False})
    session, error, status = _arena_get_json(
        contracts.PATHS["evaluation"].format(eval_id=urllib.parse.quote(eval_id)), timeout=45)
    if error:
        code = 503 if status == 0 else status
        return jsonify({"ok": False, "error": error, "code": "arena_history"}), code
    try:
        converted = history_sync.session_to_local(session, model_name=_model_name)
    except Exception as e:
        return jsonify({"ok": False, "error": f"Could not import this Arena chat: {e}"}), 422
    _save_chat(eval_id, title=converted["title"], messages=converted["messages"],
               mode=converted["mode"], modality=converted["modality"],
               model_a=converted.get("model_a"), model_b=converted.get("model_b"),
               eval_id=eval_id, source="arena")
    return jsonify({"ok": True, "chat_id": eval_id, "imported": True})


LOG = logging.getLogger("arena.desktop")

_tl = threading.local()  # per request: the last error shown to the user, kept in the chat history


def _sse(obj) -> str:
    if obj.get("type") == "error" and obj.get("model") not in ("a", "b"):
        # Lane-scoped model errors are persisted per lane by the caller; the
        # thread-local is reserved for a failure of the whole turn.
        _tl.error = obj.get("message")
    return f"data: {json.dumps(obj, ensure_ascii=False)}\n\n"


def _sse_wrap(gen, chat_id=None, *, already_reserved: bool = False):
    """A crash must not end the stream silently: report it as an error event."""
    if not already_reserved:
        _generation_started(chat_id)
    # Per-chat stop: /api/stop sets this exact event for this chat only.
    _tl.stop_event = _chat_stop_event(chat_id) if chat_id else None
    _tl.chat_id = chat_id
    try:
        yield from gen
    except Exception as e:
        yield _sse({"type": "error", "code": "internal", "message": "The app hit an internal error.",
                    "detail": f"{type(e).__name__}: {e}", "retry": True})
        yield _sse({"type": "done", "text_a": "", "text_b": ""})
    finally:
        _tl.stop_event = None
        _tl.chat_id = None
        _generation_finished(chat_id)


def _workspace_dir() -> Path:
    raw = _settings_value("workspace_dir")
    return Path(raw).expanduser() if raw else workspace.PROJECTS_DIR / "workspace"


def _browser_tools_on() -> bool:
    return _settings_value("browser_tools_enabled") is not False


def _agent_browser():
    """The callable LocalTools uses to reach the agent's Chrome, or None when switched off."""
    if not _browser_tools_on():
        return None
    headless = _settings_value("browser_headless") is not False

    def get():
        browser = browser_agent.get_browser(headless=headless)
        browser.close_idle()
        return browser
    return get


def _skill_set(root) -> "skills.SkillSet":
    """The skills offered for ``root``: built-ins plus the folder's .codify and .arena skills,
    minus the ones switched off in Settings."""
    disabled = _settings_value("skills_disabled")
    try:
        return skills.load_skills(root, disabled=disabled if isinstance(disabled, list) else ())
    except Exception:
        LOG.exception("loading skills for %s failed", root)
        return skills.EMPTY


def _chosen_ws() -> Path | None:
    """The folder picked for the track being addressed (Arena by default)."""
    raw = _settings_value("workspace_dir")
    return Path(raw).expanduser() if raw else None


def _panel_workspace_root() -> Path:
    """Folder shown in the right Workspace panel.

    With no explicitly chosen folder, show ArenaProjects itself so Code-mode
    project folders and the default Agent workspace are both visible.
    """
    chosen = _chosen_ws()
    return (chosen if chosen is not None else workspace.PROJECTS_DIR).expanduser().resolve()


class _HttpStream:
    """A requests response with the EngineResponse interface, for running without the desktop engine."""

    def __init__(self, resp=None, error=None):
        self._r, self.error = resp, error
        self.status_code = resp.status_code if resp is not None else 0
        self.headers = dict(resp.headers) if resp is not None else {}

    def iter_text(self):
        if self._r is None:
            return
        dec = codecs.getincrementaldecoder("utf-8")("replace")
        for chunk in self._r.iter_content(chunk_size=None):
            if chunk:
                yield dec.decode(chunk)
        yield dec.decode(b"", final=True)

    @property
    def text(self) -> str:
        if not hasattr(self, "_text"):
            self._text = "".join(self.iter_text())
        return self._text


def _client_account_id(client) -> str | None:
    account_id = getattr(client, "_arena_account_id", None)
    if account_id and str(account_id) != "current":
        return str(account_id)
    return _current_account_id()


def _client_uses_engine(client) -> bool:
    """The one visible browser engine always belongs to the current account.

    A leased non-current account has its own requests.Session/cookie jar and
    must use it directly; routing it through ENGINE would silently send the
    work as the current account and then sync the wrong cookies back.
    """
    if not _engine_on():
        return False
    account_id = _client_account_id(client)
    return not account_id or str(account_id) == str(_current_account_id() or "")


def _send(client: ArenaClient, path: str, body: dict):
    # Video Arena may take up to ten minutes.  Keep every other modality on
    # the existing three/five-minute guardrails.
    timeout = 720 if body.get("modality") == "video" else 300
    if _client_uses_engine(client):
        if not ENGINE.wait_ready(30):
            return _HttpStream(error=f"arena.ai is waiting for a {ENGINE.challenge} check" if ENGINE.challenge
                               else "arena.ai window is still loading")
        # The website attaches a genuine `cx` client-interaction blob to
        # every chat submit; without it Arena treats the send as suspect
        # and rate-limits expensive modalities (Video first).
        return ENGINE.request(path, body, timeout=timeout, cx=True)
    try:
        read_idle = timeout if body.get("modality") == "video" else STREAM_IDLE_TIMEOUT
        r = client.session.post(contracts.ORIGIN + path, json=body, stream=True, timeout=(15, read_idle))
    except requests.RequestException as e:
        return _HttpStream(error=str(e))
    client.sync_cookies()
    return _HttpStream(r)


def _wait_for(check, seconds: int):
    """Poll check() once a second with keep-alive pings; returns its first truthy value."""
    for i in range(seconds):
        value = check()
        if value or _stopped():
            return value
        time.sleep(POLL_TICK)
        if i % 10 == 9:
            yield _sse({"type": "ping"})
    return check()


def _permit(mode: str, tool: str, info: dict):
    """Apply the permission mode to one action, asking the user when needed.
    Yields SSE events; returns "allow", "deny" (the user said no) or "blocked" (the mode forbids it)."""
    if isinstance(BROKER, permissions.PermissionBroker):
        verdict = BROKER.check(
            mode, tool, info.get("inside", True), info.get("command", ""),
            chat_id=getattr(_tl, "chat_id", None),
        )
    else:
        verdict = BROKER.check(mode, tool, info.get("inside", True), info.get("command", ""))
    if verdict == "allow":
        return "allow"
    if verdict == "deny":
        why = "Plan mode is read-only" if mode == "plan" else "This command is never allowed"
        yield _sse({"type": "notice", "level": "warn", "text": f"{why}: {info.get('summary')}"})
        return "blocked"
    # Tag the request with its chat so the UI can keep other chats usable
    # while this one waits for an answer.
    info = dict(info, chat_id=getattr(_tl, "chat_id", None))
    pid = BROKER.ask(dict(info, mode=mode))
    answer = None
    try:
        yield _sse(dict(info, type="permission", id=pid, mode=mode))
        answer = yield from _wait_for(lambda: BROKER.wait(pid, 0), 600)
    finally:
        if not answer:
            BROKER.resolve(pid, "deny")
            BROKER.wait(pid, 0)
            answer = "deny"
    yield _sse({"type": "permission_done", "id": pid, "decision": answer})
    return answer


_preview = {"port": None, "server": None, "roots": {}, "by_path": {}}
_preview_lock = threading.Lock()


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def list_directory(self, path):
        self.send_error(403, "Directory listing disabled")

    def _host_allowed(self) -> bool:
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0].strip().lower()
        return host in ("127.0.0.1", "localhost", "[::1]")

    def do_GET(self):
        if not self._host_allowed():
            self.send_error(403, "Forbidden host")
            return
        super().do_GET()

    def do_HEAD(self):
        if not self._host_allowed():
            self.send_error(403, "Forbidden host")
            return
        super().do_HEAD()

    def translate_path(self, path):
        parsed = urllib.parse.urlparse(path).path
        parts = [p for p in parsed.split("/") if p]
        if len(parts) < 2 or parts[0] != "p":
            return os.path.join(self.directory, "__nonexistent__")
        token = parts[1]
        with _preview_lock:
            root = _preview["roots"].get(token)
        if root is None:
            return os.path.join(self.directory, "__nonexistent__")
        rel_parts = [urllib.parse.unquote(p) for p in parts[2:]]
        target = (root / Path(*rel_parts)).resolve() if rel_parts else root
        if target != root and root not in target.parents:
            return os.path.join(str(root), "__nonexistent__")
        return str(target)


def _preview_url(root: Path):
    """Serve generated sites from a separate port and unguessable per-project token
    so their scripts cannot call this app's API or enumerate sibling workspaces."""
    resolved = Path(root).expanduser().resolve()
    if not (resolved / "index.html").is_file():
        return None
    with _preview_lock:
        if _preview["port"] is None:
            srv = http.server.ThreadingHTTPServer(
                ("127.0.0.1", 0),
                functools.partial(_QuietHandler, directory=str(workspace.PROJECTS_DIR.resolve())),
            )
            _preview["port"] = srv.server_address[1]
            _preview["server"] = srv
            threading.Thread(target=srv.serve_forever, daemon=True).start()
        key = str(resolved)
        token = _preview["by_path"].get(key)
        if not token:
            token = secrets.token_urlsafe(12)
            _preview["by_path"][key] = token
            _preview["roots"][token] = resolved
            if len(_preview["roots"]) > 64:
                old_tok = next(iter(_preview["roots"]))
                old_root = _preview["roots"].pop(old_tok, None)
                if old_root is not None:
                    _preview["by_path"].pop(str(old_root), None)
        port = _preview["port"]
    return f"http://127.0.0.1:{port}/p/{token}/index.html"


def _save_webdev(lane: str, files: list, conv: dict):
    """Mirror a code answer into its local project folder, asking first unless the mode allows edits."""
    root = workspace.project_dir(conv["chat_id"], conv["title"], lane, base=_chosen_ws())
    plan = workspace.plan_project(root, files)
    mode = _perm_mode()
    write = delete = False
    if plan["writes"]:
        write = (yield from _permit(mode, "write_project", {
            "tool": "write_project", "path": str(root), "rel": root.name, "inside": True,
            "summary": f"Save {len(plan['writes'])} code file(s) from model {lane.upper()} to {root}",
            "files": sorted(plan["writes"])[:50]})) == "allow"
    if plan["deletes"]:
        delete = (yield from _permit(mode, "delete", {
            "tool": "delete", "path": str(root), "rel": root.name, "inside": True,
            "summary": f"Remove {len(plan['deletes'])} file(s) the new answer dropped from {root}",
            "files": plan["deletes"][:50]})) == "allow"
    written, deleted = workspace.apply_project(plan, write=write, delete=delete) if (write or delete) else (0, 0)
    saved = write or not plan["writes"]
    yield _sse({"type": "files_written", "model": lane, "root": str(root), "written": written, "deleted": deleted,
                "unchanged": plan["unchanged"], "skipped": plan["skipped"], "saved": saved,
                "files": plan["files"], "preview": _preview_url(root) if saved else None})


def _record_preview(conv, lane, url):
    if not isinstance(url, str):
        return False
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    saved = conv.setdefault("preview_artifacts", [])
    if any(item.get("url") == url and item.get("lane") == lane for item in saved):
        return False
    saved.append({"kind": "preview", "lane": lane, "url": url,
                  "name": "Deployed preview", "title": "Deployed preview"})
    return True


def _webdev_metadata(client, message_id):
    if not _validate_chat_id(str(message_id or "")):
        return None
    payload, error, status = _arena_get_json_with_client(
        client, f"/api/evaluation/webdev/{message_id}", timeout=5)
    if error or status != 200:
        return None
    return contracts.find_preview_url(payload)


def _collect_webdev_previews(client, conv):
    """A bounded post-stream check; failures never block saving the answer."""
    pending = dict(conv.get("last_arena_ids") or {})
    pending = {lane: mid for lane, mid in pending.items() if lane in ("a", "b") and mid}
    for attempt in range(3):
        if not pending or _stopped():
            break
        for lane, mid in list(pending.items()):
            try:
                url = _webdev_metadata(client, mid)
            except Exception:
                url = None
            if url:
                if _record_preview(conv, lane, url):
                    yield _sse({"type": "preview", "model": lane, "url": url})
                pending.pop(lane, None)
        if pending and attempt < 2:
            yield _sse({"type": "ping"})
            time.sleep(POLL_TICK)


def _webdev_event(lane: str, item: dict, conv: dict):
    event = item.get("event")
    if event == "title" and isinstance(item.get("title"), str):
        conv["title"] = item["title"][:80]
    ev_id = str(item.get("id") or f"webdev-{lane}-{event or 'step'}")
    yield _sse({"type": "webdev", "id": ev_id, "model": lane, "event": event, "data": item})
    files = workspace.webdev_files(item)
    if files:
        _last_webdev[(conv["chat_id"], lane)] = {"title": conv["title"], "files": files}
        yield from _save_webdev(lane, files, conv)
    url = contracts.find_preview_url(item)
    if event == "preview-ready" or url:
        if url:
            _record_preview(conv, lane, url)
        yield _sse({"type": "preview", "model": lane, "url": url, "status": item.get("status"),
                    "message": item.get("message") or item.get("reason")})


# ARENA_STREAM_DUMP=1 writes every raw stream line to ~/.arena-cli/streams/<chat>.txt, to study arena's stream parts.
_DUMP_DIR = (CHATS_DIR.parent / "streams") if os.environ.get("ARENA_STREAM_DUMP") else None


def _dump_line(conv: dict, line) -> None:
    raw = line if isinstance(line, str) else line.decode("utf-8", "replace")
    try:
        _DUMP_DIR.mkdir(parents=True, exist_ok=True)
        with open(_DUMP_DIR / f"{conv['chat_id'][:8]}.txt", "a", encoding="utf-8") as f:
            f.write(raw.rstrip("\r\n") + "\n")
    except OSError:
        pass


def _save_media(m: dict, lane: str, conv: dict):
    """Keep a generated image, video or sound in the folder the user picked (when they picked one)."""
    ws = _chosen_ws()
    done = conv.setdefault("media_saved", set())
    if ws is None or m["url"] in done:
        return
    done.add(m["url"])
    try:
        blob, mime, final_url = _download_public_https(m["url"], max_bytes=150 * 1024 * 1024, timeout=120)
        ext = Path(urlparse(final_url).path).suffix[:6] or mimetypes.guess_extension(mime) or ".bin"
        ws.mkdir(parents=True, exist_ok=True)
        target = ws / f"{workspace.slug(conv['title'])}-{lane}-{uuid.uuid4().hex[:6]}{ext}"
        target.write_bytes(blob)
    except (requests.RequestException, OSError, ValueError, OverflowError) as e:
        yield _sse({"type": "notice", "model": lane, "text": f"Could not save the {m.get('kind') or 'file'}: {e}"})
        return
    yield _sse({"type": "notice", "model": lane, "text": f"Saved to {target}"})


def _code_root(chat_id: str, title: str, lane: str, mode: str) -> Path:
    """Where the files an AI builds land: the picked folder (option-a/option-b when two models answer),
    else this chat's own folder under ArenaProjects."""
    ws = _chosen_ws()
    if ws is None:
        return workspace.project_dir(chat_id, title, lane)
    return (ws / agent.LANE_DIRS[lane] if mode in ("battle", "side-by-side") else ws).expanduser().resolve()


def _sync_file(root: Path) -> Path:
    return CHATS_DIR.parent / "sync" / (hashlib.sha1(str(root).lower().encode()).hexdigest()[:16] + ".json")


def _sync_load(root: Path) -> dict:
    """What the AI last wrote to each file in a folder (path -> sha1), to spot the user's own edits."""
    try:
        return json.loads(_sync_file(root).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _sync_save(root: Path, man: dict) -> None:
    try:
        f = _sync_file(root)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(man), encoding="utf-8")
    except OSError:
        pass


def _digest(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def _line_delta(old: str, new: str):
    """Lines added and removed between two versions of a file."""
    add = rem = 0
    for tag, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old.splitlines(), new.splitlines(), autojunk=False).get_opcodes():
        if tag in ("replace", "delete"):
            rem += i2 - i1
        if tag in ("replace", "insert"):
            add += j2 - j1
    return add, rem


_SB_VERB = {"read": "Read", "run": "Ran", "touch": "Changed"}


def _sandbox_call(lane: str, call: dict, conv: dict):
    """arena.ai's model used one of arena's own sandbox tools. Copy file writes, edits, deletes and downloads
    into the local project folder, and show the step as an activity row like arena.ai's."""
    op = contracts.sandbox_op(call)
    LOG.info("chat %s sandbox %s %s %s", conv["chat_id"][:8], lane, op["tool"], op.get("path") or op.get("detail", ""))
    row = {"id": op["id"], "kind": op["kind"], "tool": op["tool"], "path": op.get("path"), "detail": op.get("detail"),
           "verb": _SB_VERB.get(op["kind"], op["tool"])}
    if op["kind"] in ("write", "edit") and not (op.get("content") or op.get("old")):
        # arena.ai streams each call twice: first with empty arguments, then complete. Write on the complete one.
        row.update(verb="Writing" if op["kind"] == "write" else "Editing", pending=True)
    elif op["kind"] in ("write", "edit", "delete", "download"):
        root = _code_root(conv["chat_id"], conv["title"], lane, conv["mode"])
        if op["kind"] != "delete" and conv.get("mirror_ok") is None:
            info = {"tool": "write_file", "summary": f"Copy the files the AI writes into {root}", "inside": True,
                    "path": str(root), "rel": ".", "model": lane}
            conv["mirror_ok"] = (yield from _permit(_perm_mode(), "write_file", info)) == "allow"
        try:
            if op["kind"] != "delete" and not conv["mirror_ok"]:
                raise PermissionError("not copied: the permission mode does not allow it")
            target = workspace._inside(root, op["path"])
            rel = target.relative_to(root).as_posix()
            man = _sync_load(root)
            old = target.read_text(encoding="utf-8", errors="replace") if target.is_file() else None
            if op["kind"] == "delete":
                # A blanket approval to copy edits is not approval to delete.
                # Never remove a user's untracked or locally modified file.
                if target.is_file():
                    if rel not in man or _digest(target.read_bytes()) != man[rel]:
                        raise PermissionError("not deleted: file is untracked or has local changes")
                    info = {"tool": "delete", "summary": f"Delete mirrored file {rel}", "inside": True,
                            "path": str(target), "rel": rel, "model": lane}
                    if (yield from _permit(_perm_mode(), "delete", info)) != "allow":
                        raise PermissionError("not deleted: permission was not granted")
                    if not target.is_file() or _digest(target.read_bytes()) != man[rel]:
                        raise PermissionError("not deleted: file changed while awaiting permission")
                    target.unlink()
                man.pop(rel, None)
                row["verb"] = "Deleted"
            else:
                if target.exists() and (not target.is_file() or rel not in man or _digest(target.read_bytes()) != man[rel]):
                    raise PermissionError("not copied: file is untracked or has local changes")
                if op["kind"] == "download":
                    data, _mime, _final = _download_public_https(op["url"], max_bytes=50 * 1024 * 1024, timeout=60)
                    row["verb"] = "Saved"
                else:
                    if op["kind"] == "edit":
                        if old is None or op["old"] not in old:
                            raise ValueError("not copied: your copy of this file differs from the AI's")
                        new = old.replace(op["old"], op["new"], 1)
                    else:
                        new = op["content"]
                    row["add"], row["del"] = _line_delta(old or "", new)
                    row["verb"] = "Created" if old is None else "Edited"
                    data = new.encode("utf-8")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(data)
                man[rel] = _digest(data)
            _sync_save(root, man)
            row.update(abs=str(target), root=str(root))
        except (OSError, ValueError, requests.RequestException) as e:
            row["error"] = str(e)[:160]
    rows = conv.setdefault("sandbox", [])
    if row["id"]:
        rows[:] = [r for r in rows if not (r.get("id") == row["id"] and r.get("model") == lane)]
    rows.append(dict(row, model=lane))
    yield _sse(dict(row, type="sandbox", model=lane))


def _sandbox_result(lane: str, res: dict, conv: dict):
    """A sandbox tool finished: tick its row, and pass on any preview link (<id>.arena.site) it carries."""
    rid = res.get("toolCallId") or res.get("id")
    out = res.get("result", res.get("output"))
    bad = isinstance(out, dict) and bool(out.get("error") or out.get("success") is False or out.get("isError"))
    for row in conv.get("sandbox", []):
        if row.get("id") == rid and row.get("model") == lane:
            row["ok"] = not bad
    yield _sse({"type": "sandbox_done", "model": lane, "id": rid, "ok": not bad})
    url = contracts.find_preview_url(out)
    if url and url not in conv.setdefault("previews", set()):
        conv["previews"].add(url)
        _record_preview(conv, lane, url)
        yield _sse({"type": "preview", "model": lane, "url": url})


def _local_edits(root: Path):
    """Files the user changed on disk since the AI last wrote them, as a note in front of the next message."""
    man = _sync_load(root)
    changed, parts, size = [], [], 0
    for rel, digest in list(man.items()):
        try:
            data = (root / rel).read_bytes()
        except OSError:
            continue
        if _digest(data) == digest:
            continue
        changed.append(rel)
        text = data.decode("utf-8", "replace")
        if size + len(text) <= 60_000 and len(parts) < 12:
            parts.append(f"--- {rel} ---\n{text}")
            size += len(text)
        man[rel] = _digest(data)
    if not changed:
        return [], ""
    _sync_save(root, man)
    extra = [r for r in changed if not any(p.startswith(f"--- {r} ---") for p in parts)]
    note = ("I edited these files on my computer since your last change. Update your copy of each one to exactly "
            "this content before you continue:\n\n" + "\n\n".join(parts)
            + (f"\n\nAlso changed (too large to include): {', '.join(extra)}" if extra else "") + "\n\nMy message:\n")
    return changed, note


def _line_events(r, conv: dict):
    """Turn arena's stream into SSE events; returns the answer text per lane."""
    out = {"a": "", "b": ""}
    reasoning = conv.setdefault("reasoning", {"a": "", "b": ""})
    split = contracts.LineSplitter()
    expected = {"a", "b"} if conv.get("mode") in ("battle", "side-by-side") else {"a"}
    finished = set()

    def handle(line):
        if _DUMP_DIR:
            _dump_line(conv, line)
        parsed = contracts.parse_line(line)
        if not parsed:
            return
        lane, kind, value = parsed
        if kind == "finish":
            finished.add(lane)
            return
        if kind == "text":
            out[lane] += str(value)
            yield _sse({"type": "text", "model": lane, "text": str(value)})
        elif kind == "reasoning":
            reasoning[lane] += str(value)
            yield _sse({"type": "reasoning", "model": lane, "text": str(value)})
        elif kind == "source":
            yield _sse({"type": "source", "model": lane, "data": value})
        elif kind == "error":
            finished.add(lane)  # a lane that errored will not stream more
            message = f"Model {lane.upper()} stopped with an error: {value}"
            conv.setdefault("lane_errors", {"a": [], "b": []}).setdefault(lane, []).append(message)
            yield _sse({"type": "error", "code": "model", "model": lane, "retry": True,
                        "message": message})
        elif kind == "tool_call" and isinstance(value, dict):
            yield from _sandbox_call(lane, value, conv)
        elif kind == "tool_result" and isinstance(value, dict):
            yield from _sandbox_result(lane, value, conv)
        elif kind in ("data", "file", "annotation"):
            items = contracts.webdev_items(value)
            for item in items:
                yield from _webdev_event(lane, item, conv)
            if not items:
                for m in contracts.find_media(value):
                    yield _sse(dict(m, type="media", model=lane))
                    yield from _save_media(m, lane, conv)
                url = contracts.find_preview_url(value)
                if url:
                    _record_preview(conv, lane, url)
                    yield _sse({"type": "preview", "model": lane, "url": url})

    def _chunks():
        # A silent stream (server hang, dead connection) raises a read
        # timeout here; turn it into a graceful end-of-turn instead of an
        # endless spinner.
        try:
            yield from r.iter_text()
        except requests.RequestException as e:
            if "timed out" in str(e).lower() or "timeout" in str(e).lower():
                yield "\x00stalled"
                return
            raise

    for chunk in _chunks():
        if chunk == "\x00stalled":
            yield _sse({"type": "notice", "level": "warn",
                        "text": f"The model stopped sending data ({STREAM_IDLE_TIMEOUT}s) - "
                                "the stream was closed to avoid a hang. Send 'continue' to resume."})
            return out
        for line in split.feed(chunk):
            yield from handle(line)
        if _stopped():
            yield _sse({"type": "notice", "text": "Stopped."})
            return out
        if expected <= finished:
            # Every lane already sent its finish record: do not sit on a
            # half-open stream until the server decides to close it (the
            # "answer is here but generation never ends" hang).
            for line in split.flush():
                yield from handle(line)
            return out
    for line in split.flush():
        yield from handle(line)
    return out


# ----------------------------------------------------------------------
# Usage telemetry (v5.1.5): the app counts its own Arena sends per
# account/day and logs every 429, so Settings -> Usage can show where
# the daily balance goes. Best-effort: it must never break a send.
USAGE_FILE = COOKIE_FILE.parent / "usage.json"
_USAGE = None
_USAGE_SENDS_SINCE_SAVE = 0


def _usage() -> dict:
    global _USAGE
    if _USAGE is None:
        try:
            data = json.loads(USAGE_FILE.read_text(encoding="utf-8"))
            _USAGE = data if isinstance(data, dict) else {}
        except Exception:
            _USAGE = {}
        _USAGE.setdefault("days", {})
        _USAGE.setdefault("events", [])
    return _USAGE


def _usage_save() -> None:
    try:
        USAGE_FILE.parent.mkdir(parents=True, exist_ok=True)
        USAGE_FILE.write_text(json.dumps(_usage(), ensure_ascii=False), encoding="utf-8")
    except Exception:
        pass


def _usage_account(account_id=None):
    try:
        store = _accounts_load()
        wanted = str(account_id) if account_id else store.get("current")
        record = next((a for a in store.get("accounts") or [] if a.get("id") == wanted), None)
        if record:
            return str(record.get("id") or wanted or "current"), (record.get("email") or record.get("name") or "")
        if wanted:
            return str(wanted), ""
    except Exception:
        pass
    return "current", ""


def _usage_day() -> dict:
    import datetime
    days = _usage()["days"]
    today = datetime.date.today().isoformat()
    for old in sorted(days)[:-14]:
        if old != today:
            days.pop(old, None)
    return days.setdefault(today, {})


def _usage_blank(email=""):
    return {"email": email, "sends": 0, "by_modality": {}, "models": {}, "rate_limits": 0}


def _usage_note_send(conv, account_id=None) -> None:
    global _USAGE_SENDS_SINCE_SAVE
    try:
        account_id, email = _usage_account(account_id or (conv or {}).get("account_id"))
        acct = _usage_day().setdefault(account_id, _usage_blank(email))
        if email:
            acct["email"] = email
        acct["sends"] = int(acct.get("sends") or 0) + 1
        lane = _pacer_lane_key(conv)
        by_mod = acct.setdefault("by_modality", {})
        by_mod[lane] = int(by_mod.get(lane) or 0) + 1
        model = str((conv or {}).get("model_a") or "")
        if model:
            models = acct.setdefault("models", {})
            models[model] = int(models.get(model) or 0) + 1
        _USAGE_SENDS_SINCE_SAVE += 1
        if _USAGE_SENDS_SINCE_SAVE >= 10:
            _USAGE_SENDS_SINCE_SAVE = 0
            _usage_save()
    except Exception:
        pass


def _usage_note_429(conv, err, account_id=None) -> None:
    try:
        account_id, email = _usage_account(account_id or (conv or {}).get("account_id"))
        acct = _usage_day().setdefault(account_id, _usage_blank(email))
        acct["rate_limits"] = int(acct.get("rate_limits") or 0) + 1
        events = _usage()["events"]
        events.append({"ts": int(time.time()), "account": email or account_id,
                       "modality": _pacer_lane_key(conv),
                       "model": str((conv or {}).get("model_a") or ""),
                       "wait": (err or {}).get("wait"),
                       "message": str((err or {}).get("message") or "")[:200]})
        del events[:-50]
        _usage_save()
    except Exception:
        pass


# ----------------------------------------------------------------------
# Adaptive request pacing (v5.1.1): a client-side governor in front of
# every chat send. Short Arena throttles are mostly triggered by bursts
# (parallel chats, sub-agents, fan-out, retries), so sends pass a
# per-lane token bucket with a concurrency cap; observed 429 resets
# teach it to slow down and queue until the reset instead of erroring.
# Daily-quota waits (hours) are never queued - they surface as before.
_PACER_PRESETS = {
    "gentle": {"text_interval": 3.0, "media_interval": 10.0, "burst": 3, "max_wait": 90.0},
    "strict": {"text_interval": 6.0, "media_interval": 20.0, "burst": 2, "max_wait": 120.0},
}
_PACER_LOCK = threading.Lock()
_PACER_LANES: dict = {}


def _pacing_params() -> dict:
    try:
        cfg = load_config()
    except Exception:
        cfg = {}
    params = dict(_PACER_PRESETS.get(str(cfg.get("pacing_preset") or "gentle"),
                                      _PACER_PRESETS["gentle"]))
    params["enabled"] = cfg.get("pacing", True) is not False
    for key in ("text_interval", "media_interval", "burst", "max_wait"):
        value = cfg.get("pacing_" + key)
        if isinstance(value, (int, float)) and value >= 0:
            params[key] = float(value)
    return params


def _pacer_lane_key(conv) -> str:
    return "media" if str((conv or {}).get("modality") or "") in ("image", "video") else "text"


def _pacer_scope_key(conv) -> str:
    """Pacing bucket for one Arena account + modality.

    The current account keeps the historical plain ``text``/``media`` keys;
    a leased background account gets its own bucket so its cooldown does
    not throttle (or get hidden by) the interactive account.
    """
    lane = _pacer_lane_key(conv)
    account_id = str((conv or {}).get("account_id") or "")
    current_id = str(_current_account_id() or "")
    if not account_id or account_id == current_id:
        return lane
    return f"account:{account_id}:{lane}"


def _pacer_lane(key: str) -> dict:
    lane = _PACER_LANES.get(key)
    if lane is None:
        lane = {"tokens": None, "last_refill": 0.0, "interval": None,
                "cooldown_until": 0.0, "in_flight": 0, "last_429": 0.0}
        _PACER_LANES[key] = lane
    return lane


class _PacerPermit:
    __slots__ = ("counted", "lane", "released")

    def __init__(self, lane=None, counted=False):
        self.lane, self.counted, self.released = lane, counted, False

    def release(self):
        if self.released:
            return
        self.released = True
        if self.counted and self.lane is not None:
            with _PACER_LOCK:
                self.lane["in_flight"] = max(0, self.lane["in_flight"] - 1)


def _pacer_acquire(conv):
    """Wait for a send slot; yields a pacing notice/pings, returns a permit."""
    params = _pacing_params()
    if not params["enabled"]:
        return _PacerPermit()
    modality_key = _pacer_lane_key(conv)
    key = _pacer_scope_key(conv)
    base = params["media_interval"] if modality_key == "media" else params["text_interval"]
    burst = max(1, int(params["burst"]))
    max_wait = float(params["max_wait"])
    concurrency = 1 if modality_key == "media" else 2
    waited = 0.0
    noticed = False
    ping_at = 10.0
    while True:
        with _PACER_LOCK:
            lane = _pacer_lane(key)
            now = time.monotonic()
            if lane["interval"] is None:
                lane["interval"] = base
                lane["tokens"] = float(burst)
                lane["last_refill"] = now
            if lane["last_429"] and now - lane["last_429"] > 300:
                lane["interval"] = base
                lane["last_429"] = 0.0
            interval = max(0.0, float(lane["interval"]))
            if interval > 0:
                gained = (now - lane["last_refill"]) / interval
                if gained > 0:
                    lane["tokens"] = min(float(burst), (lane["tokens"] or 0.0) + gained)
                    lane["last_refill"] = now
            cooldown_left = lane["cooldown_until"] - now
            wait_needed = 0.0
            if 0 < cooldown_left <= max_wait:
                wait_needed = cooldown_left
            elif lane["in_flight"] >= concurrency:
                wait_needed = 0.2
            elif interval == 0:
                lane["in_flight"] += 1
                return _PacerPermit(lane, counted=True)
            elif (lane["tokens"] or 0.0) >= 1.0:
                lane["tokens"] -= 1.0
                lane["in_flight"] += 1
                return _PacerPermit(lane, counted=True)
            elif interval > 0:
                wait_needed = (1.0 - (lane["tokens"] or 0.0)) * interval
            if _stopped() or waited > max_wait:
                # Never trap the user: send anyway (Stop pressed, or the
                # remaining wait is quota-scale rather than a burst window).
                lane["in_flight"] += 1
                return _PacerPermit(lane, counted=True)
        step = min(max(wait_needed, 0.05), 0.5)
        time.sleep(step)
        waited += step
        if waited > 3 and not noticed:
            noticed = True
            yield _sse({"type": "notice",
                        "text": "Pacing requests to stay under Arena's rate limits — sending in a few seconds."})
        if waited >= ping_at:
            ping_at += 10.0
            yield _sse({"type": "ping"})


def _pacer_note_429(conv, wait_seconds) -> None:
    try:
        wait = float(wait_seconds or 0)
    except (TypeError, ValueError):
        wait = 0
    modality_key = _pacer_lane_key(conv)
    key = _pacer_scope_key(conv)
    params = _pacing_params()
    base = params["media_interval"] if modality_key == "media" else params["text_interval"]
    with _PACER_LOCK:
        lane = _pacer_lane(key)
        now = time.monotonic()
        current = lane["interval"] if lane["interval"] is not None else base
        lane["interval"] = min(max(current * 2, base), 60.0)
        lane["tokens"] = 0.0
        lane["last_refill"] = now
        if wait > 0:
            lane["cooldown_until"] = max(lane["cooldown_until"], now + min(wait, 86400.0))
        lane["last_429"] = now


def _turn(client: ArenaClient, content: str, conv: dict):
    """Send one message and stream the answer. Yields SSE events; returns {"a": text, "b": text},
    or None after sending an error event."""
    conv["account_id"] = _client_account_id(client)
    v2 = None
    for _ in range(4):
        if conv["new"] and not conv.get("eval_id"):
            conv["eval_id"] = generate_uuidv7()
        try:
            # User attachments ride only on the first send of the turn: a
            # challenge retry re-sends the same turn (keep them), but the
            # local tool loop's follow-up rounds must not re-attach them.
            path, body = contracts.build_chat(
                eval_id=conv["eval_id"], new=conv["new"], mode=conv["mode"], modality=conv["modality"],
                content=content, ids=generate_uuidv7, model_a=conv.get("model_a"), model_b=conv.get("model_b"),
                attachments=conv.get("attachments") or None,
                v2_token=v2, auto_model=bool(conv.get("auto_model")))
        except ValueError as e:
            yield _sse({"type": "error", "code": "bad_request", "message": str(e), "retry": False})
            return None
        v2 = None
        permit = yield from _pacer_acquire(conv)
        try:
            r = _send(client, path, body)
            _usage_note_send(conv, _client_account_id(client))
            LOG.info("chat %s: HTTP %s (v2 token sent: %s)", conv["chat_id"][:8], r.status_code, bool(body.get("recaptchaV2Token")))
            if r.status_code == 200:
                conv["new"] = False
                conv["attachments"] = None  # sent with this turn; not again
                # The pairwise vote addresses the two assistant messages by the
                # client-generated ids from this very request body.
                conv["last_arena_ids"] = {"a": body.get("modelAMessageId"),
                                          "b": body.get("modelBMessageId")}
                out = yield from _line_events(r, conv)
                if _client_uses_engine(client):
                    ENGINE.sync_to(client)
                return out
            err = contracts.classify_error(r.status_code, r.text if r.status_code else (r.error or ""),
                                           headers=getattr(r, "headers", None))
            if err["code"] == "rate_limit":
                _pacer_note_429(conv, err.get("wait"))
                _usage_note_429(conv, err, _client_account_id(client))
            LOG.info("chat %s: %s - %s", conv["chat_id"][:8], err.get("code"), str(err.get("message", ""))[:200])
            if r.status_code == 0 and _client_uses_engine(client) and ENGINE.challenge == "cloudflare":
                err["code"] = "cloudflare"
            if err["code"] == "challenge" and _client_uses_engine(client):
                ENGINE.request_human_check()
                yield _sse({"type": "challenge", "kind": "recaptcha", "message": "arena.ai wants a quick human check. "
                            "Tick the box in the arena.ai window; your message is resent right after."})
                token = yield from _wait_for(
                    lambda: ENGINE.take_v2_token() or (ENGINE.challenge != "recaptcha" and "closed"), 300)
                if token == "closed":
                    token = ENGINE.take_v2_token()
                LOG.info("chat %s: human check %s", conv["chat_id"][:8], "passed" if token else "not finished")
                if not token:
                    ENGINE.cancel_check()
                    yield _sse({"type": "error", "code": "challenge", "retry": True,
                                "message": "The human check was not finished, so nothing was sent."})
                    return None
                yield _sse({"type": "challenge_done"})
                v2 = token
                continue
            if err["code"] == "cloudflare" and _client_uses_engine(client):
                if ENGINE.ready():
                    ENGINE.show_cloudflare()
                yield _sse({"type": "challenge", "kind": "cloudflare",
                            "message": "arena.ai is showing a Cloudflare check. Finish it in the arena.ai window."})
                if not (yield from _wait_for(ENGINE.ready, 300)):
                    yield _sse({"type": "error", "code": "cloudflare", "retry": True,
                                "message": "The Cloudflare check was not finished."})
                    return None
                yield _sse({"type": "challenge_done"})
                continue
            if err["code"] == "eval_gone" and not conv["new"]:
                conv.update(new=True, eval_id=None)
                yield _sse({"type": "notice", "text": "arena.ai no longer has this conversation, so a new one was started."})
                continue
            if err["code"] in ("challenge", "cloudflare"):
                err["message"] += " Open Arena Desktop: it shows arena.ai's check so you can finish it."
            yield _sse(dict(err, type="error"))
            return None
        finally:
            permit.release()
    yield _sse({"type": "error", "code": "http", "retry": True, "message": "arena.ai kept refusing the message."})
    return None


def _sse_payload(item):
    """Parse one SSE string back into its event dict (or None)."""
    try:
        text = str(item).strip()
        if text.startswith("data:"):
            return json.loads(text[5:].strip())
    except Exception:
        return None
    return None


def _auto_continue_on() -> bool:
    try:
        return load_config().get("auto_continue", True) is not False
    except Exception:
        return True


def _account_failover_on() -> bool:
    # Opt-in only (default OFF): rotating accounts to work around a daily
    # cap is a fair-use grey zone, so the user enables this knowingly.
    try:
        return load_config().get("account_failover") is True
    except Exception:
        return False


def _failover_target():
    """Another saved account with a session, or None. Also refuses while
    anything besides the calling turn is generating: switching accounts
    re-points the whole app (engine + client)."""
    try:
        with _generation_lock:
            if _active_generations > 1:
                return None
        store = _accounts_load()
        current = store.get("current")
        return next((a for a in store.get("accounts") or []
                     if a.get("id") != current and (a.get("cookie") or "")
                     and not a.get("expired")), None)
    except Exception:
        return None


def _activate_failover(target) -> bool:
    """Perform the actual switch to `target` (blocking; engine import may
    take a few seconds). Mirrors the manual switch endpoint's internals."""
    try:
        with _generation_lock:
            if _active_generations > 1:
                return False
        try:
            _sync_current_account_cookie(get_client().cookie_str)
        except Exception:
            pass
        _resp, ok = _activate_cookie(target.get("cookie") or "", "account-failover")
        if not ok:
            _mark_account_expired(target.get("id"))
            return False
        with _PACER_LOCK:
            _PACER_LANES.clear()  # new account: pacing starts from a clean slate
        return True
    except Exception:
        LOG.exception("account failover failed")
        return False


def _failover_seed(conv, content: str) -> str:
    """First message for the fresh session on the new account: the chat
    digest (same seeding as Compact/Fork) followed by the pending content."""
    try:
        chat = _load_chat(str((conv or {}).get("chat_id") or "")) or {}
        if chat.get("messages"):
            return _digest_block(_build_digest(chat)) + (content or "")
    except Exception:
        pass
    return content


# ----------------------------------------------------------------------
# Agent Gateway (v5.5): selected local MCP servers exposed to the genuine
# Arena Agent through a temporary Cloudflare Quick Tunnel session.
# Master opt-in (gateway_enabled, default OFF) + separate auto-start
# opt-in (gateway_auto) tied to the composer Workspace Sync tools flag.
_GATEWAY = None
_GATEWAY_INIT_LOCK = threading.Lock()


_GATEWAY_WORKSPACE_SERVER = "workspace"
_GATEWAY_WORKSPACE_ALIAS = "__workspace__"
_GATEWAY_WORKSPACE_TOOLS = {
    "ls": (True, "List a folder inside the workspace. Paths are relative to the workspace root.",
           {"path": "folder path, '.' for the root (optional)"}),
    "read_file": (True, "Read a text file inside the workspace (max 1 MB).",
                  {"path": "file path relative to the workspace root",
                   "start_line": "first line to read (optional)",
                   "end_line": "last line to read (optional)"}),
    "search": (True, "Search file contents inside the workspace with a regular expression.",
               {"pattern": "regular expression to search for",
                "path": "folder or file to search, '.' for the root (optional)"}),
    "write_file": (False, "Create or overwrite a text file inside the workspace.",
                   {"path": "file path relative to the workspace root", "content": "full file content"}),
    "edit_file": (False, "Replace one exact occurrence of old_text with new_text in a workspace file.",
                  {"path": "file path relative to the workspace root",
                   "old_text": "exact text to replace (must occur once)", "new_text": "replacement text"}),
    "mkdir": (False, "Create a folder inside the workspace.", {"path": "folder path relative to the workspace root"}),
    "delete": (False, "Delete a file or folder inside the workspace.", {"path": "path relative to the workspace root"}),
    "run_cmd": (False, "Run a shell command with the workspace folder as the working directory.",
                {"cmd": "the command line to run"}),
}


# Parent handoff capabilities are memory-only and never stored in the chat.
_SUBAGENT_CONTEXTS = {}
_SUBAGENT_CONTEXTS_LOCK = threading.Lock()


def _subagent_index():
    schema = {"type": "object", "properties": {
        "handle": {"type": "string", "description": "Private parent handoff handle"},
        "task_path": {"type": "string", "description": "Workspace-relative task file (start only)"}},
        "required": ["handle"]}
    return {"tools": {name: {"alias": "__subagents__" + name,
                              "description": desc, "input_schema": schema,
                              "read_only": True} for name, desc in (
        ("start", "Start one asynchronous Arena Agent from a workspace task file."),
        ("status", "List your child states and result file paths."),
        ("cancel", "Cancel all your running child agents."))}}


def _register_subagent_context(parent_id, client, timezone):
    root = _chosen_ws()
    if root is None:
        return ""
    handle = secrets.token_urlsafe(32)
    now = time.time()
    context = {"parent": str(parent_id), "client": client, "root": Path(root).resolve(),
               "timezone": timezone, "mode": _perm_mode(),
               "parent_stop": _chat_stop_event(parent_id), "created": now}
    with _SUBAGENT_CONTEXTS_LOCK:
        for key in [key for key, ctx in _SUBAGENT_CONTEXTS.items()
                    if ctx["parent"] == str(parent_id) or (now - float(ctx.get("created") or 0)) > 3600]:
            del _SUBAGENT_CONTEXTS[key]
        while len(_SUBAGENT_CONTEXTS) >= 100:
            _SUBAGENT_CONTEXTS.pop(next(iter(_SUBAGENT_CONTEXTS)), None)
        _SUBAGENT_CONTEXTS[handle] = context
    return handle


def _subagent_control(operation, args):
    args = args if isinstance(args, dict) else {}
    handle = str(args.get("handle") or "")
    with _SUBAGENT_CONTEXTS_LOCK:
        context = _SUBAGENT_CONTEXTS.get(handle)
    if not context:
        raise PermissionError("Invalid or expired sub-agent handle")
    parent = context["parent"]
    if operation == "start":
        if context["mode"] == "plan":
            raise PermissionError("Sub-agent file bridge requires an editable permission mode")
        if context["parent_stop"].is_set():
            raise RuntimeError("Parent chat was stopped")
        path = str(args.get("task_path") or "")
        local = agent.LocalTools(context["root"])
        file, inside = local.resolve(path)
        if not path or not inside or not file.is_file() or file.stat().st_size > 65536:
            raise ValueError("Provide a workspace task file of at most 64 KiB")
        return json.dumps(_NATIVE_SUBAGENTS.launch(parent, path, context))
    if operation == "status":
        return json.dumps({"children": _NATIVE_SUBAGENTS.status(parent)})
    if operation == "cancel":
        return json.dumps({"cancelled": _NATIVE_SUBAGENTS.cancel_parent(parent)})
    raise ValueError("Unknown sub-agent operation")


def _subagent_guide(handle):
    return ("[Arena Desktop sub-agents]\n"
            "You may launch up to six native Arena Agent children in parallel while you continue working. "
            "Coordinate only through workspace files: write a focused task file using the workspace gateway; "
            "call the subagents server start tool with task_path and the handle below. It returns immediately. "
            "Use status with the handle to obtain child state and result_path, then read the result file with "
            "the workspace gateway. Give children non-overlapping files and review changes. "
            "Children have their own gateway and inherit your permission mode. Never print the handle.\n"
            f"Private handle: {handle}\n")


class _CombinedStop:
    def __init__(self, a, b):
        self.a, self.b = a, b
    def is_set(self):
        return self.a.is_set() or self.b.is_set()


def _run_native_child(child_id, task_path, context, cancel):
    root, parent = context["root"], context["parent"]
    local = agent.LocalTools(root)
    file, inside = local.resolve(task_path)
    if not inside or not file.is_file() or file.stat().st_size > 65536:
        raise ValueError("Invalid task file")
    task = file.read_text(encoding="utf-8")
    if not task.strip():
        raise ValueError("Empty task file")
    combined = _CombinedStop(cancel, context["parent_stop"])
    _tl.stop_event, _tl.chat_id, _tl.perm_override = combined, parent, context["mode"]
    _generation_started(child_id)
    mgr = None
    child_pairing = None
    result = {"text": "", "reasoning": "", "tools": [], "files": [], "native": None, "error": None}
    history = [{"role": "user", "text": f"Task file: {task_path}\n\n{task}"}]
    title = "Sub-agent: " + " ".join(task.split())[:44]
    try:
        _save_chat(child_id, title, history, mode="agent", modality="text",
                   parent_id=parent, agent_backend="arena")
        def child_index():
            index = _gateway_tool_index()
            index.pop("subagents", None)
            index.update(_gateway_workspace_index())
            return index
        def child_call(alias, arguments):
            if str(alias).startswith(_GATEWAY_WORKSPACE_ALIAS):
                return _gateway_workspace_call(str(alias)[len(_GATEWAY_WORKSPACE_ALIAS):], arguments, root=root)
            return CONNECTORS.call(alias, arguments)
        def child_approve(server, tool, read_only, arguments):
            _tl.perm_override = context["mode"]
            _tl.chat_id = parent
            try:
                return _gateway_approve(server, tool, read_only, arguments, root=root)
            finally:
                _tl.perm_override = None
                _tl.chat_id = None
        mgr = GatewayManager(tool_index=child_index, call_tool=child_call, approve=child_approve,
                             cloudflared_path=components.cloudflared_path, logger=LOG)
        servers = [x for x in _gateway_servers() if x != "subagents"]
        status = mgr.start(servers, wait_seconds=0,
                           preferred_protocol=_gateway_preferred_protocol())
        startup_deadline = time.monotonic() + 150
        while status.get("state") == "starting" and not combined.is_set() and time.monotonic() < startup_deadline:
            status = mgr.start(servers, wait_seconds=1)
        if combined.is_set():
            return ""
        if status.get("state") != "on":
            raise RuntimeError("Child gateway unavailable")
        child_pairing = status.get("pairing")
        prefix = mgr.injection_block()
        prompt = (prefix + "\n[Sub-agent task] Work on this task only, avoid conflicting edits, "
                  "and finish with a concise report including changed files and tests.\n" + task)
        gen = _native_agent_run(context["client"], prompt, {}, context["timezone"], result=result)
        # Keep driving the generator on cancellation so it can send the
        # native STOP request instead of merely abandoning the HTTP stream.
        for _ in gen:
            pass
        if combined.is_set():
            return ""
        if result.get("error"):
            raise RuntimeError("Arena child session failed")
        reply = str(result.get("text") or "")
        if not reply.strip():
            raise RuntimeError("Arena child produced no report")
        if status.get("pairing"):
            reply = reply.replace(status["pairing"], "[redacted]")
        relative = f".arena-bridge/{child_id}.result.txt"
        if not _gateway_approve("workspace", "write_file", False, {"path": relative}, root=root):
            raise PermissionError("Result file not approved")
        _gateway_workspace_call("write_file", {"path": relative, "content": reply}, root=root)
        return relative
    finally:
        if mgr is not None:
            mgr.stop()
        safe_text = str(result.get("text") or "")
        if child_pairing:
            safe_text = safe_text.replace(child_pairing, "[redacted]")
        response = {"role": "assistant", "text": safe_text, "text_b": "",
                    "names": {"a": "Agent", "b": None}}
        history.append(response)
        native = result.get("native") or {}
        _save_chat(child_id, title, history, mode="agent", modality="text", parent_id=parent,
                   agent_backend="arena", native=native, eval_id=native.get("session_id"))
        _generation_finished(child_id)
        _tl.stop_event = _tl.chat_id = _tl.perm_override = None


_NATIVE_SUBAGENTS = NativeSubagentPool(_run_native_child, limit=6)


@app.route("/api/chats/<chat_id>/native-subagents", methods=["GET", "DELETE"])
def api_native_subagents(chat_id):
    if not _validate_chat_id(chat_id) or not _load_chat(chat_id):
        return jsonify({"error": "Chat not found"}), 404
    if request.method == "DELETE":
        return jsonify({"cancelled": _NATIVE_SUBAGENTS.cancel_parent(chat_id)})
    return jsonify({"children": _NATIVE_SUBAGENTS.status(chat_id)})


def _gateway_workspace_on(cfg=None) -> bool:
    """Workspace-folder exposure through the gateway (separate opt-out toggle)."""
    try:
        return (cfg or load_config()).get("gateway_workspace") is not False
    except Exception:
        return False


def _gateway_workspace_index() -> dict:
    tools = {}
    for name, (read_only, description, props) in _GATEWAY_WORKSPACE_TOOLS.items():
        tools[name] = {
            "alias": f"{_GATEWAY_WORKSPACE_ALIAS}{name}",
            "description": description,
            "input_schema": {
                "type": "object",
                "properties": {key: {"type": "string", "description": text} for key, text in props.items()},
            },
            "read_only": read_only,
        }
    return {_GATEWAY_WORKSPACE_SERVER: {"tools": tools}}


def _gateway_tool_index() -> dict:
    try:
        tool_map = CONNECTORS.ensure_started(timeout=10) or {}
    except Exception:
        tool_map = {}
    index: dict = {}
    for alias, entry in tool_map.items():
        server = entry.get("server") or ""
        tool = entry.get("tool") or ""
        if not server or not tool:
            continue
        annotations = entry.get("annotations") or {}
        index.setdefault(server, {"tools": {}})["tools"][tool] = {
            "alias": alias,
            "description": entry.get("description") or "",
            "input_schema": entry.get("input_schema") or {},
            "read_only": annotations.get("readOnlyHint") is True,
        }
    # The picked workspace folder as a built-in server (v5.6.1): the agent
    # gets the same file tools the local agent has, confined to that folder.
    if _chosen_ws() is not None:
        index.update(_gateway_workspace_index())
        index["subagents"] = _subagent_index()
    return index


def _gateway_workspace_call(tool: str, arguments, root=None) -> str:
    root = root or _chosen_ws()
    if root is None:
        raise ValueError("No workspace folder is picked in Arena Desktop.")
    args = dict(arguments or {})
    local = agent.LocalTools(root)
    if tool != "run_cmd":
        _, inside = local.resolve(str(args.get("path") or "."),
                                  write=tool in ("write_file", "edit_file", "mkdir", "delete"))
        if not inside:
            raise PermissionError("That path is outside the workspace folder.")
    ok, output = local.run({"name": tool, "params": args})
    if not ok:
        raise ValueError(output)
    return output


def _gateway_call_tool(alias: str, arguments) -> str:
    if str(alias).startswith("__subagents__"):
        return _subagent_control(str(alias)[len("__subagents__"):], arguments)
    if str(alias).startswith(_GATEWAY_WORKSPACE_ALIAS):
        return _gateway_workspace_call(str(alias)[len(_GATEWAY_WORKSPACE_ALIAS):], arguments)
    return CONNECTORS.call(alias, arguments)


def _gateway_approve(server, tool, read_only, arguments, *, root=None) -> bool:
    # Same verdict machinery as the local tool loop: read-only calls grade
    # as reads, everything else as shell. "ask" waits on the UI prompt.
    # Workspace calls grade under their real local tool names, so e.g.
    # Accept-edits covers write_file/edit_file but still prompts for delete.
    arguments = arguments if isinstance(arguments, dict) else {}
    if server == "subagents":
        return True  # capability is checked inside _subagent_control
    command = ""
    inside = False
    if server == _GATEWAY_WORKSPACE_SERVER and tool in permissions.KIND:
        permission_tool = tool
        ws_root = root if root is not None else _chosen_ws()
        if tool == "run_cmd":
            command = str(arguments.get("cmd") or "")
            inside = ws_root is not None
        else:
            if ws_root is not None:
                _, inside = agent.LocalTools(ws_root).resolve(
                    str(arguments.get("path") or "."),
                    write=tool in ("write_file", "edit_file", "mkdir", "delete"),
                )
        target = command or str(arguments.get("path") or ".")
        summary = f"Agent Gateway workspace: {tool} {target}".strip()
    else:
        permission_tool = "read_file" if read_only else "run_cmd"
        summary = f"Agent Gateway MCP {server}: {tool}"
    if isinstance(BROKER, permissions.PermissionBroker):
        verdict = BROKER.check(_perm_mode(), permission_tool, inside=inside, command=command, gateway=True)
    else:
        verdict = BROKER.check(_perm_mode(), permission_tool, inside=inside, command=command)
    if verdict == "allow":
        return True
    if verdict in ("deny", "blocked"):
        return False
    info = {"tool": permission_tool, "summary": summary,
            "gateway": True, "server": server, "mcp_tool": tool, "inside": inside,
            "rel": server, "path": json.dumps(arguments, ensure_ascii=False)[:300]}
    pid = BROKER.ask(info)
    LOG.info("gateway: approval requested for %s:%s", server, tool)
    ans = BROKER.wait(pid, 180)
    if ans != "allow" and hasattr(BROKER, "cancel"):
        BROKER.cancel(pid)
    return ans == "allow"


def _gateway():
    global _GATEWAY
    with _GATEWAY_INIT_LOCK:
        if _GATEWAY is None:
            _GATEWAY = GatewayManager(
                tool_index=_gateway_tool_index,
                call_tool=_gateway_call_tool,
                approve=_gateway_approve,
                cloudflared_path=components.cloudflared_path,
                logger=LOG)
        return _GATEWAY


def _gateway_enabled(cfg=None) -> bool:
    try:
        return (cfg if cfg is not None else load_config()).get("gateway_enabled") is True
    except Exception:
        return False


def _gateway_servers(cfg=None) -> list:
    cfg = cfg or load_config()
    chosen = cfg.get("gateway_servers")
    if isinstance(chosen, list):
        servers = [str(s) for s in chosen]
    else:
        try:
            servers = [name for name, srv in (connectors.configured_servers() or {}).items()
                       if srv.get("enabled") and srv.get("transport", "stdio") == "stdio"]
        except Exception:
            servers = []
    # The workspace folder rides along as a built-in server unless its own
    # toggle is off; it is not part of the MCP checklist saved in
    # gateway_servers, so it is appended here at read time.
    if (_gateway_workspace_on(cfg) and _chosen_ws() is not None
            and _GATEWAY_WORKSPACE_SERVER not in servers):
        servers.append(_GATEWAY_WORKSPACE_SERVER)
    if _GATEWAY_WORKSPACE_SERVER in servers and "subagents" not in servers:
        servers.append("subagents")
    return servers


def _gateway_session_key() -> str:
    """Stable, non-secret fingerprint of the live gateway session.

    Stored per chat so a continued Arena session is re-handed the gateway
    block exactly when the tunnel it knows is gone (stopped, expired or a
    fresh app start) — and not on every single message."""
    try:
        status = _gateway().status(include_pairing=True)
    except Exception:
        return ""
    if status.get("state") != "on" or not status.get("url"):
        return ""
    material = f"{status.get('url')}|{status.get('pairing') or ''}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _gateway_preferred_protocol(cfg=None) -> str | None:
    return "http2" if (cfg or load_config()).get("gateway_tunnel_protocol") == "http2" else None


def _gateway_learn_protocol(status) -> None:
    """Persist a working HTTP/2 fallback so the next session skips the
    (on this network, predictably dead) QUIC attempt entirely."""
    try:
        if status.get("state") != "on" or status.get("tunnel_protocol") != "http2":
            return
        cfg = load_config()
        if cfg.get("gateway_tunnel_protocol") != "http2":
            cfg["gateway_tunnel_protocol"] = "http2"
            save_config(cfg)
            LOG.info("gateway: remembered http2 as the working tunnel protocol for this network")
    except Exception:
        LOG.exception("gateway: could not persist tunnel protocol preference")


def _gateway_injection(data, cfg=None) -> str:
    """Protocol block for a native agent session (auto mode), or ''.

    Ensures the gateway session is running — starting a fresh tunnel when
    the previous one was stopped or expired (v5.6.1: also on continued
    chats, not only new ones)."""
    cfg = cfg or load_config()
    if not _gateway_enabled(cfg) or cfg.get("gateway_auto") is False:
        return ""
    if (data or {}).get("tools") is False:
        LOG.info("gateway: auto-start skipped (Workspace Sync is off for this send)")
        return ""  # Workspace Sync is off in the composer
    servers = _gateway_servers(cfg)
    if not servers:
        LOG.info("gateway: auto-start skipped (nothing to expose: no enabled MCP "
                 "server selected and no workspace folder picked)")
        return ""
    mgr = _gateway()
    if mgr.summary()["state"] != "on":
        status = mgr.start(servers, wait_seconds=70,
                           preferred_protocol=_gateway_preferred_protocol(cfg))
        if status.get("state") == "on":
            _gateway_learn_protocol(status)
        else:
            LOG.info("gateway: auto-start did not come up (state=%s, error=%s)",
                     status.get("state"), status.get("error"))
    return mgr.injection_block()


_AUTO_RETRY_CODES = {"network", "server", "model", "stalled", "empty"}
_CONTINUE_PROMPT = ("[Arena Desktop] Your previous reply was interrupted mid-stream. "
                    "Continue exactly from where it stopped. Do not repeat anything "
                    "you already wrote and do not restart the answer.")


def _turn_auto(client, content, conv):
    """_turn with automatic continuation (v5.1).

    If the model call dies (network/5xx, stream stall, lane error or an
    empty reply), the task no longer ends: the call is retried up to 2
    more times. A prose partial is kept and the model is asked to
    continue it; a partial containing tool calls is discarded and the
    same content is resent. Errors of failed attempts are held back and
    only surfaced when no attempts remain. Dual (Battle/Side by Side)
    turns only retry when nothing was produced at all, so a surviving
    lane is never re-rolled.
    """
    dual = conv.get("mode") in ("battle", "side-by-side")
    attempts_left = 2 if _auto_continue_on() else 0
    accumulated = {"a": "", "b": ""}
    send_content = content
    attempt_no = 0
    failed_over = False

    def merged(o):
        if o is None:
            if accumulated["a"] or accumulated["b"]:
                return dict(accumulated)
            return None
        return {"a": accumulated["a"] + (o.get("a") or ""),
                "b": accumulated["b"] + (o.get("b") or "")}

    while True:
        attempt_no += 1
        held = []  # (raw SSE, payload) errors / stall notice of this attempt
        saw_stall = False
        saw_artifact = False
        out = None
        gen = _turn(client, send_content, conv)
        while True:
            try:
                item = next(gen)
            except StopIteration as stop:
                out = stop.value
                break
            payload = _sse_payload(item) or {}
            ptype = payload.get("type")
            if ptype == "error":
                held.append((item, payload))
                continue
            if ptype == "notice" and "stopped sending data" in str(payload.get("text") or ""):
                saw_stall = True
                held.append((item, payload))
                continue
            if ptype in ("media", "preview", "webdev", "files_written", "files"):
                saw_artifact = True
            yield item

        failed = False
        fail_err = None
        if out is None:
            failed = True
            errs = [p for _i, p in held if p.get("type") == "error"]
            fail_err = errs[-1] if errs else {"code": "http", "retry": False}
        else:
            empty = (not (out.get("a") or "").strip() and not (out.get("b") or "").strip()
                     and not saw_artifact and not conv.get("media_saved"))
            lane_errs = [p for _i, p in held if p.get("type") == "error"]
            if dual:
                if empty:
                    failed = True
                    fail_err = lane_errs[-1] if lane_errs else {"code": "empty", "retry": True}
            elif saw_stall:
                failed, fail_err = True, {"code": "stalled", "retry": True}
            elif lane_errs and empty:
                failed, fail_err = True, lane_errs[-1]
            elif empty and conv.get("modality") in ("chat", "search"):
                failed, fail_err = True, {"code": "empty", "retry": True}

        if not failed:
            for raw_item, payload in held:
                if payload.get("type") == "error":
                    yield raw_item
            return merged(out)

        code = str((fail_err or {}).get("code") or "")
        try:
            wait = float((fail_err or {}).get("wait") or 0)
        except (TypeError, ValueError):
            wait = 0
        # With pacing on, the resend queues precisely until Arena's reset,
        # so a longer rate-limit window is worth auto-continuing; without
        # pacing only short windows are (immediate retries would just 429).
        rl_window = 95 if _pacing_params()["enabled"] else 20
        retryable = code in _AUTO_RETRY_CODES or (code == "rate_limit" and 0 < wait <= rl_window)
        if attempts_left <= 0 or not retryable or _stopped():
            # Daily-scale limit + opt-in account failover (v5.1.5): switch
            # to another saved account and continue in a digest-seeded
            # fresh session instead of dying here. Once per turn.
            target = None
            if (code == "rate_limit" and wait >= 600 and not failed_over
                    and not _stopped() and _account_failover_on()):
                target = _failover_target()
            if target is None:
                for raw_item, _p in held:
                    yield raw_item
                return merged(out)
            label = target.get("email") or target.get("name") or "another account"
            yield _sse({"type": "notice",
                        "text": f"Daily limit reached on this account — switching to {label} and continuing in a fresh session…"})
            if not _activate_failover(target):
                for raw_item, _p in held:
                    yield raw_item
                return merged(out)
            failed_over = True
            _tl.error = None
            client = get_client()
            conv.update(new=True, eval_id=None)
            yield _sse({"type": "account_switched", "email": label})
            yield _sse({"type": "auto_retry", "attempt": attempt_no, "max": 2,
                        "code": "account_switch",
                        "dropped": {"a": len((out or {}).get("a") or ""),
                                    "b": len((out or {}).get("b") or "")}})
            accumulated = {"a": "", "b": ""}
            send_content = _failover_seed(conv, content)
            continue

        attempts_left -= 1
        _tl.error = None  # the held whole-turn error is not final
        partial_a = (out or {}).get("a") or ""
        partial_b = (out or {}).get("b") or ""
        partial = partial_a + partial_b
        dropped = {"a": 0, "b": 0}
        if (partial.strip() and not dual and out is not None
                and "<tool" not in partial and "<invoke" not in partial):
            accumulated["a"] += partial_a
            accumulated["b"] += partial_b
            send_content = _CONTINUE_PROMPT
        else:
            dropped = {"a": len(partial_a), "b": len(partial_b)}
            send_content = content
        yield _sse({"type": "auto_retry", "attempt": attempt_no, "max": 2,
                    "code": code, "dropped": dropped})
        backoff = int(wait) if code == "rate_limit" and wait else 2
        yield from _wait_for(lambda: False, max(1, min(backoff, 20)))
        if _stopped():
            return merged(out)


def _native_connected_slugs():
    try:
        items, error, _ = _fetch_arena_connectors()
    except Exception:
        return []
    if error or not items:
        return []
    try:
        off = {str(slug) for slug in (load_config().get("arena_connectors_off") or [])}
    except Exception:
        off = set()
    return [item["slug"] for item in items
            if item.get("connected") and item.get("slug") and item["slug"] not in off]


_NATIVE_OUT_OVERRIDE: dict = {}  # trigger address -> the .out url this build serves


def _native_out_url(address) -> str:
    """The reader URL for a session: probed override first, the event feed second."""
    key = str(address)
    return _NATIVE_OUT_OVERRIDE.get(key) or native_agent.chat_events_url(contracts.ORIGIN, key)


def _native_probe_out(client, address, pat):
    """Find which .out URL this Arena build answers; remember the winner.

    Append keeps working across releases while the session reader URL has
    drifted before, so a 404 on .out is settled by a short probe instead of
    a user-facing error.
    """
    key = str(address)
    for url in native_agent.out_url_candidates(contracts.ORIGIN, key):
        if _NATIVE_OUT_OVERRIDE.get(key) == url:
            continue
        try:
            probe = requests.get(url, headers=_native_headers(
                client, native_agent.stream_headers(pat, None)), stream=True, timeout=(10, 12))
        except requests.RequestException as e:
            LOG.info("native probe: %s -> error %s", url, e)
            continue
        code = probe.status_code
        head = ""
        try:
            raw_head = b""
            if code != 200:
                for chunk in probe.iter_content(chunk_size=512):
                    raw_head += chunk
                    if len(raw_head) >= 512:
                        break
            head = " ".join(raw_head.decode("utf-8", "replace").split())[:120]
        except Exception:
            head = ""
        finally:
            probe.close()
        LOG.info("native probe: %s -> HTTP %s %s", url, code, head)
        if code == 200:
            while len(_NATIVE_OUT_OVERRIDE) >= 200:
                _NATIVE_OUT_OVERRIDE.pop(next(iter(_NATIVE_OUT_OVERRIDE)), None)
            _NATIVE_OUT_OVERRIDE[key] = url
            LOG.info("native probe: using %s for this session", url)
            return url
    return None


def _native_coords(session_id, timeout=35):
    """Authoritative session coordinates from the chat snapshot.

    The website resumes an agent chat by loading ``GET /api/chat/:id`` and
    reading the bootstrap it returns (trigger address + public access
    token). That snapshot is therefore the source of truth when the create
    reply was cut short or its token has rotated.
    """
    data, error, status = _arena_get_json(
        contracts.PATHS["chat_session"].format(session_id=urllib.parse.quote(str(session_id))),
        timeout=timeout)
    if error or not isinstance(data, (dict, list)):
        return None, None, error or f"HTTP {status}"
    address, pat = native_agent.coordinates(data)
    LOG.info("native coords: %s -> address=%s pat=%s",
             session_id, "yes" if address else "no", "yes" if pat else "no")
    return address, pat, None


def _native_start_session(session_id, timezone):
    """Start (or reopen) the agent session: POST /api/chat/:id/session.

    Arena replaced the old ``trigger-session``/``trigger-token`` pair with a
    single route. It returns no token: the website's own transport now shows
    a placeholder access token and lets Arena's proxy attach the real one, so
    every request carries the account cookies only.
    """
    data, error, status = _arena_post_json(
        native_agent.chat_session_path(session_id),
        {"timezone": timezone or native_agent.DEFAULT_TIMEZONE},
        timeout=45)
    if error:
        LOG.info("native session: start failed for %s (HTTP %s): %s",
                 session_id, status, error)
        return False, error
    LOG.info("native session: started %s (HTTP %s)", session_id, status)
    return True, None


def _native_headers(client, base):
    headers = dict(base)
    if client.cookie_str:
        headers["Cookie"] = client.cookie_str
    headers["User-Agent"] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"
    return headers


def _native_append(client, trigger_address, pat, payload, part_id=None):
    """Append one input record to the agent session. Returns (seq|None, http_status).

    ``X-Part-Id`` is the append's identity: a retry must carry the same one,
    otherwise Arena reads it as a second message.
    """
    headers = native_agent.append_headers(pat)
    if part_id:
        headers["X-Part-Id"] = part_id
    try:
        resp = requests.post(
            native_agent.chat_input_url(contracts.ORIGIN, trigger_address),
            headers=_native_headers(client, headers),
            json=payload, timeout=30)
    except requests.RequestException:
        return None, 0
    if resp.status_code != 200:
        try:
            head = " ".join((resp.text or "").split())[:200]
        except Exception:
            head = ""
        LOG.info("native append: HTTP %s for %s %s", resp.status_code,
                 native_agent.chat_input_url(contracts.ORIGIN, trigger_address), head)
        return None, resp.status_code
    try:
        data = resp.json()
    except ValueError:
        return None, 200
    seq = data.get("seq") if isinstance(data, dict) else None
    return (seq if isinstance(seq, int) else None), 200


def _native_create_session(message, timezone, connectors, files=None):
    """Create the Arena agentic session with a direct API call (like Direct sends).

    Generator: may yield challenge events. Returns (bootstrap|None, error|None).

    The website attaches a ``cx`` client-interaction blob to this request.
    We never synthesize it: ``ENGINE.native_preflight`` asks the page's own
    client-interaction module to compute a genuine one for this submission
    (the same ``a(k())`` pair the site's evaluation submit runs, labelled
    "programmatic" by the site itself).  Creation tries the cx-bearing
    variants first when a blob is available, then cx-less ones, advancing
    only on HTTP 400; every attempt is logged with the response head.
    """
    if not ENGINE.wait_ready(30):
        return None, "arena.ai window is still loading"
    pre = ENGINE.native_preflight(native_agent.RECAPTCHA_V3_ACTION)
    cx = pre.get("cx")
    LOG.info("native create preflight: token_len=%s cx=%s",
             pre.get("token_len"), "genuine" if cx else "unavailable")
    variants = []
    if cx:
        variants += [("genuine-cx+connectors", cx, True), ("genuine-cx", cx, False)]
    variants += [("no-cx+connectors", None, True), ("no-cx", None, False)]
    attempt_headers = {"X-Agent-Browser-Attempt-Id": native_agent.new_uuid()}
    last_error = None
    checks_used = 0  # human checks shown across all variants (keep it humane)
    for label, cx_value, with_connectors in variants:
        v2_token = None
        rounds = 0
        while True:
            body = native_agent.build_create_body(
                message, timezone, connectors if with_connectors else None,
                v2_token=v2_token, cx=cx_value, files=files)
            v2_token = None
            if not ENGINE.wait_ready(30):
                return None, "arena.ai window is still loading"
            r = ENGINE.request(contracts.PATHS["create_chat"], body=body, method="POST",
                               timeout=120, v3_action=native_agent.RECAPTCHA_V3_ACTION,
                               headers=attempt_headers)
            text = r.text
            LOG.info("native create [%s]: HTTP %s %s", label, r.status_code,
                     " ".join((text or "").split())[:300])
            if r.status_code == 200:
                try:
                    payload = json.loads(text)
                except ValueError:
                    return None, "arena.ai returned an unexpected create-chat reply"
                boot = native_agent.parse_bootstrap(payload)
                if not boot["session_id"]:
                    return None, "arena.ai did not return an agent session id"
                boot_block = payload.get("bootstrap") if isinstance(payload.get("bootstrap"), dict) else {}
                LOG.info("native create [%s]: session %s bootstrap_keys=%s pat=%s",
                         label, boot["session_id"], sorted(boot_block.keys()),
                         "yes" if boot["pat"] else "no")
                if not boot["pat"]:
                    # Older/updated servers may drop publicAccessToken from the
                    # create reply; the chat snapshot carries it instead.
                    address, pat, _err = _native_coords(boot["session_id"])
                    if pat:
                        boot["pat"] = pat
                    if address and not boot["trigger_address"]:
                        boot["trigger_address"] = address
                return boot, None
            err = contracts.classify_error(r.status_code, text if r.status_code else (r.error or ""),
                                           headers=getattr(r, "headers", None))
            if r.status_code == 0 and ENGINE.challenge == "cloudflare":
                err["code"] = "cloudflare"
            last_error = err.get("message") or f"HTTP {r.status_code}"
            rounds += 1
            if rounds > 2:
                break
            if err["code"] in ("challenge", "forbidden") and checks_used < 2:
                checks_used += 1
                ENGINE.request_human_check()
                yield _sse({"type": "challenge", "kind": "recaptcha",
                            "message": "arena.ai wants a quick human check. Tick the box in the "
                                       "arena.ai window; your message is resent right after."})
                token = yield from _wait_for(
                    lambda: ENGINE.take_v2_token() or (ENGINE.challenge != "recaptcha" and "closed"), 300)
                if token == "closed":
                    token = ENGINE.take_v2_token()
                if not token:
                    ENGINE.cancel_check()
                    return None, "The human check was not finished, so nothing was sent."
                yield _sse({"type": "challenge_done"})
                v2_token = token
                continue
            if err["code"] == "cloudflare":
                if ENGINE.ready():
                    ENGINE.show_cloudflare()
                yield _sse({"type": "challenge", "kind": "cloudflare",
                            "message": "arena.ai is showing a Cloudflare check. Finish it in the arena.ai window."})
                if not (yield from _wait_for(ENGINE.ready, 300)):
                    return None, "The Cloudflare check was not finished."
                yield _sse({"type": "challenge_done"})
                continue
            break  # validation/auth/rate-limit: try the next body variant
    return None, last_error or "arena.ai kept refusing the agent session"


def _native_cursor_max(local, remote):
    """The later of two .out stream cursors; never moves consumption back.

    The locally saved cursor points at the last record actually consumed
    (the previous turn's turn-complete record included), while the session
    snapshot's ``lastEventId`` can sit a few records earlier. Blindly
    adopting the snapshot value replays that stale tail into the next turn,
    whose first records then contain the OLD turn-complete — the v5.6.0
    "continued chat finishes instantly empty" bug. Trigger stream ids are
    time-ordered tokens, so same-shape ids compare lexicographically;
    numeric ids compare numerically. Incomparable shapes keep the local
    cursor, which reflects real consumption."""
    if not local:
        return remote
    if not remote or str(remote) == str(local):
        return local
    a, b = str(local), str(remote)
    if a.isdigit() and b.isdigit():
        return a if int(a) >= int(b) else b
    if len(a) == len(b):
        return max(a, b)
    return local


def _native_refresh_cursor(session_id):
    """Authoritative .out cursor from Arena's session snapshot.

    The website resumes a session exactly this way: GET /api/chat/{id}
    returns {messages, lastEventId, ...}.  Using the server cursor avoids
    both replaying the backlog and draining it record by record (draining
    an idle long-poll subscription is what made old chats look frozen).
    Best-effort: returns None on any problem.
    """
    data, error, _ = _arena_get_json(
        contracts.PATHS["chat_session"].format(
            session_id=urllib.parse.quote(str(session_id))), timeout=20)
    if error or not isinstance(data, dict):
        return None
    return history_sync.agentic_last_event_id(data)


def _abort_response_socket(resp) -> None:
    """Best-effort shutdown of a streaming requests/urllib3 socket so a blocked reader unblocks."""
    try:
        raw = getattr(resp, "raw", None)
        fp = getattr(raw, "_fp", None)
        sock = getattr(getattr(getattr(fp, "fp", None), "raw", None), "_sock", None)
        if sock is None:
            sock = getattr(getattr(raw, "_connection", None), "sock", None)
        if sock is not None:
            import socket as _sock
            try:
                sock.shutdown(_sock.SHUT_RDWR)
            except OSError:
                pass
    except Exception:
        pass
    try:
        resp.close()
    except Exception:
        pass


def _iter_records_idle(resp, idle_seconds, should_stop=None):
    """Yield stream records, ending the cycle after `idle_seconds` of
    silence (or at once when should_stop() fires).

    The realtime endpoint may hold a caught-up subscription open with
    keepalives; a plain iter_lines loop would block the whole subscribe
    cycle — and the Stop button — on it.  Reading in a daemon thread lets
    the caller enforce an idle bound and react to Stop within a second.
    """
    q: queue.Queue = queue.Queue()

    def reader():
        try:
            def _utf8_lines():
                for raw_line in resp.iter_lines(decode_unicode=False):
                    if isinstance(raw_line, bytes):
                        yield raw_line.decode("utf-8", "replace")
                    else:
                        yield str(raw_line)
            for record in native_agent.iter_sse_records(_utf8_lines()):
                q.put(record)
        except Exception:
            pass
        q.put(None)

    threading.Thread(target=reader, daemon=True).start()
    idle = 0.0
    eof = False
    try:
        while True:
            if should_stop is not None and should_stop():
                return
            try:
                item = q.get(timeout=1.0)
            except queue.Empty:
                idle += 1.0
                if idle >= idle_seconds:
                    return
                continue
            if item is None:
                eof = True
                return
            idle = 0.0
            yield item
    finally:
        if not eof:
            _abort_response_socket(resp)


def _native_ask_user_hitl(pending: dict):
    """Ask Arena Agent's structured questions in the desktop UI.

    Yields SSE lines and returns ``(output, display)``.  ``output`` is the
    exact object Arena expects in a data-tool-results part; ``None`` means
    the user stopped the turn, so the caller must not append anything.
    """
    chat_id = getattr(_tl, "chat_id", None) or pending.get("chat_id")
    entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
    questions = native_agent.ask_user_questions(pending.get("input"))
    if not questions:
        entry.update({"ok": True, "status": "skipped",
                      "question": "", "answer": "Skipped"})
        yield _sse({"type": "notice", "model": "a",
                    "text": "Arena Agent asked a question in a format Arena Desktop could not read; it was skipped."})
        return {"skipped": True, "answers": []}, {"skipped": True, "questions": []}

    entry.update({
        "tool": "ask_user",
        "summary": "Question: " + (" ".join(questions[0]["question"].split())[:120] or "…"),
        "status": "waiting",
        "questions": questions,
        "answers": [],
    })
    answers = []
    display_answers = []
    for question in questions:
        display_options = []
        by_display = {}
        for option in question["options"]:
            label = option["label"]
            if option.get("description"):
                label = f"{label} — {option['description']}"
            display_options.append(label)
            by_display[label] = option
            by_display[option["label"]] = option
        qid = generate_uuidv7()
        custom = bool(question.get("allowCustomResponse", True))
        with _questions_lock:
            _QUESTIONS[qid] = {
                "id": qid, "chat_id": chat_id, "kind": "question",
                "question": question["question"], "options": display_options,
                "custom": custom, "lane": "a", "subagent": None,
                "answer": None,
            }
        try:
            yield _sse({"type": "question", "id": qid, "lane": "a", "model": "a",
                        "kind": "question", "question": question["question"],
                        "options": display_options, "custom": custom,
                        "chat_id": chat_id, "subagent": None})
            _notify("Arena Desktop", "Arena Agent is waiting for your answer.", "question")
            answer_text = yield from _wait_for(
                lambda qid=qid: _question_answer(qid), QUESTION_TIMEOUT)
        finally:
            with _questions_lock:
                _QUESTIONS.pop(qid, None)
        yield _sse({"type": "question_done", "id": qid, "lane": "a",
                    "answer": answer_text or ""})
        if _stopped():
            entry.update({"ok": False, "status": "cancelled",
                          "question": question["question"],
                          "options": display_options, "answer": ""})
            return None, {"cancelled": True, "questions": questions,
                          "answers": display_answers}
        if not answer_text:
            entry.update({"ok": True, "status": "skipped",
                          "question": "\n\n".join(q["question"] for q in questions),
                          "options": display_options, "answer": "Skipped",
                          "answers": display_answers})
            return {"skipped": True, "answers": []}, {
                "skipped": True, "questions": questions, "answers": display_answers}
        selected = by_display.get(str(answer_text))
        if selected:
            answers.append({
                "questionId": question["id"],
                "selectedOptionId": selected["id"],
                "customResponse": None,
            })
            display_answers.append(selected["label"])
        else:
            clean = str(answer_text).strip()[:2000]
            answers.append({
                "questionId": question["id"],
                "selectedOptionId": None,
                "customResponse": clean,
            })
            display_answers.append(clean)

    entry.update({
        "question": "\n\n".join(q["question"] for q in questions),
        "options": [option["label"] for q in questions for option in q["options"]],
        "answer": "\n".join(display_answers),
        "answers": answers,
        "status": "waiting",
        "ok": True,
    })
    return {"skipped": False, "answers": answers}, {
        "skipped": False, "questions": questions, "answers": display_answers}


def _native_media_choice_hitl(pending: dict):
    """Show native image/voice candidates and wait for one choice.

    Returns ``(server_output, public_choice)``.  A timeout follows Arena's
    own no-choice path: the first candidate is reported with
    ``selection_method: \"skip\"`` rather than leaving the durable session
    waiting forever.  Stop returns ``(None, public_choice)``.
    """
    chat_id = getattr(_tl, "chat_id", None) or pending.get("chat_id")
    entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
    tool = native_agent.normalize_tool_name(
        pending.get("tool") or entry.get("tool") or "generate_image")
    if tool not in ("generate_image", "add_voice"):
        tool = "generate_image"
    noun = "voice" if tool == "add_voice" else "image"
    choice = native_agent.media_choice_from_output(
        pending.get("output"), pending.get("input"), tool=tool)
    if not choice:
        entry.update({"ok": False, "status": "error"})
        yield _sse({"type": "notice", "model": "a",
                    "text": f"Arena Agent generated {noun} candidates in a format Arena Desktop could not read."})
        return None, {}
    choice_id = generate_uuidv7()
    public = _public_media_choice(
        choice, choice_id=choice_id,
        tool_call_id=pending.get("tool_call_id"), chat_id=chat_id)
    public["status"] = "awaiting_user_response"
    public["selected_index"] = None
    public["selection_method"] = ""
    summary_detail = public.get("text") if tool == "add_voice" else public.get("prompt")
    if summary_detail:
        summary_detail = str(summary_detail)[:160]
    entry.update({
        "tool": tool,
        "summary": native_agent.tool_display_name(tool) + (f": {summary_detail}" if summary_detail else ""),
        "status": "waiting",
        "ok": True,
        "media_choice": public,
    })
    with _media_choices_lock:
        _MEDIA_CHOICES[choice_id] = {
            "id": choice_id, "chat_id": chat_id, "tool": tool,
            "tool_call_id": pending.get("tool_call_id"),
            "media_choice": copy.deepcopy(public), "answer": None,
        }
    try:
        yield _sse({"type": "media_choice", "id": choice_id, "model": "a",
                    "lane": "a", "chat_id": chat_id, "tool": tool,
                    "tool_call_id": pending.get("tool_call_id"),
                    "media_choice": copy.deepcopy(public)})
        _notify("Arena Desktop", f"Arena Agent is waiting for you to choose a {noun}.", "question")
        answer = yield from _wait_for(
            lambda choice_id=choice_id: _media_choice_answer(choice_id), QUESTION_TIMEOUT)
    finally:
        with _media_choices_lock:
            _MEDIA_CHOICES.pop(choice_id, None)
    candidate_indexes = [item.get("index") for item in public.get("candidates") or []
                         if isinstance(item, dict)]
    if _stopped():
        public["status"] = "cancelled"
        entry.update({"ok": False, "status": "cancelled", "media_choice": public})
        yield _sse({"type": "media_choice_done", "id": choice_id, "model": "a",
                    "tool_call_id": pending.get("tool_call_id"),
                    "media_choice": copy.deepcopy(public)})
        return None, public
    if not answer:
        selected_index = candidate_indexes[0] if candidate_indexes else 0
        selection_method = "skip"
    else:
        selected_index = answer.get("selected_index")
        if selected_index not in candidate_indexes:
            selected_index = candidate_indexes[0] if candidate_indexes else 0
            selection_method = "skip"
        else:
            selection_method = "skip" if answer.get("selection_method") == "skip" else "user"
    public.update({
        "status": "completed",
        "selected_index": selected_index,
        "selection_method": selection_method,
    })
    if tool == "add_voice" and answer:
        for key in ("play_counts", "listen_seconds", "voice_id"):
            if answer.get(key) not in (None, ""):
                public[key] = copy.deepcopy(answer[key])
    entry.update({"media_choice": public, "status": "waiting", "ok": True})
    server_candidates = []
    for candidate in choice.get("candidates") or []:
        clean = {"index": candidate.get("index", 0)}
        if candidate.get("hash"):
            clean["hash"] = candidate["hash"]
        server_candidates.append(clean)
    server_output = {
        "status": "completed",
        "candidates": server_candidates,
        "selected_index": selected_index,
        "selection_method": selection_method,
    }
    if tool == "generate_image":
        server_output["file_path"] = choice.get("file_path") or ""
        if choice.get("attribution"):
            server_output["attribution"] = choice["attribution"]
    else:
        voice_id = (answer or {}).get("voice_id") or choice.get("voice_id")
        if voice_id:
            server_output["voice_id"] = voice_id
            public["voice_id"] = voice_id
        if answer:
            for key in ("play_counts", "listen_seconds"):
                if isinstance(answer.get(key), list):
                    server_output[key] = copy.deepcopy(answer[key])
    return server_output, public


# Backwards-compatible alias for older imports/tests.
_native_image_choice_hitl = _native_media_choice_hitl


def _native_apply_media_reveal(result: dict, event: dict) -> dict | None:
    """Persist a model reveal onto the matching generate_image tool entry."""
    attribution = event.get("attribution") or []
    if not attribution:
        return None
    tools = result.get("tools") if isinstance(result, dict) else []
    wanted = str(event.get("tool_call_id") or "")
    fallback = None
    for entry in tools or []:
        if not isinstance(entry, dict) or not isinstance(entry.get("media_choice"), dict):
            continue
        if entry["media_choice"].get("kind") == "voice" or entry.get("tool") == "add_voice":
            continue
        fallback = entry
        if wanted and entry["media_choice"].get("tool_call_id") == wanted:
            fallback = entry
            break
    if fallback is None:
        return None
    return _apply_media_attribution(fallback["media_choice"], attribution)


def _native_drain_cursor(client, session_id, trigger_address, pat, timezone, max_cycles=3):
    """Advance past the backlog of an imported session's .out stream.

    Returns (last_event_id, pat). Subscribes without a cursor and discards
    records until a cycle brings nothing new, so the next turn streams only
    fresh output. Best-effort: any failure simply returns what was
    collected — a partly replayed backlog is annoying, a blocked chat
    would be worse.
    """
    cursor = None
    for _ in range(max_cycles):
        headers = native_agent.stream_headers(pat, cursor)
        headers["Timeout-Seconds"] = "20"  # draining must stay quick
        try:
            resp = requests.get(
                _native_out_url(trigger_address),
                headers=_native_headers(client, headers),
                stream=True, timeout=(15, 60))
        except requests.RequestException:
            break
        if resp.status_code in (401, 403):
            resp.close()
            ok, _err = _native_start_session(session_id, timezone)
            if not ok:
                break
            continue
        if resp.status_code != 200:
            resp.close()
            break
        got = False
        try:
            for record in _iter_records_idle(resp, 15, _stopped):
                got = True
                if record.get("id"):
                    cursor = record["id"]
                new_pat = native_agent.refreshed_pat(record)
                if new_pat:
                    pat = new_pat
        except requests.RequestException:
            pass
        finally:
            resp.close()
        if not got:
            break  # an empty cycle means we are at the stream head
    return cursor, pat


def _native_agent_run(client, message: str, existing: dict, timezone, result=None, files=None):
    """Run one native Arena Agent turn. Yields SSE events; returns a result dict.

    The PAT lives only in memory; the persisted state is
    {backend, session_id, trigger_address, last_event_id, needs_drain}.

    ``result`` may be supplied by the caller: it is mutated as the turn
    progresses (native coordinates the moment they are known, the stream
    cursor on every record) so the caller can persist the chat from a
    finally-block even when the generator is closed early — a Stop or a
    disconnected client must never lose the session, or the next message
    would start a brand-new chat instead of continuing this one.
    """
    if result is None:
        result = {"text": "", "reasoning": "", "tools": [], "files": [], "native": None, "error": None}
    nat = (existing or {}).get("native") or {}
    session_id = nat.get("session_id")
    trigger_address = nat.get("trigger_address")
    last_event_id = nat.get("last_event_id")
    needs_drain = bool(nat.get("needs_drain"))
    connectors = _native_connected_slugs()
    pat = None

    def publish_native():
        if session_id:
            result["native"] = {
                "backend": "arena",
                "session_id": session_id,
                "trigger_address": trigger_address,
                "last_event_id": last_event_id,
                "needs_drain": needs_drain,
                # Workspace Sync file-bridge state survives across turns.
                "file_sync_ok": nat.get("file_sync_ok"),
                "synced_files": nat.get("synced_files") or {},
            }

    def fail(message_text, code="native_agent", retry=True):
        result["error"] = message_text
        return _sse({"type": "error", "code": code, "retry": retry, "message": message_text})

    if not session_id:
        if not _engine_on():
            yield fail("Native Arena Agent works in the desktop app: "
                       "creating a session needs the arena.ai window.", code="engine_required", retry=False)
            return result
        boot, error = yield from _native_create_session(message, timezone, connectors, files=files)
        if error:
            yield fail(error)
            return result
        session_id = boot["session_id"]
        trigger_address = boot["trigger_address"]
        pat = boot["pat"]
        needs_drain = False
        publish_native()  # coordinates must survive even an immediate Stop
        if not trigger_address:
            data, gerr, _ = _arena_get_json(
                contracts.PATHS["chat_session"].format(
                    session_id=urllib.parse.quote(str(session_id))), timeout=35)
            if not gerr and isinstance(data, dict):
                trigger_address = data.get("triggerAddress")
            trigger_address = trigger_address or session_id
        if not pat:
            _addr, pat, _cerr = _native_coords(session_id)
            if pat:
                LOG.info("native: PAT recovered from the chat snapshot for %s", session_id)
        pat = None  # cookies only: Arena's proxy owns the session token
        ok, perr = _native_start_session(session_id, timezone)
        if not ok:
            LOG.info("native: session start failed for %s (%s); trying the event "
                     "feed anyway", session_id, perr)
        publish_native()  # trigger_address may have been resolved above
    else:
        if not trigger_address:
            trigger_address = session_id
        publish_native()
        if not _engine_on():
            yield fail("Native Arena Agent works in the desktop app: "
                       "sending needs the arena.ai window.", code="engine_required", retry=False)
            return result
        # Direct append, like the website's transport: a fresh genuine cx in
        # the turn metadata when the page can mint one, plain otherwise.
        pre = ENGINE.native_preflight(native_agent.RECAPTCHA_V3_ACTION)
        pat = None  # cookies only: Arena's proxy owns the session token
        ok, perr = _native_start_session(session_id, timezone)
        if not ok:
            LOG.info("native: session start failed for existing %s (%s); "
                     "continuing anyway", session_id, perr)
        if needs_drain or not last_event_id:
            # Old/imported session: resume the way the website does — take
            # the authoritative cursor from the session snapshot. Only if
            # the snapshot has none do we drain the backlog (bounded).
            yield _sse({"type": "agent", "stage": "Continuing the existing Arena session…"})
            fresh = _native_refresh_cursor(session_id)
            if fresh:
                last_event_id = _native_cursor_max(last_event_id, fresh)
                needs_drain = False
                publish_native()
                LOG.info("native resume: cursor from session snapshot (%s)", fresh)
        if needs_drain and not last_event_id:
            # Imported cloud session: its .out stream still holds the whole
            # past transcript. Skip to the current head first, so old
            # records are not replayed into the new reply.
            last_event_id, pat = _native_drain_cursor(
                client, session_id, trigger_address, pat, timezone)
            needs_drain = False
            publish_native()
            LOG.info("native resume: drained imported session to cursor %s", last_event_id)
        payload = native_agent.build_append_body(message, trigger_address, timezone,
                                                 connectors, cx=pre.get("cx"), files=files)
        part_id = native_agent.new_uuid()
        _, status = _native_append(client, trigger_address, pat, payload, part_id=part_id)
        if status in (401, 403, 404):
            addr, snap_pat, _cerr = _native_coords(session_id)
            if addr and addr != trigger_address:
                trigger_address = addr
            if snap_pat and snap_pat != pat:
                pat = snap_pat
            _native_start_session(session_id, timezone)
            _, status = _native_append(client, trigger_address, pat, payload, part_id=part_id)
        LOG.info("native append: HTTP %s (cx=%s)", status, "genuine" if pre.get("cx") else "none")
        if status != 200:
            yield fail(f"Could not send the message to the agent (HTTP {status}).")
            return result

    yield _sse({"type": "agent", "stage": "Arena Agent · session active"})
    tool_names: dict = {}
    tool_entries: dict = {}
    tool_inputs: dict = {}
    pending_hitl: list = []
    unresolved_questions: dict = {}
    answered_questions: set = set()
    current_message_id = None
    current_node_id = None
    hitl_pause = {"since": None, "now": False}
    turn_done = False
    saw_record = False
    # Stale-tail guard: a rewound cursor replays the previous turn's tail
    # (finish + turn-complete) before the new turn's own records. Only a
    # turn that has actually begun (start / start-step) or produced content
    # chunks may be ended by a turn-complete / settled stream.
    turn_started = False
    turn_content_seen = False
    last_activity = time.monotonic()
    deadline = time.monotonic() + 1800
    cycles = 0
    stream_failures = 0
    coords_refreshed = False
    probed_out = False
    session_restarted = False

    def promote_unresolved_questions():
        # Native ask_user may stop at input-available without emitting the
        # awaiting_user_response tool output. Promote only at a stream/step
        # boundary, so an actual result in the same step wins.
        for call_id, pending in list(unresolved_questions.items()):
            if call_id in answered_questions or any(p.get("tool_call_id") == call_id for p in pending_hitl):
                continue
            pending["entry"]["status"] = "waiting"
            pending_hitl.append(pending)
        unresolved_questions.clear()

    def stream_should_stop():
        if _stopped() or hitl_pause.get("now"):
            return True
        # Some Arena sessions keep the subscription open without a finish
        # event or tool output. Do not leave an input-only question spinning
        # forever; first allow a brief window for a normal result to arrive.
        if any(time.monotonic() - item.get("seen_at", time.monotonic()) >= 3
               for item in unresolved_questions.values()):
            promote_unresolved_questions()
            return True
        since = hitl_pause.get("since")
        # Give records that are already queued for the same model step a
        # brief chance to arrive (a finish-step or another HITL call), then
        # close this subscribe cycle so the user can be asked promptly.
        return bool(since is not None and time.monotonic() - since >= 2)

    def process_pending_hitl():
        """Answer every waiting Arena capability, append the results to the
        same durable session, and reset the subscribe state for its reply."""
        nonlocal pat, turn_done, saw_record, last_activity, deadline, cycles
        nonlocal turn_started, turn_content_seen, stream_failures, coords_refreshed
        nonlocal probed_out, session_restarted
        batch = list(pending_hitl)
        pending_hitl.clear()
        hitl_pause.update({"since": None, "now": False})
        if not batch:
            return True
        results = []
        for pending in batch:
            entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
            if _stopped():
                entry.update({"ok": False, "status": "cancelled"})
                return False
            tool_name = pending.get("tool")
            if tool_name == "ask_user":
                output, display = yield from _native_ask_user_hitl(pending)
                pending["display"] = display
            elif tool_name in ("generate_image", "add_voice"):
                output, public = yield from _native_media_choice_hitl(pending)
                pending["public_choice"] = public
            else:
                entry.update({"ok": False, "status": "error"})
                yield _sse({"type": "notice", "model": "a",
                            "text": (f"Arena Agent is waiting for a {tool_name or 'tool'} response, "
                                     "but Arena Desktop cannot answer that prompt in the app yet. "
                                     "The Arena session is saved so it can be continued on arena.ai.")})
                return False
            if output is None:
                return False
            if not pending.get("request_node_id"):
                entry.update({"ok": False, "status": "error"})
                yield fail("Arena Agent asked for input, but its stream did not identify the request. "
                           "The session is saved; it can be continued on arena.ai.")
                return False
            pending["output"] = output
            results.append({
                "requestNodeId": pending.get("request_node_id"),
                "tool": tool_name,
                "toolCallId": pending.get("tool_call_id"),
                "output": output,
            })
        if _stopped() or not results:
            return False

        cx = None
        if _engine_on():
            try:
                preflight = ENGINE.native_preflight(native_agent.RECAPTCHA_V3_ACTION)
                cx = (preflight or {}).get("cx")
            except Exception:
                LOG.exception("native HITL: preflight failed")
        payload = native_agent.build_hitl_append_body(
            results, trigger_address, timezone, connectors, cx=cx)
        part_id = native_agent.new_uuid()
        _, append_status = _native_append(client, trigger_address, pat, payload, part_id=part_id)
        if append_status in (401, 403, 404):
            _native_start_session(session_id, timezone)
            _, append_status = _native_append(client, trigger_address, pat, payload,
                                              part_id=part_id)
        LOG.info("native HITL append: HTTP %s tools=%s cx=%s", append_status,
                 ",".join(item["tool"] for item in results), "genuine" if cx else "none")
        if append_status != 200:
            for pending in batch:
                entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
                entry.update({"ok": False, "status": "error"})
                public = pending.get("public_choice") or {}
                if public:
                    public["status"] = "error"
                    entry["media_choice"] = public
                    yield _sse({"type": "media_choice_done", "id": public.get("id"),
                                "model": "a", "tool_call_id": pending.get("tool_call_id"),
                                "media_choice": copy.deepcopy(public)})
            yield fail(f"Could not send your answer to Arena Agent (HTTP {append_status}). "
                       "The session is saved.")
            return False

        for pending in batch:
            if pending.get("tool") == "ask_user":
                answered_questions.add(pending.get("tool_call_id"))
            entry = pending.get("entry") if isinstance(pending.get("entry"), dict) else {}
            entry.update({"ok": True, "status": "ok"})
            if pending.get("tool") == "ask_user":
                display = pending.get("display") or {}
                output_text = ("Skipped" if display.get("skipped")
                               else "\n".join(display.get("answers") or []))
            elif pending.get("tool") in ("generate_image", "add_voice"):
                public = pending.get("public_choice") or {}
                noun = "voice" if pending.get("tool") == "add_voice" else "image"
                selected = public.get("selected_index")
                output_text = f"Selected {noun} {(selected or 0) + 1}" if selected is not None else f"Selected {noun}"
            else:
                output_text = ""
            yield _sse({
                "type": "tool_result", "id": pending.get("tool_call_id"),
                "tool": pending.get("tool"),
                "name": native_agent.tool_display_name(pending.get("tool")),
                "model": "a", "rel": native_agent.tool_display_name(pending.get("tool")),
                "ok": True, "status": "ok", "output": output_text,
            })
            public = pending.get("public_choice") or {}
            if public:
                yield _sse({"type": "media_choice_done", "id": public.get("id"),
                            "model": "a", "tool_call_id": pending.get("tool_call_id"),
                            "media_choice": copy.deepcopy(public)})
        turn_done = False
        saw_record = False
        turn_started = False
        turn_content_seen = False
        last_activity = time.monotonic()
        deadline = time.monotonic() + 1800
        cycles = 0
        stream_failures = 0
        coords_refreshed = False
        probed_out = False
        session_restarted = False
        publish_native()
        return True
    while not turn_done and cycles < 24 and time.monotonic() < deadline:
        cycles += 1
        if _stopped():
            _native_append(client, trigger_address, pat, native_agent.STOP_BODY)
            yield _sse({"type": "notice", "text": "Stopped."})
            break
        try:
            resp = requests.get(
                _native_out_url(trigger_address),
                headers=_native_headers(client, native_agent.stream_headers(pat, last_event_id)),
                stream=True, timeout=(15, 150))
        except requests.RequestException:
            time.sleep(2)
            continue
        if resp.status_code in (401, 403, 404):
            status = resp.status_code
            try:
                body_head = " ".join((resp.text or "").split())[:200]
            except Exception:
                body_head = ""
            url_head = native_agent.out_url(contracts.ORIGIN, trigger_address)
            resp.close()
            LOG.info("native stream: HTTP %s for %s (pat=%s) %s", status, url_head,
                     "yes" if pat else "no", body_head)
            # The chat snapshot is what the website itself resumes from: it
            # carries the current trigger address and public access token.
            refreshed = False
            if not coords_refreshed:
                coords_refreshed = True
                addr, snap_pat, cerr = _native_coords(session_id)
                if snap_pat and snap_pat != pat:
                    pat = snap_pat
                    refreshed = True
                    LOG.info("native stream: PAT refreshed from the chat snapshot")
                if addr and addr != trigger_address:
                    trigger_address = addr
                    refreshed = True
                    LOG.info("native stream: trigger address refreshed -> %s", addr)
                elif cerr:
                    LOG.info("native stream: chat snapshot unavailable (%s)", cerr)
            if refreshed:
                stream_failures = 0
                continue
            if status in (401, 403) and not session_restarted:
                session_restarted = True
                ok, _serr = _native_start_session(session_id, timezone)
                if ok:
                    stream_failures = 0
                    continue
            if status == 404 and not probed_out:
                probed_out = True
                if _native_probe_out(client, trigger_address, pat):
                    stream_failures = 0
                    continue
            stream_failures += 1
            LOG.info("native stream: HTTP %s, retry %s/5", status, stream_failures)
            if stream_failures >= 5:
                if status == 404:
                    yield fail("The agent session was not found on Arena.")
                else:
                    yield fail("The agent session token expired and did not refresh.")
                break
            time.sleep(2 if status != 404 else 3)
            continue
        if resp.status_code != 200:
            status = resp.status_code
            resp.close()
            stream_failures += 1
            if stream_failures >= 3:
                yield fail(f"The agent stream is unavailable (HTTP {status}).")
                break
            time.sleep(2)
            continue
        stream_failures = 0
        settled = resp.headers.get("X-Session-Settled") == "true"
        version = resp.headers.get("X-Stream-Version") or "v1"
        got_record = False
        cycle_records = 0
        try:
            for record in _iter_records_idle(resp, 120, stream_should_stop):
                got_record = True
                saw_record = True
                last_activity = time.monotonic()
                cycle_records += 1
                if record.get("id"):
                    last_event_id = record["id"]
                    if result.get("native"):
                        result["native"]["last_event_id"] = last_event_id
                new_pat = native_agent.refreshed_pat(record)
                if new_pat:
                    pat = new_pat
                chunk = record.get("chunk")
                message_id, node_id = native_agent.message_ids_from_chunk(chunk)
                if isinstance(chunk, dict) and chunk.get("type") == "start":
                    # A new assistant UIMessage must not inherit the previous
                    # message's request node if this one has not named its own.
                    current_message_id = message_id
                    current_node_id = node_id
                elif message_id:
                    current_message_id = message_id
                if node_id:
                    current_node_id = node_id
                    for pending in list(pending_hitl) + list(unresolved_questions.values()):
                        if pending.get("message_id") == current_message_id:
                            pending["request_node_id"] = node_id
                if isinstance(chunk, dict) and chunk.get("type") == "tool-input-available":
                    call_id = str(chunk.get("toolCallId") or "")
                    if call_id:
                        tool_inputs[call_id] = chunk.get("input")
                if isinstance(chunk, dict) and not native_agent.is_control(chunk):
                    chunk_type = str(chunk.get("type") or "")
                    if chunk_type in ("start", "start-step"):
                        turn_started = True
                        turn_content_seen = True
                    elif chunk_type in ("finish", "finish-step"):
                        if turn_started:
                            turn_content_seen = True
                    elif chunk_type and chunk_type not in ("message-metadata", "raw"):
                        turn_content_seen = True
                if native_agent.is_turn_complete_record(record):
                    promote_unresolved_questions()
                    if not turn_content_seen and not pending_hitl:
                        # A turn-complete replayed from before this turn's own
                        # records (rewound cursor): the new reply has not
                        # started yet, so this cannot be its end.
                        LOG.info("native stream: ignoring stale turn-complete before new-turn content")
                        continue
                    LOG.info("native stream: turn-complete record received")
                    if pending_hitl:
                        hitl_pause["now"] = True
                    else:
                        turn_done = True
                    break
                if isinstance(chunk, dict) and chunk.get("type") in ("finish-step", "finish"):
                    promote_unresolved_questions()
                if pending_hitl and isinstance(chunk, dict) and chunk.get("type") in ("finish-step", "finish"):
                    hitl_pause["now"] = True
                    break
                if native_agent.is_control(chunk):
                    continue
                for event in native_agent.map_chunk(chunk, tool_names, tool_inputs):
                    if event["type"] == "text":
                        result["text"] += event["text"]
                    elif event["type"] == "reasoning":
                        result["reasoning"] += event["text"]
                    elif event["type"] == "tool_call":
                        entry = {"tool": event["tool"], "summary": event["summary"],
                                 "tool_call_id": event.get("id") or None,
                                 "lane": "a", "diff": None, "ok": True, "status": "running"}
                        result["tools"].append(entry)
                        if event.get("id"):
                            tool_entries[event["id"]] = entry
                            call_id = str(event["id"])
                            if event.get("tool") == "ask_user" and call_id not in answered_questions:
                                unresolved_questions[call_id] = {
                                    "tool": "ask_user", "tool_call_id": call_id,
                                    "input": copy.deepcopy(tool_inputs.get(call_id)),
                                    "output": {}, "request_node_id": current_node_id or current_message_id,
                                    "message_id": current_message_id, "entry": entry,
                                    "chat_id": getattr(_tl, "chat_id", None),
                                    "seen_at": time.monotonic(),
                                }
                    elif event["type"] == "tool_result":
                        unresolved_questions.pop(str(event.get("id") or ""), None)
                        entry = tool_entries.get(event.get("id") or "")
                        if entry is not None:
                            entry["ok"] = event["ok"]
                            entry["status"] = event["status"]
                    elif event["type"] == "hitl_wait":
                        call_id = str(event.get("tool_call_id") or event.get("id") or "")
                        unresolved_questions.pop(call_id, None)
                        if call_id in answered_questions or any(p.get("tool_call_id") == call_id for p in pending_hitl):
                            continue
                        entry = tool_entries.get(call_id)
                        if entry is not None:
                            entry["status"] = "waiting"
                            entry["tool"] = event.get("tool") or entry.get("tool")
                        pending_hitl.append({
                            "tool": event.get("tool"),
                            "tool_call_id": call_id,
                            "input": copy.deepcopy(tool_inputs.get(call_id)),
                            "output": copy.deepcopy(event.get("output") or {}),
                            "request_node_id": current_node_id or current_message_id,
                            "message_id": current_message_id,
                            "entry": entry,
                            "chat_id": getattr(_tl, "chat_id", None),
                        })
                        if hitl_pause.get("since") is None:
                            hitl_pause["since"] = time.monotonic()
                        continue  # internal event: the UI gets question/media_choice below
                    elif event["type"] == "media_choice_done":
                        call_id = str(event.get("tool_call_id") or event.get("id") or "")
                        entry = tool_entries.get(call_id)
                        incoming = _public_media_choice(
                            event.get("media_choice") or {}, tool_call_id=call_id,
                            chat_id=getattr(_tl, "chat_id", None))
                        if entry is not None:
                            existing_choice = entry.get("media_choice") if isinstance(entry.get("media_choice"), dict) else {}
                            merged_choice = dict(existing_choice)
                            for key, value in incoming.items():
                                if value not in (None, "", [], {}):
                                    merged_choice[key] = value
                            merged_choice = _apply_media_attribution(
                                merged_choice, incoming.get("attribution") or [])
                            entry["media_choice"] = merged_choice
                            event = dict(event, id=merged_choice.get("id") or event.get("id"),
                                         media_choice=copy.deepcopy(merged_choice))
                        else:
                            event = dict(event, media_choice=incoming)
                    elif event["type"] == "media_reveal":
                        updated_choice = _native_apply_media_reveal(result, event)
                        if updated_choice is not None:
                            event = dict(event, id=updated_choice.get("id") or event.get("id"),
                                         media_choice=copy.deepcopy(updated_choice))
                    elif event["type"] == "media" and event.get("url"):
                        known = {item["url"] for item in result["files"]}
                        if event["url"] not in known:
                            result["files"].append({
                                "url": event["url"],
                                "title": event.get("title") or "Agent file",
                                "kind": event.get("kind") or "file",
                            })
                    yield _sse(event)
                if _stopped():
                    _native_append(client, trigger_address, pat, native_agent.STOP_BODY)
                    yield _sse({"type": "notice", "text": "Stopped."})
                    turn_done = True
                    break
        except requests.RequestException:
            pass  # resubscribe from the cursor below
        finally:
            resp.close()
        LOG.info("native stream: cycle %s version=%s settled=%s records=%s done=%s pending=%s",
                 cycles, version, settled, cycle_records, turn_done, len(pending_hitl))
        if settled and unresolved_questions:
            promote_unresolved_questions()
        if pending_hitl:
            answered = yield from process_pending_hitl()
            if not answered:
                if _stopped():
                    _native_append(client, trigger_address, pat, native_agent.STOP_BODY)
                    yield _sse({"type": "notice", "text": "Stopped."})
                turn_done = True
            continue
        if not turn_done and settled and not got_record:
            if turn_content_seen:
                # The session reports itself settled (nothing running) and
                # no new records arrived: the turn is over even if the
                # explicit turn-complete record was missed. The records are
                # durable and the cursor is saved, so nothing is lost.
                LOG.info("native stream: settled after activity; ending the turn")
                turn_done = True
            else:
                time.sleep(2)  # the run may still be booting
        if not turn_done and not turn_content_seen and time.monotonic() - last_activity > 360:
            # Six minutes without a single record: do not spin subscribe
            # cycles for half an hour (the "old chat hangs forever" look).
            # The session state is saved by the caller either way.
            yield fail("The agent has not started responding in this session — the previous turn may still be "
                       "running on Arena. The session is saved; try again a little later.")
            break
    if not turn_done and not _stopped() and result["error"] is None and (cycles >= 24 or time.monotonic() >= deadline):
        yield fail("The agent did not finish the turn in time. The session is saved — "
                   "the next message will pick it up.")
    publish_native()
    return result


def _native_file_bridge(files, native_state):
    """Workspace Sync for the native Arena Agent: download the files it
    created in Arena's cloud workspace into the folder picked on this
    computer. One-way (never deletes), hash-deduped across turns, one
    permission decision per chat. Yields SSE events; returns names written."""
    written = []
    if not files:
        return written
    root = _chosen_ws()
    if root is None:
        names = ", ".join(str(f.get("title") or "file") for f in files[:3])
        yield _sse({"type": "notice", "model": "a",
                    "text": f"Arena Agent created file(s): {names}. Choose a folder on this "
                            "computer to have them downloaded automatically (Workspace Sync)."})
        return written
    if not native_state.get("file_sync_ok"):
        info = {"tool": "write_file", "inside": True, "path": str(root),
                "summary": f"Download {len(files)} file(s) from Arena Agent into {root.name}"}
        if (yield from _permit(_perm_mode(), "write_file", info)) != "allow":
            return written
        native_state["file_sync_ok"] = True
    synced = dict(native_state.get("synced_files") or {})
    used_names: set[str] = set()
    for item in files:
        base_name = Path(str(item.get("title") or "")).name
        if not base_name or base_name in (".", ".."):
            base_name = "agent-file"
        name = base_name
        if name in used_names:
            stem = Path(base_name).stem or "agent-file"
            suffix = Path(base_name).suffix
            n = 2
            while name in used_names:
                name = f"{stem}-{n}{suffix}"
                n += 1
        used_names.add(name)
        try:
            content, _mime, _final = _download_public_https(item["url"], max_bytes=50 * 1024 * 1024, timeout=120)
        except OverflowError:
            yield _sse({"type": "notice", "model": "a",
                        "text": f"{name} is over 50 MB and was not downloaded."})
            continue
        except (requests.RequestException, OSError, ValueError) as e:
            yield _sse({"type": "notice", "model": "a",
                        "text": f"Could not download {name} from Arena Agent: {e}"})
            continue
        digest = hashlib.sha256(content).hexdigest()
        target = root / name
        resolved_root = root.resolve()
        if target.is_symlink():
            yield _sse({"type": "notice", "model": "a",
                        "text": f"Refused to overwrite symlink {name} in {root}."})
            continue
        try:
            resolved_target = target.resolve()
            if resolved_target.parent != resolved_root:
                yield _sse({"type": "notice", "model": "a",
                            "text": f"Refused to save {name} outside {root}."})
                continue
        except OSError as e:
            yield _sse({"type": "notice", "model": "a",
                        "text": f"Could not save {name}: {e}"})
            continue
        if synced.get(name) == digest and target.exists():
            continue
        try:
            root.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
        except OSError as e:
            yield _sse({"type": "notice", "model": "a",
                        "text": f"Could not save {name}: {e}"})
            continue
        synced[name] = digest
        written.append(name)
    native_state["synced_files"] = synced
    if written:
        yield _sse({"type": "files_written", "model": "a", "root": str(root),
                    "written": written, "deleted": []})
        yield _sse({"type": "notice", "model": "a",
                    "text": f"Saved {len(written)} file(s) from Arena Agent to {root}"})
    return written


_ckpt_lock = threading.Lock()


def _invalidate_read_cache(conv, info):
    conv.pop("_output_cache", None)  # listings/searches may have changed too
    cache = conv.get("_read_cache")
    if not cache:
        return
    target = str(info.get("path") or "")
    for key in [k for k in cache if k and k[0] == target]:
        cache.pop(key, None)


def _checkpoint_capture(conv, lane, info):
    """Snapshot files before the agent overwrites/deletes them (once per turn).

    Snapshots land in <base>/.arena-artifacts/checkpoints/<id>/ with a
    manifest; the reply carries the id so the UI can offer one-click Undo.
    Best-effort: any failure just means no undo for that file.
    """
    try:
        target = Path(info.get("path") or "")
        rel = str(info.get("rel") or "")
        if not rel or rel == "." or not str(target):
            return
        with _ckpt_lock:
            state = conv.get(f"_checkpoint_{lane}")
            if state is None:
                ck_id = time.strftime("%Y%m%d-%H%M%S") + "-" + generate_uuidv7()[:8]
                rel_path = Path(rel)
                if rel_path.is_absolute():
                    ws_base = _chosen_ws() or _workspace_dir()
                    base = Path(ws_base).expanduser().resolve()
                else:
                    parts = [pt for pt in rel_path.parts if pt not in (".", "/")]
                    base = target
                    if all(pt != ".." for pt in parts):
                        for _ in parts:
                            base = base.parent
                    else:
                        base = target.parent
                ck_dir = base / ".arena-artifacts" / "checkpoints" / ck_id
                (ck_dir / "files").mkdir(parents=True, exist_ok=True)
                state = {"id": ck_id, "dir": str(ck_dir), "root": str(base.resolve()),
                         "entries": [], "seen": [], "truncated": False}
                conv[f"_checkpoint_{lane}"] = state
            ckpt_root = Path(state["root"]).resolve()
            enforce_inside = bool(info.get("inside", True))
            targets = []
            if target.is_symlink():
                return
            if target.is_dir():
                for fp in target.rglob("*"):
                    if fp.is_symlink():
                        continue
                    if enforce_inside:
                        try:
                            rfp = fp.resolve()
                            if rfp != ckpt_root and ckpt_root not in rfp.parents:
                                continue
                        except OSError:
                            continue
                    if fp.is_file():
                        targets.append(fp)
                    if len(targets) >= 200:
                        state["truncated"] = True
                        break
            else:
                if enforce_inside:
                    try:
                        rt = target.resolve()
                        if rt != ckpt_root and ckpt_root not in rt.parents:
                            return
                    except OSError:
                        return
                targets = [target]
            total = sum(int(e.get("size") or 0) for e in state["entries"])
            for fp in targets:
                key = str(fp)
                if key in state["seen"]:
                    continue
                state["seen"].append(key)
                entry = {"abs": key, "existed": fp.is_file(), "store": None}
                if entry["existed"]:
                    try:
                        size = fp.stat().st_size
                    except OSError:
                        size = 0
                    if total + size <= 20 * 1024 * 1024:
                        store = f"f{len(state['entries'])}"
                        try:
                            (Path(state["dir"]) / "files" / store).write_bytes(fp.read_bytes())
                            entry.update(store=store, size=size)
                            total += size
                        except OSError:
                            entry["skipped"] = "unreadable"
                    else:
                        entry["skipped"] = "checkpoint size cap"
                        state["truncated"] = True
                state["entries"].append(entry)
            manifest = {"id": state["id"], "lane": lane, "chat_id": conv.get("chat_id"),
                        "root": state.get("root"), "truncated": bool(state.get("truncated")),
                        "created": int(time.time()), "entries": state["entries"]}
            (Path(state["dir"]) / "manifest.json").write_text(
                json.dumps(manifest, indent=1), encoding="utf-8")
    except Exception:
        LOG.exception("checkpoint capture failed")


@app.route("/api/checkpoints/<cid>/restore", methods=["POST"])
def api_checkpoint_restore(cid):
    """Undo one agent turn's file changes from its checkpoint snapshot."""
    if not re.fullmatch(r"[A-Za-z0-9-]{6,80}", cid or ""):
        return jsonify({"error": "Bad checkpoint id", "code": "bad_request"}), 400
    body = request.get_json(silent=True) or {}
    candidate_roots = []
    ws = _chosen_ws()
    if ws:
        candidate_roots.append(Path(ws))
    chat_id = str(body.get("chat_id") or "")
    if chat_id and _validate_chat_id(chat_id):
        ch = _load_chat(chat_id) or {}
        if ch.get("workspace"):
            candidate_roots.append(Path(ch["workspace"]))
    candidate_roots.append(_workspace_dir())
    manifest = ck_dir = ck_base = None
    seen_roots: set[str] = set()
    for root in candidate_roots:
        try:
            rkey = str(root.expanduser().resolve())
        except OSError:
            continue
        if rkey in seen_roots:
            continue
        seen_roots.add(rkey)
        for base in (Path(rkey), Path(rkey) / "option-a", Path(rkey) / "option-b"):
            mpath = base / ".arena-artifacts" / "checkpoints" / cid / "manifest.json"
            if mpath.is_file():
                try:
                    manifest = json.loads(mpath.read_text(encoding="utf-8"))
                    ck_dir = mpath.parent.resolve()
                    ck_base = base.resolve()
                except (OSError, ValueError):
                    manifest = None
                break
        if manifest:
            break
    if not manifest or ck_dir is None or ck_base is None:
        return jsonify({"error": "Checkpoint not found", "code": "gone"}), 404
    files_dir = (ck_dir / "files").resolve()
    restored = removed = skipped = 0
    for entry in manifest.get("entries") or []:
        raw_abs = str(entry.get("abs") or "")
        if not raw_abs:
            continue
        try:
            dest = Path(raw_abs).resolve()
        except OSError:
            skipped += 1
            continue
        if not dest.is_absolute() or (dest != ck_base and ck_base not in dest.parents):
            LOG.warning("checkpoint restore blocked path outside workspace: %s", dest)
            skipped += 1
            continue
        try:
            rel_parts = dest.relative_to(ck_base).parts
        except ValueError:
            skipped += 1
            continue
        if len(rel_parts) >= 2 and rel_parts[0] == ".git" and rel_parts[1] in ("config", "hooks"):
            skipped += 1
            continue
        try:
            if entry.get("existed") and entry.get("store"):
                store_name = str(entry["store"])
                if not re.fullmatch(r"f\d+", store_name):
                    skipped += 1
                    continue
                src_blob = (files_dir / store_name).resolve()
                if files_dir not in src_blob.parents or not src_blob.is_file():
                    skipped += 1
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(src_blob.read_bytes())
                restored += 1
            elif not entry.get("existed") and dest.is_file():
                dest.unlink()
                removed += 1
        except OSError:
            LOG.exception("checkpoint restore failed for %s", dest)
            skipped += 1
    return jsonify({
        "ok": True,
        "restored": restored,
        "removed": removed,
        "skipped": skipped,
        "truncated": bool(manifest.get("truncated")),
    })


def _delegate_is_research(call) -> bool:
    params = call.get("params") or {}
    return str(params.get("mode") or "research").strip().lower() != "work" or _perm_mode() == "plan"


def _parallel_partner(lane_calls, call, precomputed):
    """Next un-run research delegate_task in this round (for paired execution)."""
    if not _delegate_is_research(call):
        return None
    seen = False
    for other in lane_calls:
        if other is call:
            seen = True
            continue
        if seen and other.get("name") == "delegate_task" and id(other) not in precomputed \
                and _delegate_is_research(other):
            return other
    return None


def _fresh_client(client):
    """Independent ArenaClient for a worker thread (Sessions are not thread-safe)."""
    try:
        sink = getattr(client, "_cookie_sink", None) or getattr(client, "cookie_sink", None)
        clone = ArenaClient(cookie_str=getattr(client, "cookie_str", None), cookie_sink=sink)
        clone.session.cookies.update(client.session.cookies)
        clone.active_mode = client.active_mode
        clone.active_modality = client.active_modality
        return clone
    except Exception:
        LOG.exception("client clone failed; sharing the parent client")
        return client


# ----------------------------------------------------------------------
# Account-session scheduler for background child chats.
#
# Interactive chats and the native Arena Agent remain on the current
# account and its one visible browser engine.  When the user explicitly
# enables this, only newly-created delegate/fan-out child chats are leased
# to a least-busy saved account.  Existing Arena conversations never move
# accounts, and this scheduler never triggers on (or rotates around) a
# daily-limit response: account failover is a separate opt-in below.
_ACCOUNT_SESSION_LOCK = threading.Lock()
_ACCOUNT_SESSION_ACTIVE: dict = {}
_ACCOUNT_SESSION_TOTAL: dict = {}
_ACCOUNT_SESSION_CURSOR = 0


class _AccountClientLease:
    __slots__ = ("account_id", "account_name", "client", "released")

    def __init__(self, client, account_id, account_name=""):
        self.client = client
        self.account_id = str(account_id or "current")
        self.account_name = account_name or ""
        self.released = False

    def release(self):
        if self.released:
            return
        self.released = True
        with _ACCOUNT_SESSION_LOCK:
            remaining = int(_ACCOUNT_SESSION_ACTIVE.get(self.account_id) or 0) - 1
            if remaining > 0:
                _ACCOUNT_SESSION_ACTIVE[self.account_id] = remaining
            else:
                _ACCOUNT_SESSION_ACTIVE.pop(self.account_id, None)


def _multi_session_subagents_on() -> bool:
    try:
        return load_config().get("multi_session_subagents") is True
    except Exception:
        return False


def _account_session_candidates(store=None):
    store = store if store is not None else _accounts_load()
    return [record for record in store.get("accounts") or []
            if record.get("id") and (record.get("cookie") or "")
            and not record.get("expired")]


def _tag_account_client(client, record):
    account_id = str((record or {}).get("id") or _current_account_id() or "current")
    account_name = str((record or {}).get("name") or (record or {}).get("email") or "")
    try:
        client._arena_account_id = account_id
        client._arena_account_name = account_name
    except Exception:
        pass
    return client


def _account_client_for(record, parent_client):
    account_id = str(record.get("id") or "")
    client = ArenaClient(
        cookie_str=record.get("cookie") or "", allow_cdp=False,
        cookie_sink=lambda cookie, aid=account_id: _sync_account_cookie(aid, cookie))
    client.active_mode = getattr(parent_client, "active_mode", client.active_mode)
    client.active_modality = getattr(parent_client, "active_modality", client.active_modality)
    return _tag_account_client(client, record)


def _acquire_account_client(parent_client):
    """Lease an account-bound client for one background child chat."""
    global _ACCOUNT_SESSION_CURSOR
    store = _accounts_load()
    current_id = str(store.get("current") or "current")
    candidates = _account_session_candidates(store)
    enabled = _multi_session_subagents_on()
    record = None
    if enabled and len(candidates) >= 2:
        with _ACCOUNT_SESSION_LOCK:
            indexed = list(enumerate(candidates))

            def rank(item):
                index, candidate = item
                account_id = str(candidate.get("id"))
                return (
                    int(_ACCOUNT_SESSION_ACTIVE.get(account_id) or 0),
                    1 if account_id == current_id else 0,
                    (index - _ACCOUNT_SESSION_CURSOR) % len(indexed),
                )

            selected_index, record = min(indexed, key=rank)
            _ACCOUNT_SESSION_CURSOR = selected_index + 1
            account_id = str(record.get("id"))
            _ACCOUNT_SESSION_ACTIVE[account_id] = int(_ACCOUNT_SESSION_ACTIVE.get(account_id) or 0) + 1
            _ACCOUNT_SESSION_TOTAL[account_id] = int(_ACCOUNT_SESSION_TOTAL.get(account_id) or 0) + 1
    else:
        record = next((item for item in candidates if str(item.get("id")) == current_id), None) \
            or {"id": current_id, "name": "Current account"}
        account_id = str(record.get("id") or current_id)
        with _ACCOUNT_SESSION_LOCK:
            _ACCOUNT_SESSION_ACTIVE[account_id] = int(_ACCOUNT_SESSION_ACTIVE.get(account_id) or 0) + 1
            _ACCOUNT_SESSION_TOTAL[account_id] = int(_ACCOUNT_SESSION_TOTAL.get(account_id) or 0) + 1

    account_id = str(record.get("id") or current_id)
    account_name = str(record.get("name") or record.get("email") or "")
    lease = _AccountClientLease(None, account_id, account_name)
    try:
        if enabled and account_id != current_id:
            lease.client = _account_client_for(record, parent_client)
        else:
            lease.client = _tag_account_client(_fresh_client(parent_client), record)
    except Exception:
        LOG.exception("account session client failed; using the current account")
        lease.release()
        current_record = next((item for item in candidates if str(item.get("id")) == current_id), None) \
            or {"id": current_id, "name": "Current account"}
        with _ACCOUNT_SESSION_LOCK:
            _ACCOUNT_SESSION_ACTIVE[current_id] = int(_ACCOUNT_SESSION_ACTIVE.get(current_id) or 0) + 1
            _ACCOUNT_SESSION_TOTAL[current_id] = int(_ACCOUNT_SESSION_TOTAL.get(current_id) or 0) + 1
        return _AccountClientLease(
            _tag_account_client(_fresh_client(parent_client), current_record),
            current_id,
            str(current_record.get("name") or current_record.get("email") or ""))
    return lease


def _account_sessions_status() -> dict:
    store = _accounts_load()
    current_id = store.get("current")
    valid_ids = {str(record.get("id")) for record in _account_session_candidates(store)}
    with _ACCOUNT_SESSION_LOCK:
        active = dict(_ACCOUNT_SESSION_ACTIVE)
        total = dict(_ACCOUNT_SESSION_TOTAL)
    accounts = []
    for record in store.get("accounts") or []:
        public = _account_public(record, current_id)
        account_id = str(record.get("id") or "")
        public.update({
            "has_session": account_id in valid_ids,
            "active_children": int(active.get(account_id) or 0),
            "leased_children": int(total.get(account_id) or 0),
        })
        accounts.append(public)
    return {
        "enabled": _multi_session_subagents_on(),
        "available": len(valid_ids) >= 2,
        "current_account": current_id,
        "scope": "new_subagent_and_fanout_child_chats",
        "interactive_account": "current",
        "accounts": accounts,
    }


@app.route("/api/account-sessions")
def api_account_sessions():
    return jsonify(_account_sessions_status())


def _run_subagent_scheduled(parent_client, parent_conv: dict, call: dict, lane: str, child_id: str):
    lease = _acquire_account_client(parent_client)
    try:
        result = yield from _run_subagent(lease.client, parent_conv, call, lane, child_id)
        return result
    finally:
        lease.release()


def _run_parallel_research(client, conv, call, partner, lane, child_id, precomputed):
    """Run two read-only sub-agents concurrently; yields SSE events.

    Returns the current call's (ok, status, output, extra); the partner's
    result is stashed in precomputed for the loop to consume when it reaches
    that call.  Work-mode children never come here: writes stay sequential.
    """
    partner_child = generate_uuidv7()
    ptask = str((partner.get("params") or {}).get("task") or "").strip()
    pinfo = {"tool": "delegate_task", "model": lane, "name": "Sub-agent",
             "summary": "Sub-agent: " + (" ".join(ptask.split())[:120] or "task"),
             "child_id": partner_child, "inside": True, "path": ptask[:400]}
    yield _sse(dict(pinfo, type="tool_call"))
    events_q: queue.Queue = queue.Queue()
    results: dict = {}
    child_stop = threading.Event()
    parent_stop = getattr(_tl, "stop_event", None)
    parent_tl = {"chat_id": getattr(_tl, "chat_id", None),
                 "stop_event": child_stop,
                 "perm_override": getattr(_tl, "perm_override", None)}

    def drive(key, c, cid):
        for k, v in parent_tl.items():
            setattr(_tl, k, v)
        _tl.error = None
        try:
            gen = _run_subagent_scheduled(client, conv, c, lane, cid)
            while True:
                if parent_stop is not None and parent_stop.is_set():
                    child_stop.set()
                try:
                    events_q.put(next(gen))
                except StopIteration as stop:
                    results[key] = stop.value
                    break
        except Exception as e:
            LOG.exception("parallel sub-agent failed")
            results[key] = (False, "error", f"{type(e).__name__}: {e}", {"child_id": cid})
        finally:
            events_q.put(None)

    threads = [threading.Thread(target=drive, args=("a", call, child_id), daemon=True),
               threading.Thread(target=drive, args=("b", partner, partner_child), daemon=True)]
    for t in threads:
        t.start()
    done = idle = 0
    try:
        while done < 2:
            if parent_stop is not None and parent_stop.is_set():
                child_stop.set()
            try:
                ev = events_q.get(timeout=1)
            except queue.Empty:
                idle += 1
                if idle % 10 == 0:
                    yield _sse({"type": "ping"})
                continue
            if ev is None:
                done += 1
            else:
                yield ev
    finally:
        if done < 2:
            child_stop.set()
        for t in threads:
            t.join(timeout=5)
    ok_b, status_b, output_b, extra_b = results.get("b") or (
        False, "error", "sub-agent produced no result", {"child_id": partner_child})
    precomputed[id(partner)] = {
        "ok": ok_b, "status": status_b, "output": output_b,
        "step": {"tool": "delegate_task", "summary": pinfo["summary"], "lane": lane,
                 "diff": None, "ok": ok_b, "status": status_b,
                 "child_id": extra_b.get("child_id"), "model": extra_b.get("model"),
                 "mode": extra_b.get("mode")}}
    return results.get("a") or (False, "error", "sub-agent produced no result", {"child_id": child_id})



def _run_children_pair(client, conv: dict, jobs: list, lane: str):
    """Drive two _run_subagent children concurrently, streaming both.

    jobs: exactly two (call, child_id) pairs.  Returns a 2-list of the
    children's (ok, status, output, extra) results, aligned with jobs.
    Mirrors _run_parallel_research's drive loop (fresh client per child,
    thread-local state copied in, events through a queue).
    """
    events_q: queue.Queue = queue.Queue()
    results: dict = {}
    child_stop = threading.Event()
    parent_stop = getattr(_tl, "stop_event", None)
    parent_tl = {"chat_id": getattr(_tl, "chat_id", None),
                 "stop_event": child_stop,
                 "perm_override": getattr(_tl, "perm_override", None)}

    def drive(index, c, cid):
        for k, v in parent_tl.items():
            setattr(_tl, k, v)
        _tl.error = None
        try:
            gen = _run_subagent_scheduled(client, conv, c, lane, cid)
            while True:
                if parent_stop is not None and parent_stop.is_set():
                    child_stop.set()
                try:
                    events_q.put(next(gen))
                except StopIteration as stop:
                    results[index] = stop.value
                    break
        except Exception as e:
            LOG.exception("parallel fan-out child failed")
            results[index] = (False, "error", f"{type(e).__name__}: {e}", {"child_id": cid})
        finally:
            events_q.put(None)

    threads = [threading.Thread(target=drive, args=(i, jobs[i][0], jobs[i][1]), daemon=True)
               for i in range(2)]
    for t in threads:
        t.start()
    finished = idle = 0
    try:
        while finished < 2:
            if parent_stop is not None and parent_stop.is_set():
                child_stop.set()
            try:
                item = events_q.get(timeout=1)
            except queue.Empty:
                idle += 1
                if idle % 10 == 0:
                    yield _sse({"type": "ping"})
                continue
            if item is None:
                finished += 1
                continue
            yield item
    finally:
        if finished < 2:
            child_stop.set()
        for t in threads:
            t.join(timeout=5)
    return [results.get(i, (False, "error", "", {})) for i in range(2)]


def _fanout_run(client, message: str, conv: dict, fanout_models: list):
    """Ask several models the same prompt, then summarize the answers.

    Each model answers in its own child chat nested under this one; this
    chat's reply composes all answers plus a short comparison written by
    one more child on Arena's automatic model.  Yields SSE; returns out.
    """
    answers = []
    models = fanout_models[:4]
    i = 0
    while i < len(models) and not _stopped():
        pair = models[i:i + 2]
        i += 2
        jobs, infos = [], []
        for mid in pair:
            child_id = generate_uuidv7()
            call = {"name": "delegate_task",
                    "params": {"task": message, "model": mid, "mode": "research", "fanout": True}}
            info = {"tool": "delegate_task", "model": "a", "name": "Sub-agent",
                    "summary": "Asking " + (_model_name(mid) or "a model"),
                    "child_id": child_id, "inside": True, "path": message[:400]}
            jobs.append((call, child_id))
            infos.append((mid, info))
            yield _sse(dict(info, type="tool_call"))
        if len(jobs) == 2:  # two models at a time - same Arena-friendly cap
            results = yield from _run_children_pair(client, conv, jobs, "a")
        else:
            results = [(yield from _run_subagent_scheduled(client, conv, jobs[0][0], "a", jobs[0][1]))]
        for (mid, info), (ok, status, output, extra) in zip(infos, results, strict=True):
            conv.setdefault("tools", []).append(
                {"tool": "delegate_task", "summary": info["summary"], "lane": "a", "diff": None,
                 "ok": ok, "status": status, "child_id": extra.get("child_id"),
                 "model": extra.get("model"), "mode": extra.get("mode")})
            yield _sse({"type": "tool_result", "model": "a", "tool": "delegate_task",
                        "child_id": extra.get("child_id"), "ok": ok, "status": status,
                        "output": (output or "")[:4000]})
            answers.append((extra.get("model") or _model_name(mid) or "Model", output or ""))
    if not answers:
        return {"a": "", "b": ""}
    parts = [f"**{name}**\n\n{(text or '').strip() or '(no answer)'}" for name, text in answers]
    summary = ""
    if len(answers) > 1 and not _stopped():
        child_id = generate_uuidv7()
        blob = "\n\n".join(f"--- Answer from {n} ---\n{(t or '')[:6000]}" for n, t in answers)
        task = ("Compare the answers below to the same user request. Write a brief synthesis: "
                "where they agree, where they differ, and which points look most reliable. "
                "Do not repeat the answers.\n\nUser request:\n" + message + "\n\n" + blob)
        call = {"name": "delegate_task",
                "params": {"task": task, "mode": "research", "fanout": True}}
        info = {"tool": "delegate_task", "model": "a", "name": "Sub-agent",
                "summary": "Comparing the answers", "child_id": child_id,
                "inside": True, "path": task[:400]}
        yield _sse(dict(info, type="tool_call"))
        ok, status, output, extra = yield from _run_subagent_scheduled(client, conv, call, "a", child_id)
        conv.setdefault("tools", []).append(
            {"tool": "delegate_task", "summary": info["summary"], "lane": "a", "diff": None,
             "ok": ok, "status": status, "child_id": extra.get("child_id"),
             "model": extra.get("model"), "mode": extra.get("mode")})
        yield _sse({"type": "tool_result", "model": "a", "tool": "delegate_task",
                    "child_id": extra.get("child_id"), "ok": ok, "status": status,
                    "output": (output or "")[:4000]})
        summary = (output or "").strip() if ok else ""
    composed = "\n\n---\n\n".join(parts)
    if summary:
        composed += "\n\n---\n\n**Summary**\n\n" + summary
    yield _sse({"type": "text", "model": "a", "text": composed})
    return {"a": composed, "b": ""}

MAX_SUBAGENTS = 3
_subagent_lock = threading.Lock()


def _all_delegate_models() -> list:
    """Full [(id, name)] catalog of allowed direct text models for sub-agent/fan-out resolution."""
    try:
        ids = _allowed_model_ids("direct", "text")
    except Exception:
        ids = set()
    return [(mid, _model_name(mid) or mid) for mid in sorted(ids)]


def _delegate_models() -> list:
    """Compact [(id, name)] sample shown in the parent agent's prompt."""
    return _all_delegate_models()[:14]


_LIGHT_MODEL_TOKENS = ("mini", "flash", "lite", "haiku", "nano")


def _light_model(mid, name) -> bool:
    """Heuristic 'small/fast tier' test - such models usually burn much
    less of Arena's daily balance than frontier flagships."""
    blob = f"{mid} {name}".lower()
    return any(tok in blob for tok in _LIGHT_MODEL_TOKENS)


def _cheap_subagents_on() -> bool:
    try:
        return load_config().get("cheap_subagents", True) is not False
    except Exception:
        return True


def _resolve_delegate_model(raw, mode="research") -> tuple:
    """Resolve a parent's <model> choice to (model_id, display_name, auto)."""
    text = str(raw or "").strip()
    primary_models = _delegate_models()
    all_models = None

    def _catalog():
        nonlocal all_models
        if all_models is None:
            seen_ids = {str(mid) for mid, _ in primary_models}
            all_models = list(primary_models) + [
                (mid, name) for mid, name in _all_delegate_models() if str(mid) not in seen_ids
            ]
        return all_models

    if text:
        low = text.lower()
        for pool in (primary_models, _catalog()):
            for mid, name in pool:
                if low == str(mid).lower() or low == name.lower():
                    return mid, name, False
        for pool in (primary_models, _catalog()):
            for mid, name in pool:
                if low in name.lower() or low in str(mid).lower():
                    return mid, name, False
    if str(mode or "research").lower() != "work" and _cheap_subagents_on():
        # Research grunt work on a light model by default (v5.1.5): the
        # parent can always name a stronger model explicitly.
        for mid, name in primary_models:
            if _light_model(mid, name):
                return mid, name, True
        for mid, name in _catalog():
            if _light_model(mid, name):
                return mid, name, True
    auto = _auto_agent_model()
    if auto:
        mid = auto.get("model_id", auto.get("id"))
        return mid, (_model_name(mid) or auto.get("name") or "Auto"), True
    return None, "Auto", True


def _run_subagent(client, parent_conv: dict, call: dict, lane: str, child_id: str):
    """Run one delegated sub-agent in its own child chat.

    Yields SSE events for the parent stream (permissions pass through so the
    user can answer them in the parent chat; the child's own text stays in
    the child chat) and returns (ok, status, output, extra) where output is
    the child's final summary \u2014 the only thing the parent model sees.
    Children run sequentially on the parent's thread, so the parent's Stop
    event and permission chat tagging apply to them as well.
    """
    params = call.get("params") or {}
    task = str(params.get("task") or params.get("prompt") or "").strip()
    extra = {"child_id": child_id}
    if not task:
        return False, "error", "delegate_task needs a <task> describing the sub-task.", extra
    smode = str(params.get("mode") or "research").strip().lower()
    if smode not in ("research", "work") or _perm_mode() == "plan":
        smode = "research"
    model_id, model_name, auto = _resolve_delegate_model(
        params.get("model"), "work" if params.get("fanout") else params.get("mode"))
    execution_account_id = _client_account_id(client)
    execution_account_name = str(getattr(client, "_arena_account_name", "") or "")
    extra.update({"model": model_name, "mode": smode, "task": task[:300],
                  "account_id": execution_account_id,
                  "account_name": execution_account_name})
    with _subagent_lock:
        ran = int(parent_conv.get("subagents_run") or 0)
        if ran >= MAX_SUBAGENTS and not (call.get("params") or {}).get("fanout"):
            return False, "error", (f"Sub-agent limit reached ({MAX_SUBAGENTS} per turn). "
                                    "Finish the work yourself or ask the user to continue."), extra
        parent_conv["subagents_run"] = ran + 1
    if params.get("fanout"):
        intro = ("[Arena Desktop] Answer the user's request below directly and completely. "
                 "Your full answer is shown to the user next to other models' answers, so do "
                 "not summarize for a main agent and do not mention being a sub-agent.\n")
    else:
        intro = ("[Arena Desktop] You are a sub-agent handling a delegated task for the main agent "
                 "in a parent chat. Work only on the task below. When you are done, finish with a "
                 "compact structured summary: what you did or found, the files involved (paths and "
                 "line references where useful), and any open questions. Only that summary is "
                 "returned to the main agent.\n")
    if smode == "research":
        intro += "You are read-only: explore and report, do not modify anything.\n"
    child_message = intro + "\nTask:\n" + task
    title = ("Fan-out: " if params.get("fanout") else "Sub-agent: ") + " ".join(task.split())[:44]
    child_history = [{"role": "user", "text": child_message}]
    child_conv = {"eval_id": None, "new": True, "mode": contracts.api_mode("direct"),
                  "modality": contracts.api_modality("text"), "model_a": model_id,
                  "model_b": None, "chat_id": child_id, "account_id": execution_account_id,
                  "auto_model": bool(auto),
                  "reasoning": {"a": "", "b": ""}, "lane_errors": {"a": [], "b": []},
                  "attachments": None, "guide_sent": False, "mcp_guide_hash": None,
                  "memory_hash": None, "title": title, "tools": [],
                  "allow_delegate": False, "delegate_sent": True,
                  "allowed_tools": (set(agent.READ_ONLY_TOOLS) if smode == "research" else None)}
    prefix = ""
    if _memory_enabled():
        block, _hash = _memory_block(_chosen_ws(), exclude_chat_id=(child_id, parent_conv.get("chat_id")))
        prefix = block or ""
    _generation_started(child_id)
    prev_error = getattr(_tl, "error", None)
    out = {"a": "", "b": ""}
    summary = ""
    child_error = None
    try:
        _save_chat(child_id, title=title, messages=list(child_history), mode="direct",
                   modality="text", model_a=model_id, model_b=None, eval_id=None,
                   parent_id=parent_conv.get("chat_id"), account_id=execution_account_id)
        yield _sse({"type": "subagent", "status": "started", "child_id": child_id,
                    "task": task[:300], "model_name": model_name, "mode": smode, "lane": lane,
                    "account_id": execution_account_id,
                    "account_name": execution_account_name})
        gen = _agent_run(client, prefix + child_message, child_conv)
        deadline = time.time() + CHILD_TIME_BUDGET
        while True:
            if time.time() > deadline:
                child_error = f"time budget exceeded ({CHILD_TIME_BUDGET // 60} min)"
                try:
                    gen.close()
                except Exception:
                    pass
                break
            try:
                ev = next(gen)
            except StopIteration as stop:
                out = stop.value or out
                break
            if not isinstance(ev, str) or not ev.startswith("data: "):
                continue
            try:
                parsed = json.loads(ev[6:])
            except ValueError:
                continue
            etype = parsed.get("type")
            if etype in ("permission", "permission_done", "ping", "question", "question_done", "todos"):
                yield ev
            elif etype == "notice":
                yield _sse(dict(parsed, subagent=child_id))
            elif etype == "tool_call":
                yield _sse({"type": "subagent", "status": "tool", "child_id": child_id, "lane": lane,
                            "summary": parsed.get("summary") or parsed.get("tool") or ""})
            elif etype == "error":
                child_error = parsed.get("message") or child_error
            # text / reasoning / tool_result / round stay inside the child chat
    except Exception as e:
        child_error = f"{type(e).__name__}: {e}"
        LOG.exception("sub-agent run failed")
    finally:
        _tl.error = prev_error
        summary = agent.strip_tool_calls(out.get("a") or "").strip()
        reply = {"role": "assistant", "text": summary, "text_b": "",
                 "names": {"a": model_name, "b": None}}
        reasoning = (child_conv.get("reasoning") or {}).get("a")
        if reasoning:
            reply["reasoning"] = reasoning
        if child_conv.get("tools"):
            reply["tools"] = child_conv["tools"]
        ckpts = {l: (child_conv.get(f"_checkpoint_{l}") or {}).get("id")
                 for l in ("a", "b") if (child_conv.get(f"_checkpoint_{l}") or {}).get("id")}
        if ckpts:
            reply["checkpoints"] = ckpts
        if child_error and not summary:
            reply["error"] = child_error
        child_history.append(reply)
        try:
            _save_chat(child_id, title=title, messages=child_history, mode="direct",
                       modality="text", model_a=model_id, model_b=None,
                       eval_id=(child_conv.get("eval_id") if not child_conv.get("new") else None),
                       tools_guide=True, parent_id=parent_conv.get("chat_id"),
                       mcp_guide_hash=child_conv.get("mcp_guide_hash"),
                       skills_hash=child_conv.get("skills_hash"),
                       account_id=execution_account_id)
        except Exception:
            LOG.exception("sub-agent chat save failed")
        _generation_finished(child_id)
    if summary:
        ok, status, output = True, "ok", summary
    else:
        ok, status = False, "error"
        output = (f"The sub-agent finished without a summary"
                  f"{f' ({child_error})' if child_error else ''}. "
                  f"Its chat is saved as \u201c{title}\u201d.")
    yield _sse({"type": "subagent", "status": "done", "child_id": child_id,
                "ok": ok, "model_name": model_name, "mode": smode, "lane": lane,
                "account_id": execution_account_id,
                "account_name": execution_account_name})
    if not params.get("fanout"):
        # The parent model needs the id to manage (e.g. delete) this chat.
        output = f"[sub-agent chat: {child_id}]\n{output}"
    return ok, status, output, extra


def _agent_run(client: ArenaClient, message: str, conv: dict):
    """Local tools in a text chat: each model asks for tools and the app runs them under the permission mode.
    In Battle and Side by Side each model writes to its own copy of the folder (option-a, option-b)."""
    root = _workspace_dir()
    root.mkdir(parents=True, exist_ok=True)
    lanes = ("a", "b") if conv["mode"] in ("battle", "side-by-side") else ("a",)
    dual = len(lanes) == 2
    skill_set = _skill_set(root)
    browser = _agent_browser()
    chat_key = str(conv.get("chat_id") or "default")
    tools = {l: agent.LocalTools(root, root / agent.LANE_DIRS[l] if dual else None, skills=skill_set,
                                 browser=browser, browser_key=f"{chat_key}:{l}" if dual else chat_key)
             for l in lanes}
    mode = _perm_mode()
    total = {"a": "", "b": ""}
    yield _sse({"type": "agent", "root": str(root), "mode": mode, "dual": dual})
    try:
        mcp_tools = CONNECTORS.ensure_started(timeout=30)
    except Exception as e:
        mcp_tools = {}
        yield _sse({"type": "notice", "text": f"MCP connectors are unavailable for this turn: {e}"})
    mcp_guide = CONNECTORS.guide(mcp_tools)
    for lane_tools in tools.values():
        lane_tools.mcp_tools = mcp_tools
    # The skill menu has its own hash so each part is resent only when it changes,
    # and chats started before skills existed learn about them once.
    skills_section = (agent.code_graph_guide() + agent.skills_guide(skill_set)
                      + agent.browser_guide(browser is not None))
    skills_hash = hashlib.sha1(skills_section.encode("utf-8")).hexdigest()[:12] if skills_section else None
    if mcp_tools:
        yield _sse({"type": "agent", "stage": f"MCP tools available: {len(mcp_tools)}",
                    "connectors": sorted({item['server'] for item in mcp_tools.values()})})
    mcp_hash = hashlib.sha1(mcp_guide.encode("utf-8")).hexdigest()[:12] if mcp_guide else None
    delegate_section = agent.delegate_guide(_delegate_models()) if conv.get("allow_delegate") else ""
    if conv["new"] or not conv.get("guide_sent"):
        # Also covers enabling tools mid-conversation (e.g. the Direct tools
        # toggle): the model only learns the tool protocol from this guide.
        content = agent.guide(root, permissions.MODES[mode], agent.MODE_NOTES[mode], dual,
                              extra_tools=mcp_guide + skills_section, delegate=delegate_section) + message
        conv["mcp_guide_hash"] = mcp_hash
        conv["skills_hash"] = skills_hash
        if delegate_section:
            conv["delegate_sent"] = True
    elif ((mcp_guide and mcp_hash != conv.get("mcp_guide_hash"))
          or (skills_section and skills_hash != conv.get("skills_hash"))):
        # Connector tools and the skill menu are only resent when they changed,
        # not on every turn of the conversation.
        changed = ""
        if mcp_guide and mcp_hash != conv.get("mcp_guide_hash"):
            changed += "[Arena Desktop] Connector tools available for this turn:\n" + mcp_guide
            conv["mcp_guide_hash"] = mcp_hash
        if skills_section and skills_hash != conv.get("skills_hash"):
            changed += "[Arena Desktop] Skills available in this chat:\n" + skills_section
            conv["skills_hash"] = skills_hash
        content = changed + "\nUser message:\n" + message
        if delegate_section and not conv.get("delegate_sent"):
            content = delegate_section + content
            conv["delegate_sent"] = True
    else:
        content = message
        if delegate_section and not conv.get("delegate_sent"):
            # Chats started before sub-agents existed learn about them once.
            content = ("[Arena Desktop] Sub-agent delegation is now available in this chat:\n"
                       + delegate_section + "\nUser message:\n" + message)
            conv["delegate_sent"] = True
    sig_counts: dict = {}
    key_counts: dict = {}
    loop_notes: list = []
    for rnd in range(1, agent.MAX_ROUNDS + 1):
        out = yield from _turn_auto(client, content, conv)
        if out is None:
            break
        calls = {l: agent.parse_tool_calls(out[l]) for l in lanes}
        for l in lanes:
            total[l] += out[l]
        if not any(calls.values()) or _stopped():
            break
        # Soft anti-loop (v5.1): repeated calls are marked blocked and
        # answered with a warning during execution below - the task is
        # NOT stopped, the model just gets told to change approach.
        blocked: dict = {}  # id(call) -> repeat count
        for l in lanes:
            for call in calls[l]:
                try:
                    sig = json.dumps([l, call.get("name"), call.get("params") or {}],
                                     sort_keys=True, ensure_ascii=False)
                except (TypeError, ValueError):
                    sig = f"{l}:{call!r}"
                sig_counts[sig] = sig_counts.get(sig, 0) + 1
                if sig_counts[sig] >= 4:
                    blocked[id(call)] = max(blocked.get(id(call), 0), sig_counts[sig])
                cparams = call.get("params") or {}
                cname = call.get("name") or "tool"
                raw_target = (
                    cparams.get("path")
                    or cparams.get("pattern")
                    or (cparams.get("cmd") or "")[:40]
                    or cparams.get("name")
                    or cparams.get("ref")
                    or cparams.get("url")
                    or cparams.get("key")
                    or (str(cparams.get("todos") or "")[:80] if cname == "set_todos" else "")
                    or (str(cparams.get("text") or "")[:40] if cname.startswith("browser_") else "")
                )
                target_key = (l, cname, str(raw_target))
                key_counts[target_key] = key_counts.get(target_key, 0) + 1
                if key_counts[target_key] == 3:
                    loop_notes.append(
                        f"[Arena Desktop] Notice: you have called {target_key[1]} on "
                        f"'{target_key[2]}' three times. If it is not working, change "
                        "approach instead of repeating it.")
                elif key_counts[target_key] >= 5:
                    blocked[id(call)] = max(blocked.get(id(call), 0), key_counts[target_key])
        mode = _perm_mode()
        results = {}
        precomputed: dict = {}
        for l in lanes:
            results[l] = outcomes = []
            for call in calls[l]:
                if _stopped():
                    outcomes.append((call, "skipped: the user pressed Stop", ""))
                    continue
                pre = precomputed.pop(id(call), None)
                if pre is not None:
                    outcomes.append((call, pre["status"], pre["output"]))
                    conv.setdefault("tools", []).append(pre["step"])
                    yield _sse({"type": "tool_result", "model": l, "tool": "delegate_task",
                                "child_id": pre["step"].get("child_id"), "ok": pre["ok"],
                                "status": pre["status"], "output": (pre["output"] or "")[:4000]})
                    continue
                if id(call) in blocked:
                    info = {"tool": call["name"], "model": l, "inside": True,
                            "summary": f"{call['name']} (not run: repeated call)"}
                    yield _sse(dict(info, type="tool_call"))
                    n = blocked[id(call)]
                    ok, status = False, "blocked: repeated call"
                    output = (f"[Arena Desktop] This exact {call['name']} call was NOT run: "
                              f"you have already made it {n} times and the result will not "
                              "change. Stop repeating it - try a different approach, or "
                              "finish the task with what you already have.")
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": call["name"], "summary": info["summary"], "lane": l,
                         "diff": None, "ok": ok, "status": status})
                    yield _sse({"type": "tool_result", "model": l, "tool": call["name"],
                                "ok": ok, "status": status, "output": output[:4000]})
                    continue
                if call["name"] in ("ls", "search"):
                    # Diet (v5.1.5): the same listing/search repeated in one
                    # turn re-bills its whole output as context. Answer from
                    # cache until anything in this turn mutates files.
                    info = dict(tools[l].describe(call), model=l)
                    yield _sse(dict(info, type="tool_call"))
                    try:
                        out_key = json.dumps([l, call["name"], call.get("params") or {}],
                                             sort_keys=True, ensure_ascii=False)
                    except (TypeError, ValueError):
                        out_key = f"{l}:{call!r}"
                    cache = conv.setdefault("_output_cache", {})
                    answer = yield from _permit(mode, call["name"], info)
                    if answer != "allow":
                        ok, output = False, ""
                        status = ("blocked: plan mode is read-only" if mode == "plan"
                                  else "blocked by safety rules") if answer == "blocked" else "denied by the user"
                    elif out_key in cache:
                        ok, status = True, "ok"
                        output = ("[Arena Desktop] Same result as earlier in this turn - "
                                  "not repeated to save context. It has not changed since.")
                    else:
                        ok, output = tools[l].run(call)
                        status = "ok" if ok else "error"
                        if ok:
                            cache[out_key] = True
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": call["name"], "summary": info.get("summary"), "lane": l,
                         "diff": info.get("diff"), "ok": ok, "status": status})
                    yield _sse({"type": "tool_result", "model": l, "tool": call["name"],
                                "rel": info.get("rel"), "ok": ok, "status": status,
                                "output": (output or "")[:4000]})
                    continue
                if call["name"] in ("read_file", "read_files"):
                    rparams = call.get("params") or {}
                    if call["name"] == "read_files":
                        raw_paths = []
                        for key in ("paths", "files"):
                            chunk = str(rparams.get(key) or "")
                            raw_paths += [ln.strip() for ln in chunk.replace(",", "\n").splitlines() if ln.strip()]
                        for i in range(1, 7):
                            v = str(rparams.get(f"path{i}") or "").strip()
                            if v:
                                raw_paths.append(v)
                        if rparams.get("path"):
                            raw_paths.insert(0, str(rparams["path"]).strip())
                        paths = list(dict.fromkeys(raw_paths))[:8]
                    else:
                        paths = [str(rparams.get("path") or "").strip()]
                    ranged = {k: rparams[k] for k in ("start_line", "end_line") if rparams.get(k)}
                    described = [
                        tools[l].describe({"name": "read_file", "params": {"path": p or "."}})
                        for p in (paths or ["."])
                    ]
                    info = dict(described[0], model=l)
                    info["tool"] = call["name"]
                    all_inside = all(bool(d.get("inside", False)) for d in described)
                    info["inside"] = all_inside
                    if len(paths) > 1:
                        outside = [p for p, d in zip(paths, described, strict=True) if not d.get("inside", False)]
                        if outside:
                            info["summary"] = "Read (outside workspace: " + ", ".join(outside)[:120] + ")"
                            info["path"] = "\n".join(str(d.get("path") or p) for p, d in zip(paths, described, strict=True))[:800]
                        else:
                            info["summary"] = "Read " + ", ".join(paths)[:160]
                    yield _sse(dict(info, type="tool_call"))
                    if not paths or not paths[0]:
                        ok, status, output = False, "error", (
                            "read_files needs at least one path (one per line inside <paths>).")
                    else:
                        answer = yield from _permit(mode, "read_file", info)
                        if answer != "allow":
                            ok, output = False, ""
                            status = ("blocked: plan mode is read-only" if mode == "plan"
                                      else "blocked by safety rules") if answer == "blocked" else "denied by the user"
                        else:
                            cache = conv.setdefault("_read_cache", {})
                            segments = []
                            any_ok = False
                            for rel in paths:
                                try:
                                    target, _inside = tools[l].resolve(rel)
                                except Exception:
                                    target = None
                                sig = None
                                if target is not None:
                                    try:
                                        st = target.stat()
                                        sig = (st.st_mtime_ns, st.st_size)
                                    except OSError:
                                        sig = None
                                ckey = (l, str(target), str(ranged.get("start_line") or ""),
                                        str(ranged.get("end_line") or ""))
                                if sig is not None and cache.get(ckey) == sig:
                                    segments.append(f"== {rel} ==\n[unchanged since your last read - content not repeated]"
                                                    if len(paths) > 1 else
                                                    "[unchanged since your last read - content not repeated]")
                                    any_ok = True
                                    continue
                                sub = {"name": "read_file",
                                       "params": dict({"path": rel}, **(ranged if len(paths) == 1 else {}))}
                                sub_ok, sub_out = tools[l].run(sub)
                                if sub_ok and sig is not None:
                                    cache[ckey] = sig
                                any_ok = any_ok or sub_ok
                                segments.append(f"== {rel} ==\n{sub_out}" if len(paths) > 1 else sub_out)
                            ok = any_ok
                            status = "ok" if any_ok else "error"
                            output = "\n\n".join(segments)
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": call["name"], "summary": info.get("summary"), "lane": l,
                         "diff": None, "ok": ok, "status": status})
                    yield _sse({"type": "tool_result", "model": l, "tool": call["name"],
                                "rel": info.get("rel"), "ok": ok, "status": status,
                                "output": (output or "")[:4000]})
                    continue
                if call["name"] == "ask_user":
                    qparams = call.get("params") or {}
                    question = str(qparams.get("question") or "").strip()
                    options = [str(qparams.get(f"option{i}") or "").strip() for i in range(1, 5)]
                    options = [o for o in options if o][:4]
                    custom = str(qparams.get("custom") or "true").strip().lower() not in ("false", "no", "0")
                    info = {"tool": "ask_user", "model": l, "name": "Question",
                            "summary": "Question: " + (" ".join(question.split())[:120] or "…"),
                            "inside": True, "path": question[:400]}
                    yield _sse(dict(info, type="tool_call"))
                    answer_text = ""
                    if not question:
                        ok, status, output = False, "error", "ask_user needs a <question>."
                    else:
                        qid = generate_uuidv7()
                        parent_chat = getattr(_tl, "chat_id", None) or conv.get("chat_id")
                        with _questions_lock:
                            _QUESTIONS[qid] = {
                                "id": qid, "chat_id": parent_chat, "question": question,
                                "options": options, "custom": custom, "lane": l,
                                "subagent": (conv.get("chat_id") if conv.get("chat_id") != parent_chat else None),
                                "answer": None}
                        try:
                            yield _sse({"type": "question", "id": qid, "lane": l, "model": l,
                                        "question": question, "options": options, "custom": custom,
                                        "chat_id": parent_chat,
                                        "subagent": _QUESTIONS[qid]["subagent"]})
                            _notify("Arena Desktop", "The model is waiting for your answer.", "question")
                            answer_text = yield from _wait_for(lambda qid=qid: _question_answer(qid), QUESTION_TIMEOUT)
                        finally:
                            with _questions_lock:
                                _QUESTIONS.pop(qid, None)
                        yield _sse({"type": "question_done", "id": qid, "lane": l,
                                    "answer": answer_text or ""})
                        if answer_text:
                            ok, status, output = True, "ok", f'The user answered: "{answer_text}"'
                        else:
                            ok, status = False, "timeout"
                            output = ("The user did not answer in time. Proceed with your best "
                                      "judgment and state the assumption you made.")
                            answer_text = ""
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": "ask_user", "summary": info["summary"], "lane": l, "diff": None,
                         "ok": ok, "status": status, "question": question, "options": options,
                         "answer": answer_text})
                    yield _sse({"type": "tool_result", "model": l, "tool": "ask_user",
                                "ok": ok, "status": status, "output": (output or "")[:4000]})
                    continue
                if call["name"] == "propose_plan":
                    pparams = call.get("params") or {}
                    plan_text = str(pparams.get("plan") or pparams.get("content") or pparams.get("text") or "").strip()
                    first_line = " ".join((plan_text.splitlines() or [""])[0].split())[:120]
                    info = {"tool": "propose_plan", "model": l, "name": "Plan",
                            "summary": "Plan: " + (first_line or "\u2026"),
                            "inside": True, "path": plan_text[:400]}
                    yield _sse(dict(info, type="tool_call"))
                    answer_text = ""
                    if not plan_text:
                        ok, status, output = False, "error", "propose_plan needs a <plan> with the steps."
                    else:
                        qid = generate_uuidv7()
                        parent_chat = getattr(_tl, "chat_id", None) or conv.get("chat_id")
                        plan_options = ["Approve plan", "Cancel"]
                        with _questions_lock:
                            _QUESTIONS[qid] = {
                                "id": qid, "chat_id": parent_chat, "kind": "plan",
                                "question": "Proposed plan", "plan": plan_text[:4000],
                                "options": plan_options, "custom": True, "lane": l,
                                "subagent": (conv.get("chat_id") if conv.get("chat_id") != parent_chat else None),
                                "answer": None}
                        try:
                            yield _sse({"type": "question", "id": qid, "lane": l, "model": l,
                                        "kind": "plan", "question": "Proposed plan", "plan": plan_text[:4000],
                                        "options": plan_options, "custom": True,
                                        "chat_id": parent_chat,
                                        "subagent": _QUESTIONS[qid]["subagent"]})
                            _notify("Arena Desktop", "The model proposed a plan for your review.", "question")
                            answer_text = yield from _wait_for(lambda qid=qid: _question_answer(qid), QUESTION_TIMEOUT)
                        finally:
                            with _questions_lock:
                                _QUESTIONS.pop(qid, None)
                        yield _sse({"type": "question_done", "id": qid, "lane": l,
                                    "answer": answer_text or ""})
                        low = (answer_text or "").strip().lower()
                        if low == "approve plan":
                            ok, status = True, "approved"
                            output = ("The user approved your plan. Execute it now, step by step, "
                                      "keeping the set_todos checklist updated as you go.")
                        elif low == "cancel":
                            ok, status = False, "cancelled"
                            output = ("The user cancelled the plan. Make no changes; reply briefly "
                                      "and ask how they would like to proceed.")
                        elif answer_text:
                            ok, status = True, "revise"
                            output = (f'The user wants changes to the plan: "{answer_text}". '
                                      "Revise the plan accordingly and present it again with "
                                      "propose_plan - do not start editing yet.")
                        else:
                            ok, status = False, "timeout"
                            output = ("The user did not review the plan in time. Do not make changes; "
                                      "reply with the plan as plain text and finish.")
                            answer_text = ""
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": "propose_plan", "summary": info["summary"], "lane": l, "diff": None,
                         "ok": ok, "status": status, "plan": plan_text[:4000], "answer": answer_text})
                    yield _sse({"type": "tool_result", "model": l, "tool": "propose_plan",
                                "ok": ok, "status": status, "output": (output or "")[:4000]})
                    continue
                if call["name"] == "set_todos":
                    tparams = call.get("params") or {}
                    raw = str(tparams.get("todos") or tparams.get("items") or tparams.get("content") or "")
                    items = _parse_todos(raw)
                    done_n = sum(1 for it in items if it["status"] == "done")
                    info = {"tool": "set_todos", "model": l, "name": "Checklist",
                            "summary": f"Checklist: {done_n}/{len(items)} done",
                            "inside": True, "path": raw[:400]}
                    yield _sse(dict(info, type="tool_call"))
                    if not items:
                        ok, status, output = False, "error", (
                            "set_todos needs a <todos> list, one step per line: "
                            "[x] done, [~] in progress, [ ] pending.")
                    else:
                        ok, status = True, "ok"
                        output = f"Checklist updated: {done_n}/{len(items)} done."
                        conv["todos"] = items
                        yield _sse({"type": "todos", "lane": l, "model": l,
                                    "chat_id": conv.get("chat_id"), "items": items})
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": "set_todos", "summary": info["summary"], "lane": l, "diff": None,
                         "ok": ok, "status": status, "todos": items})
                    yield _sse({"type": "tool_result", "model": l, "tool": "set_todos",
                                "ok": ok, "status": status, "output": output})
                    continue
                if call["name"] == "delegate_task":
                    child_id = generate_uuidv7()
                    task_text = str((call.get("params") or {}).get("task") or "").strip()
                    info = {"tool": "delegate_task", "model": l, "name": "Sub-agent",
                            "summary": "Sub-agent: " + (" ".join(task_text.split())[:120] or "task"),
                            "child_id": child_id, "inside": True, "path": task_text[:400]}
                    yield _sse(dict(info, type="tool_call"))
                    if not conv.get("allow_delegate"):
                        ok, status = False, "error"
                        output = "delegate_task is not available inside a sub-agent; do the work directly."
                        extra = {"child_id": child_id}
                    else:
                        partner = _parallel_partner(calls[l], call, precomputed)
                        if partner is not None:
                            ok, status, output, extra = yield from _run_parallel_research(
                                client, conv, call, partner, l, child_id, precomputed)
                        else:
                            ok, status, output, extra = yield from _run_subagent_scheduled(client, conv, call, l, child_id)
                    outcomes.append((call, status, output))
                    if extra.get("mode") == "work":
                        conv.pop("_output_cache", None)  # child may have edited files
                    conv.setdefault("tools", []).append(
                        {"tool": "delegate_task", "summary": info["summary"], "lane": l,
                         "diff": None, "ok": ok, "status": status,
                         "child_id": extra.get("child_id"), "model": extra.get("model"),
                         "mode": extra.get("mode")})
                    yield _sse({"type": "tool_result", "model": l, "tool": "delegate_task",
                                "child_id": extra.get("child_id"), "ok": ok, "status": status,
                                "output": (output or "")[:4000]})
                    continue
                if call["name"] == "delete_subagent":
                    dparams = call.get("params") or {}
                    target_id = str(dparams.get("child_id") or dparams.get("chat_id")
                                    or dparams.get("id") or "").strip()
                    info = {"tool": "delete_subagent", "model": l, "name": "Sub-agent",
                            "summary": "Delete sub-agent chat", "child_id": target_id,
                            "inside": True, "path": target_id[:64]}
                    yield _sse(dict(info, type="tool_call"))
                    if not conv.get("allow_delegate"):
                        ok, status = False, "error"
                        output = "delete_subagent is not available inside a sub-agent."
                    elif not target_id or not _validate_chat_id(target_id):
                        ok, status = False, "error"
                        output = ("Pass the sub-agent chat id shown at the start of the "
                                  "delegate_task result: <child_id>...</child_id>.")
                    else:
                        child = _load_chat(target_id) or {}
                        if str(child.get("parent_id") or "") != str(conv.get("chat_id") or ""):
                            ok, status = False, "error"
                            output = ("That chat is not one of your sub-agents in this "
                                      "conversation, so it was not deleted.")
                        else:
                            ok, output = _delete_chat_everywhere(client, target_id, child)
                            status = "ok" if ok else "error"
                    outcomes.append((call, status, output))
                    conv.setdefault("tools", []).append(
                        {"tool": "delete_subagent", "summary": info["summary"], "lane": l,
                         "diff": None, "ok": ok, "status": status, "child_id": target_id})
                    yield _sse({"type": "tool_result", "model": l, "tool": "delete_subagent",
                                "child_id": target_id, "ok": ok, "status": status,
                                "output": (output or "")[:4000]})
                    if ok:
                        yield _sse({"type": "chats_changed"})
                    continue
                allowed = conv.get("allowed_tools")
                if allowed is not None and call["name"] not in allowed:
                    entry_ro = mcp_tools.get(call["name"])
                    mcp_read_only = bool(entry_ro and (entry_ro.get("annotations") or {}).get("readOnlyHint") is True)
                    if not mcp_read_only:
                        info = {"tool": call["name"], "model": l, "inside": True,
                                "summary": f"{call['name']} (read-only sub-agent)"}
                        yield _sse(dict(info, type="tool_call"))
                        ok, output = False, ""
                        status = "blocked: this sub-agent is read-only (research mode)"
                        outcomes.append((call, status, output))
                        conv.setdefault("tools", []).append(
                            {"tool": call["name"], "summary": info.get("summary"), "lane": l,
                             "diff": None, "ok": ok, "status": status})
                        yield _sse({"type": "tool_result", "model": l, "tool": call["name"],
                                    "ok": ok, "status": status, "output": ""})
                        continue
                mcp_entry = mcp_tools.get(call["name"])
                mcp_args = None
                mcp_error = None
                if mcp_entry:
                    try:
                        mcp_args = agent.coerce_mcp_arguments(call, mcp_entry.get("input_schema"))
                        args_display = json.dumps(mcp_args, ensure_ascii=False)[:4000]
                    except ValueError as e:
                        mcp_error = str(e)
                        args_display = str(call.get("params") or {})[:4000]
                    info = {
                        "tool": call["name"], "model": l, "mcp": True,
                        "server": mcp_entry["server"], "mcp_tool": mcp_entry["tool"],
                        "summary": f"MCP {mcp_entry['server']}: {mcp_entry['tool']}",
                        "rel": mcp_entry["server"], "path": args_display, "inside": False,
                    }
                else:
                    info = dict(tools[l].describe(call), model=l)
                yield _sse(dict(info, type="tool_call"))
                if mcp_entry:
                    if mcp_error:
                        ok, output, status = False, mcp_error, "error"
                    else:
                        annotations = mcp_entry.get("annotations") or {}
                        permission_tool = "read_file" if annotations.get("readOnlyHint") is True else "run_cmd"
                        answer = yield from _permit(mode, permission_tool, info)
                        if answer == "allow":
                            try:
                                output = CONNECTORS.call(call["name"], mcp_args or {})
                                ok = not str(output).startswith(("MCP Error:", "Error: MCP tool"))
                            except Exception as e:
                                ok, output = False, f"{type(e).__name__}: {e}"
                            status = "ok" if ok else "error"
                            if annotations.get("readOnlyHint") is not True:
                                conv.pop("_output_cache", None)
                        else:
                            ok, output = False, ""
                            status = ("blocked: plan mode is read-only" if mode == "plan" else "blocked by safety rules") \
                                if answer == "blocked" else "denied by the user"
                elif call["name"] not in permissions.KIND:
                    ok, output = tools[l].run(call, stop_event=getattr(_tl, "stop_event", None))
                    status = "error"
                else:
                    answer = yield from _permit(mode, call["name"], info)
                    if answer == "allow":
                        if call["name"] in ("write_file", "edit_file", "delete"):
                            _checkpoint_capture(conv, l, info)
                        ok, output = tools[l].run(call, stop_event=getattr(_tl, "stop_event", None))
                        status = "ok" if ok else "error"
                        if call["name"] == "run_cmd":
                            conv.pop("_output_cache", None)
                        if ok and call["name"] in ("write_file", "edit_file", "delete"):
                            _invalidate_read_cache(conv, info)
                    else:
                        ok, output = False, ""
                        status = ("blocked: plan mode is read-only" if mode == "plan" else "blocked by safety rules") \
                            if answer == "blocked" else "denied by the user"
                outcomes.append((call, status, output))
                conv.setdefault("tools", []).append({"tool": call["name"], "summary": info.get("summary"), "lane": l,
                                                     "diff": info.get("diff"), "ok": ok, "status": status})
                yield _sse({"type": "tool_result", "model": l, "tool": call["name"], "rel": info.get("rel"), "ok": ok,
                            "status": status, "output": (output or "")[:4000]})
        if _stopped():
            break
        if rnd == agent.MAX_ROUNDS:
            yield _sse({"type": "notice", "text": f"Stopped after {agent.MAX_ROUNDS} tool rounds. Send 'continue' to keep going."})
            break
        if dual:
            lane_dirs = {l: (tools[l].out or root) / agent.ARTIFACTS_DIR for l in lanes}
            content = agent.format_lane_results(results, artifact_dirs=lane_dirs)
        else:
            content = agent.format_results(results["a"], artifact_dir=root / agent.ARTIFACTS_DIR)
        if loop_notes:
            content += "\n" + "\n".join(loop_notes)
            loop_notes = []
        if rnd == agent.MAX_ROUNDS - 1:
            content += ("\n[Arena Desktop] You are near the tool-round limit for this "
                        "reply. Finish the current step now and answer with your final "
                        "summary; do not start new tool work.")
        for l in lanes:
            total[l] += "\n\n"
        yield _sse({"type": "round", "n": rnd + 1})
    # A model that only ever replied with tool tags (or whose final round
    # came back empty) must not leave a blank answer behind: say what was
    # done and how to continue, in the answer text itself.
    for l in lanes:
        used = [t.get("tool") for t in (conv.get("tools") or []) if t.get("lane") == l]
        if used and not agent.strip_tool_calls(total[l]).strip():
            names = ", ".join(dict.fromkeys(used))
            note = (f"The model finished without a final message after using tools ({names}). "
                    "Its changes are in the selected folder. Send 'continue' to ask it to finish or summarize.")
            prefix = "\n\n" if total[l].strip() else ""
            total[l] = total[l] + prefix + note
            yield _sse({"type": "text", "model": l, "text": prefix + note})
    return total


def _model_name(model_id):
    """Display name for a model id from the cached catalog (None when unknown)."""
    if not model_id:
        return None
    stack = [_catalog_models()]
    while stack:
        cur = stack.pop()
        if isinstance(cur, dict):
            if cur.get("model_id", cur.get("id")) == model_id and cur.get("name"):
                return cur["name"]
            stack.extend(v for v in cur.values() if isinstance(v, (dict, list)))
        elif isinstance(cur, list):
            stack.extend(cur)
    return None


# ---------- file attachments (Arena storage) ----------

_ATTACHMENT_EXT_MIME = {
    ".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
    ".webp": "image/webp", ".gif": "image/gif", ".pdf": "application/pdf",
    ".txt": "text/plain", ".md": "text/markdown", ".csv": "text/csv",
    ".html": "text/html", ".htm": "text/html", ".xml": "text/xml",
    ".css": "text/css", ".js": "text/javascript", ".mjs": "text/javascript",
    ".json": "application/json",
}


def _attachment_media_type(filename: str, declared: str) -> str:
    """Resolve a file's media type the way Arena's uploader does (extension wins for text kinds)."""
    ext = Path(filename or "").suffix.lower()
    by_ext = _ATTACHMENT_EXT_MIME.get(ext)
    declared = (declared or "").split(";", 1)[0].strip().lower()
    if by_ext and (not declared or declared in ("application/octet-stream", "text/plain")
                   or by_ext.startswith("text/") or by_ext == "application/json"):
        return by_ext
    return declared or by_ext or "application/octet-stream"


def _sniff_attachment_media_type(data: bytes) -> str | None:
    """Identify binary attachments from content, not from a spoofable name."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"%PDF-"):
        return "application/pdf"
    return None


def _prepare_image_upload(filename: str, media_type: str, data: bytes):
    """Validate and, only when needed, normalise an image before Arena storage.

    Returns ``(filename, media_type, data, metadata, error)``.  Ordinary PNG,
    JPEG and WebP screenshots are returned byte-for-byte.  A transcode is
    reserved for a wrong content-declared type, an EXIF rotation that Arena
    may ignore, colour modes many model gateways reject, an unsupported
    still-image format, or extreme dimensions.  Metadata is diagnostic only:
    format/dimensions/mode and reason codes, never file content or secrets.
    """
    sniffed = _sniff_attachment_media_type(data)
    if sniffed == "application/pdf":
        return filename, sniffed, data, {"format": "PDF", "normalized": False}, None
    if sniffed and sniffed.startswith("image/"):
        media_type = sniffed
    elif media_type.startswith("image/"):
        return filename, media_type, data, None, (
            "That file does not look like a supported PNG, JPEG, WebP or GIF image. "
            "Save the screenshot again in one of those formats and attach it.")
    else:
        return filename, media_type, data, None, None

    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except Exception:
        # Pillow is a packaged dependency, but do not make uploads unusable
        # in a source checkout where it has not been installed yet.
        return filename, media_type, data, {"normalized": False, "inspection": "unavailable"}, None

    ext_by_media = {"image/png": ".png", "image/jpeg": ".jpg", "image/webp": ".webp", "image/gif": ".gif"}
    try:
        with Image.open(io.BytesIO(data)) as image:
            image.load()
            fmt = (image.format or "").upper()
            width, height = image.size
            mode = image.mode or ""
            animated = bool(getattr(image, "is_animated", False) and getattr(image, "n_frames", 1) > 1)
            orientation = None
            try:
                orientation = image.getexif().get(274)
            except Exception:
                orientation = None
            meta = {
                "format": fmt or media_type.rsplit("/", 1)[-1].upper(),
                "width": width,
                "height": height,
                "mode": mode,
                "animated": animated,
                "normalized": False,
            }
            if animated:
                return filename, media_type, data, meta, None

            reasons = []
            if fmt not in {"PNG", "JPEG", "WEBP", "GIF"}:
                reasons.append("unsupported_format")
            if orientation not in (None, 1):
                reasons.append("exif_orientation")
            if mode in {"CMYK", "YCCK", "P", "PA", "LA", "La", "I", "I;16", "F"}:
                reasons.append("colour_mode")
            extreme = max(width, height) > 8192 or (width * height) > 50_000_000
            if extreme:
                reasons.append("extreme_dimensions")

            expected_ext = ext_by_media.get(media_type)
            current_ext = Path(filename or "").suffix.lower()
            if expected_ext and current_ext not in ({".jpg", ".jpeg"} if expected_ext == ".jpg" else {expected_ext}):
                filename = f"{Path(filename or 'image').stem or 'image'}{expected_ext}"
                meta["filename_corrected"] = True
            if not reasons:
                return filename, media_type, data, meta, None

            prepared = ImageOps.exif_transpose(image)
            if "transparency" in prepared.info and prepared.mode == "P":
                prepared = prepared.convert("RGBA")
            elif prepared.mode in {"CMYK", "YCCK"} or prepared.mode in {"P", "PA", "I", "I;16", "F"}:
                prepared = prepared.convert("RGB")
            elif prepared.mode in {"LA", "La"}:
                prepared = prepared.convert("RGBA")
            if extreme:
                prepared.thumbnail((4096, 4096), Image.Resampling.LANCZOS)

            use_jpeg = fmt == "JPEG" and prepared.mode not in {"RGBA", "LA", "PA"}
            output = io.BytesIO()
            if use_jpeg:
                if prepared.mode != "RGB":
                    prepared = prepared.convert("RGB")
                prepared.save(output, format="JPEG", quality=92, optimize=True)
                media_type = "image/jpeg"
                out_ext = ".jpg"
            else:
                prepared.save(output, format="PNG", optimize=True)
                media_type = "image/png"
                out_ext = ".png"
            filename = f"{Path(filename or 'image').stem or 'image'}{out_ext}"
            meta.update({"normalized": True, "reasons": reasons,
                         "output_width": prepared.width, "output_height": prepared.height,
                         "output_mode": prepared.mode})
            return filename, media_type, output.getvalue(), meta, None
    except UnidentifiedImageError:
        return filename, media_type, data, None, (
            "That image could not be read. Save it again as PNG or JPEG and attach the new file.")
    except Exception:
        return filename, media_type, data, None, (
            "That image appears to be damaged or uses an unsupported encoding. "
            "Save it again as PNG or JPEG and attach the new file.")


def _validate_upload(kind: str, media_type: str, size: int, modality: str) -> str | None:
    """Mirror Arena's attachment rules; returns a friendly refusal or None."""
    if kind == "agent":
        if media_type not in contracts.AGENT_ATTACHMENT_MIME_TYPES:
            return ("Agent Mode accepts PNG, WebP, JPEG, GIF, PDF, TXT, MD, CSV, HTML, XML, CSS, JS and JSON files.")
        if media_type == "application/pdf" and size > contracts.AGENT_PDF_MAX_BYTES:
            return "PDF files can be up to 10 MB in Agent Mode."
        if size > contracts.AGENT_ATTACHMENT_MAX_BYTES:
            return "Files can be up to 25 MB in Agent Mode."
        return None
    if media_type not in contracts.EVAL_ATTACHMENT_MIME_TYPES:
        return ("This mode accepts PNG, JPEG, WebP and PDF files. "
                "Agent Mode accepts more file types.")
    limit = (contracts.VIDEO_ATTACHMENT_MAX_BYTES if modality == "video"
             else contracts.EVAL_ATTACHMENT_MAX_BYTES)
    if size > limit:
        return f"Files can be up to {limit // (1024 * 1024)} MB here."
    return None


def _storage_put(upload_url: str, data: bytes, media_type: str) -> str | None:
    """PUT bytes to Arena's presigned storage URL; returns an error or None."""
    try:
        resp = requests.put(upload_url, data=data,
                            headers={"Content-Type": media_type}, timeout=180)
    except requests.RequestException as e:
        _tl.upload_storage_status = 0
        # Request exception strings can embed the presigned URL.  Surface the
        # failure class only; diagnostics keeps status/stage separately.
        return f"Upload failed ({type(e).__name__}). Check the connection and try again."
    _tl.upload_storage_status = resp.status_code
    if resp.status_code not in (200, 201, 204):
        return f"Arena storage refused the upload (HTTP {resp.status_code})."
    return None


@app.route("/api/uploads", methods=["POST"])
def api_uploads():
    """Upload one attachment to Arena's storage, exactly like arena.ai's composer.

    kind=evaluation: presigned PUT + signed read URL -> {name, contentType, url}.
    kind=agent: content-addressed PUT -> {filename, mediaType, url} where url
    is Arena's /api/chat/workspace/cas/user/<sha256> path the Agent reads.
    """
    kind = (request.form.get("kind") or "evaluation").strip().lower()
    if kind not in ("evaluation", "agent"):
        kind = "evaluation"
    modality = (request.form.get("modality") or "").strip().lower()
    upload = request.files.get("file")
    diag = {
        "id": uuid.uuid4().hex[:10],
        "kind": kind,
        "app_mode": request.form.get("app_mode") or "",
        "modality": modality,
        "source": request.form.get("source") or "",
        "attempt": request.form.get("attempt") or 1,
        "declared_type": (upload.mimetype or "") if upload is not None else "",
        "extension": Path(upload.filename or "").suffix if upload is not None else "",
    }

    def fail(stage, status, code, message, arena_status=None, storage_status=None):
        entry = _record_upload_diagnostic(
            diag, stage=stage, outcome="error", http_status=status, code=code,
            arena_status=arena_status, storage_status=storage_status)
        return jsonify({"error": message, "code": code,
                        "diagnostic_id": entry["id"], "stage": stage}), status

    def succeed(payload, arena_status=None, storage_status=None):
        entry = _record_upload_diagnostic(
            diag, stage="complete", outcome="ok", http_status=200, code="ok",
            arena_status=arena_status, storage_status=storage_status)
        payload = dict(payload)
        payload["diagnostic_id"] = entry["id"]
        payload["stage"] = "complete"
        return jsonify(payload)

    client = get_client()
    if not _signed_in_somewhere(client):
        return fail("auth", 401, "auth", "Not signed in. Press Sign in first.")
    if upload is None:
        return fail("received", 400, "bad_request", "No file was sent.")
    filename = Path(upload.filename or "file").name or "file"
    # Cap in-memory read before validation so a multi-GB upload cannot OOM the process.
    _upload_read_cap = 30 * 1024 * 1024
    data = upload.read(_upload_read_cap + 1)
    if len(data) > _upload_read_cap:
        return fail("validate", 400, "unsupported_attachment",
                    "That file is too large (maximum 25 MB).")
    diag["bytes_in"] = len(data)
    diag["bytes_out"] = len(data)
    diag["detected_type"] = _sniff_attachment_media_type(data) or ""
    if not data:
        return fail("sniff", 400, "bad_request", "That file is empty.")
    media_type = _attachment_media_type(filename, upload.mimetype or "")
    diag["resolved_type"] = media_type
    filename, media_type, data, image_meta, preparation_error = _prepare_image_upload(filename, media_type, data)
    diag["resolved_type"] = media_type
    diag["bytes_out"] = len(data)
    diag["image"] = image_meta
    if preparation_error:
        return fail("prepare", 400, "invalid_image", preparation_error)
    refusal = _validate_upload(kind, media_type, len(data), modality)
    if refusal:
        return fail("validate", 400, "unsupported_attachment", refusal)
    if kind == "agent":
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).decode().rstrip("=")
        minted, error, arena_status = _arena_post_json(
            contracts.PATHS["storage_agent_upload_url"],
            {"hash": digest, "contentType": media_type, "size": len(data)}, timeout=60)
        if error or not isinstance(minted, dict) or not minted.get("uploadUrl"):
            return fail("mint_upload", 502, "arena_upload",
                        error or "Arena did not accept the file.", arena_status=arena_status)
        _tl.upload_storage_status = None
        put_error = _storage_put(minted["uploadUrl"], data, media_type)
        storage_status = getattr(_tl, "upload_storage_status", None)
        if put_error:
            return fail("storage_put", 502, "arena_upload", put_error,
                        arena_status=arena_status, storage_status=storage_status)
        return succeed({"ok": True, "kind": "agent", "filename": filename, "mediaType": media_type,
                        "contentType": media_type, "name": filename,
                        "url": f"/api/chat/workspace/cas/user/{digest}",
                        "size": len(data), "hash": digest, "image": image_meta},
                       arena_status=arena_status, storage_status=storage_status)
    minted, error, arena_status = _arena_post_json(
        contracts.PATHS["storage_upload_url"],
        {"fileName": filename, "contentType": media_type}, timeout=60)
    if error or not isinstance(minted, dict) or not minted.get("uploadUrl") or not minted.get("key"):
        return fail("mint_upload", 502, "arena_upload",
                    error or "Arena did not accept the file.", arena_status=arena_status)
    _tl.upload_storage_status = None
    put_error = _storage_put(minted["uploadUrl"], data, media_type)
    storage_status = getattr(_tl, "upload_storage_status", None)
    if put_error:
        return fail("storage_put", 502, "arena_upload", put_error,
                    arena_status=arena_status, storage_status=storage_status)
    signed, error, signed_status = _arena_post_json(
        contracts.PATHS["storage_signed_url"], {"key": minted["key"]}, timeout=60)
    if error or not isinstance(signed, dict) or not signed.get("url"):
        return fail("signed_url", 502, "arena_upload",
                    error or "Arena did not return a file link.",
                    arena_status=signed_status, storage_status=storage_status)
    return succeed({"ok": True, "kind": "evaluation", "name": filename, "filename": filename,
                    "contentType": media_type, "mediaType": media_type,
                    "url": signed["url"], "size": len(data), "image": image_meta},
                   arena_status=signed_status, storage_status=storage_status)


def _request_attachments(data: dict, native_agent_files: bool):
    """Sanitize client-supplied attachments into wire shape for this turn.

    Returns (attachments, error). Evaluation entries are experimental
    attachments {name, contentType, url}; native Agent entries are file
    parts {filename, mediaType, url} handled by native_agent.user_message.
    """
    raw = data.get("attachments") if isinstance(data.get("attachments"), list) else []
    out = []
    total = 0
    for item in raw[:contracts.AGENT_ATTACHMENTS_MAX_PER_TURN]:
        if not isinstance(item, dict):
            continue
        url = item.get("url")
        name = str(item.get("name") or item.get("filename") or "file")[:200]
        media = str(item.get("contentType") or item.get("mediaType") or "").split(";", 1)[0].strip().lower()
        try:
            size = int(item.get("size") or 0)
        except (TypeError, ValueError):
            size = 0
        if not isinstance(url, str) or not url or not media:
            return None, "One attachment is missing its upload link. Remove it and attach the file again."
        total += max(0, size)
        if native_agent_files:
            out.append({"filename": name, "mediaType": media, "url": url, "size": size})
        else:
            out.append({"name": name, "contentType": media, "url": url, "size": size})
    if native_agent_files and total > contracts.AGENT_ATTACHMENTS_MAX_BYTES_PER_TURN:
        return None, "Agent Mode accepts up to 50 MB of files per message."
    return out, None


@app.route("/api/chat", methods=["POST"])
def api_chat():
    # Selection resolution still touches a few module-level Fields, so the
    # short synchronous setup is serialized; the returned SSE generators
    # then run fully in parallel, one thread per chat.
    with _chat_setup_lock:
        return _api_chat_impl()


GOOGLE_ENGINE = None  # set by desktop.py: the google.com WebView driver
GOOGLE_ACCOUNTS_FILE = lambda: CHATS_DIR.parent / "google_accounts.json"  # type: ignore[assignment]


@_diag_trace
def _google_engine():
    """The Google driver, or None in a build without the desktop windows."""
    return GOOGLE_ENGINE

_GOOGLE_HTTP_ACCOUNT = {"key": None, "at": 0.0, "info": None}
_GOOGLE_ACCOUNT_TTL = 45.0  # seconds: a status poll must not hammer Google


_GOOGLE_JAR_LOCK = threading.Lock()
_GOOGLE_JAR_STALLED_AT = 0.0
_GOOGLE_JAR_STALL_COOLDOWN = 20.0


@_diag_trace
def _google_current_cookie() -> str:
    """The cookie header of the Google account in use, or "" when none."""
    global _GOOGLE_JAR_STALLED_AT
    store = _google_accounts_load()
    record = None
    for acc in store.get("accounts") or []:
        if isinstance(acc, dict) and acc.get("id") == store.get("current"):
            record = acc
            break
    if record is not None and not record.get("cookie"):
        # The account was saved by a path that failed to export the jar. The
        # window may still hold the session, so take it from there once and
        # write it back — otherwise every send and every history refresh says
        # "no Google session" while the person is visibly signed in.
        engine = _google_engine()
        if (engine is not None and getattr(engine, "window", None) is not None
                and not getattr(engine, "quiet_now", lambda: False)()
                and (time.monotonic() - _GOOGLE_JAR_STALLED_AT) >= _GOOGLE_JAR_STALL_COOLDOWN
                and _GOOGLE_JAR_LOCK.acquire(blocking=False)):
            try:
                _jar_box: dict = {}

                def _read_jar():
                    try:
                        _jar_box["jar"] = engine.cookies(tries=1)
                    except Exception:
                        _jar_box["jar"] = ""

                _t = threading.Thread(target=_read_jar, daemon=True, name="google-jar")
                _t.start()
                _t.join(2.5)
                jar = _jar_box.get("jar", "")
                if _t.is_alive():
                    _GOOGLE_JAR_STALLED_AT = time.monotonic()
                    LOG.info("google current cookie: jar read stalled; skipping")
                    jar = ""
                if jar:
                    record["cookie"] = jar
                    _google_accounts_save(store)
                    LOG.info("google account %s: cookie recovered from the window",
                             record.get("id"))
            finally:
                _GOOGLE_JAR_LOCK.release()
    accounts = [a for a in (store.get("accounts") or [])
                if isinstance(a, dict) and a.get("cookie")]
    if not accounts:
        return ""
    current = store.get("current")
    for acc in accounts:
        if acc.get("id") == current:
            return str(acc.get("cookie") or "")
    return str(accounts[0].get("cookie") or "")


@_diag_trace
def _google_http_client(hl: str = "", cookie: str = ""):
    """A ready HTTP transport, or None when there is no usable session."""
    raw = cookie or _google_current_cookie()
    if not raw:
        return None
    client_cls = getattr(google_http, "GoogleHTTP", None)
    if client_cls is None:
        return None
    try:
        return client_cls(raw, hl=(hl or str(_google_prefs().get("hl") or "en")))
    except google_http.GoogleHTTPError:
        return None


@_diag_trace
def _google_http_account(cookie: str = "") -> dict:
    """Who Google says is signed in, over HTTP, cached for a few seconds."""
    raw = cookie or _google_current_cookie()
    if not raw:
        return {}
    key = (hash(raw), )
    now = time.time()
    cache = _GOOGLE_HTTP_ACCOUNT
    if cache.get("key") == key and now - float(cache.get("at") or 0) < _GOOGLE_ACCOUNT_TTL:
        return dict(cache.get("info") or {})
    client = _google_http_client(cookie=raw)
    if client is None:
        return {}
    try:
        info = client.account()
    except google_http.GoogleHTTPError as exc:
        LOG.info("google http account check failed: %s", exc.code)
        return {}
    except Exception:
        LOG.exception("google http account check crashed")
        return {}
    _GOOGLE_HTTP_ACCOUNT.update({"key": key, "at": now, "info": dict(info)})
    return info


# --- Supervisor mode -------------------------------------------------------
# Google AI mode has no tool protocol, and Google refuses prompts that try to
# install one. So the protocol lives on the *executor* side:
# an Arena Agent chat receives Google's answer as a brief and reports back with
# "ASK:" lines when it needs material only the planner can supply.
_ASK_RE = re.compile(r"^[ \t]*ASK(?:-PLANNER)?[ \t]*:[ \t]*(.+?)[ \t]*$", re.MULTILINE | re.IGNORECASE)


def _supervisor_questions(text: str) -> list:
    """The questions an executor asked its planner, in order."""
    return [m.group(1).strip() for m in _ASK_RE.finditer(text or "") if m.group(1).strip()]


def _supervisor_strip_asks(text: str) -> str:
    cleaned = _ASK_RE.sub("", text or "")
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _supervisor_brief(user_message: str, brief: str, workspace: str, step: int,
                      steps: int, ru: bool = True) -> str:
    """The executor's standing orders: do exactly this, invent nothing."""
    if ru:
        head = (
            "[Arena Desktop · режим руководителя]\n"
            "Ты — исполнитель. Руководитель (Google AI mode) уже составил план, "
            "твоя работа — выполнить его на этом компьютере и вернуть результат. "
            "Не придумывай новых задач и не меняй план по своему желанию.\n\n"
            f"Запрос человека: {user_message}\n\n"
            f"Указание руководителя:\n{brief[:6000]}\n\n"
        )
        rules = (
            f"Рабочая папка: {workspace or 'не выбрана'}.\n"
            "Правила:\n"
            "1. Делай ровно то, что просит руководитель, и ничего сверх этого.\n"
            "2. Если для работы не хватает материала, который может дать только "
            "руководитель (текст, данные, решение), не выдумывай его: последней "
            "строкой ответа напиши «ASK: <вопрос>» и останови работу.\n"
            "3. Если всё сделано, верни короткий отчёт: что сделано, где лежит "
            "результат, что осталось спорным. Без «ASK» в этом случае.\n"
        )
    else:
        head = (
            "[Arena Desktop · supervisor mode]\n"
            "You are the executor. The planner (Google AI mode) has already written "
            "the plan; your job is to carry it out on this computer and report back. "
            "Do not invent extra work and do not change the plan on your own.\n\n"
            f"The person's request: {user_message}\n\n"
            f"The planner's instruction:\n{brief[:6000]}\n\n"
        )
        rules = (
            f"Working folder: {workspace or 'not chosen'}.\n"
            "Rules:\n"
            "1. Do exactly what the planner asks, nothing beyond it.\n"
            "2. If you lack material only the planner can supply (text, data, a "
            "decision), do not make it up: end your reply with a line "
            "«ASK: <question>» and stop.\n"
            "3. When the work is done, return a short report: what was done, where "
            "the result is, what is still uncertain. No «ASK» in that case.\n"
        )
    if step > 0:
        head += (f"(Итерация {step + 1} из {steps}.)\n" if ru else
                 f"(Iteration {step + 1} of {steps}.)\n")
    return head + rules


def _supervisor_followup(questions: list, answers: str, ru: bool = True) -> str:
    q = "; ".join(questions)[:600]
    if ru:
        return ("[Руководитель] Ответ на твой вопрос: " + q + "\n\n" + answers[:4000] +
                "\n\nПродолжай работу. Если снова чего-то не хватает — снова напиши "
                "«ASK: <вопрос>» последней строкой.")
    return ("[Planner] Answer to your question: " + q + "\n\n" + answers[:4000] +
            "\n\nContinue the work. If something is still missing, end with "
            "«ASK: <question>» again.")


def _supervisor_conv(chat_id: str, title: str) -> dict:
    """The agent conversation an executor chat runs in (same shape as Agent mode)."""
    return {
        "eval_id": None, "new": True, "mode": contracts.api_mode("agent"),
        "modality": contracts.api_modality("text"), "model_a": None, "model_b": None,
        "chat_id": chat_id, "title": title, "auto_model": True,
        "reasoning": {"a": "", "b": ""}, "lane_errors": {"a": [], "b": []},
        "attachments": None, "guide_sent": False, "mcp_guide_hash": None,
        "memory_hash": None, "delegate_sent": False, "previews": set(),
        "mirror_ok": True, "tools": [], "permission_mode": _perm_mode(),
    }


def _supervisor_run(client, google_chat_id: str, title: str, user_message: str,
                    brief: str, steps: int, planner, ru: bool = True):
    """Drive one Arena Agent chat as the executor; returns (report, chat_id)."""
    steps = max(1, min(int(steps or 4), 12))
    executor_id = str(uuid.uuid4())
    exec_title = ("Supervisor · " + (title or "Google AI mode task"))[:80]
    _save_chat(executor_id, title=exec_title, messages=[], mode="agent",
               modality="text", source="arena", supervisor_of=google_chat_id)
    conv = _supervisor_conv(executor_id, exec_title)
    workspace = str(_chosen_ws() or "")
    yield _sse({"type": "supervisor", "state": "started", "chat_id": executor_id,
                "title": exec_title, "steps": steps})
    instruction = _supervisor_brief(user_message, brief, workspace, 0, steps, ru)
    if _memory_enabled():
        block, mem_hash = _memory_block(_chosen_ws(), exclude_chat_id=(executor_id, google_chat_id))
        if block:
            instruction = block + instruction
            conv["memory_hash"] = mem_hash
    history = []
    report = ""
    raw = ""
    for step in range(steps):
        out = yield from _agent_run(client, instruction, conv)
        raw = (out or {}).get("a") or ""
        questions = _supervisor_questions(raw)
        clean = _supervisor_strip_asks(raw)
        history.append({"role": "assistant", "text": clean})
        if questions and step + 1 < steps and planner is not None:
            yield _sse({"type": "supervisor", "state": "asking",
                        "question": "; ".join(questions)[:400], "step": step + 1})
            answer_text = ""
            try:
                answer_text = (planner.ask("; ".join(questions)) or {}).get("text") or ""
            except Exception as exc:  # the planner being down must not lose the work
                LOG.info("supervisor: planner did not answer: %s", exc)
            if not answer_text:
                yield _sse({"type": "notice", "level": "warn",
                            "text": "Google AI mode did not answer the executor's question; "
                                    "finishing with what is already done."})
                report = clean
                break
            yield _sse({"type": "supervisor", "state": "answer",
                        "text": answer_text[:1500]})
            instruction = _supervisor_followup(questions, answer_text, ru)
            history.append({"role": "assistant", "text": "ASK: " + "; ".join(questions)})
            history.append({"role": "user", "text": answer_text})
            conv["guide_sent"] = True  # the executor already knows the tool protocol
            try:
                _save_chat(executor_id, title=exec_title, messages=history, mode="agent",
                           modality="text", source="arena", supervisor_of=google_chat_id)
            except Exception:
                LOG.exception("supervisor: saving the executor chat failed")
            continue
        report = clean or raw
        break
    if not report:
        report = _supervisor_strip_asks(raw)
    history.append({"role": "assistant", "text": report})
    try:
        _save_chat(executor_id, title=exec_title, messages=history, mode="agent",
                   modality="text", source="arena", supervisor_of=google_chat_id)
    except Exception:
        LOG.exception("supervisor: saving the executor chat failed")
    yield _sse({"type": "supervisor", "state": "done", "chat_id": executor_id,
                "title": exec_title, "report": report[:4000]})
    return report, executor_id


_GOOGLE_CONTEXT_CHARS = 1400  # how much of the previous answer rides along


def _google_plain(text: str) -> str:
    """Markdown → one line, so a follow-up can quote the previous answer."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text or "")
    text = re.sub(r"[*_`#>]+", "", text)
    return " ".join(text.split())


def _google_compose_query(message: str, history: list, hl: str = "ru") -> str:
    """Carry the thread Google will not remember itself.

    AI mode keeps conversations on Google's side, but continuing one needs
    one-shot tokens that cannot be replayed (see HANDOFF.md). So a follow-up is
    sent as a single query that quotes the previous exchange — otherwise
    "а подробнее?" has nothing to attach to.
    """
    pairs = [m for m in (history or [])
             if isinstance(m, dict) and m.get("role") in ("user", "assistant")
             and str(m.get("text") or "").strip()]
    if not pairs:
        return message
    ru = str(hl or "").lower().startswith("ru")
    head = "Продолжение диалога в режиме ИИ." if ru else "Continuing a conversation."
    ask = "Новый вопрос" if ru else "New question"
    q_label = "Вопрос" if ru else "Question"
    a_label = "Ответ" if ru else "Answer"
    parts = []
    budget = _GOOGLE_CONTEXT_CHARS
    for item in pairs[-2:]:
        text = _google_plain(item.get("text"))
        if len(text) > budget:
            text = text[:budget].rsplit(" ", 1)[0] + "…"
        parts.append(f"{q_label if item.get('role') == 'user' else a_label}: {text}")
        budget -= len(text)
        if budget < 200:
            break
    if not parts:
        return message
    return head + "\n" + "\n".join(parts) + f"\n\n{ask}: " + message


def _google_forget_account_cache():
    _GOOGLE_HTTP_ACCOUNT.update({"key": None, "at": 0.0, "info": None})


def _google_prefs() -> dict:
    """Settings that belong to Google AI mode alone."""
    cfg = load_config()
    prefs = cfg.get("google_prefs")
    base = {"hl": "en", "show_window": False, "keep_citations": True,
            "supervisor": False, "supervisor_steps": 6}
    if isinstance(prefs, dict):
        base.update({k: prefs[k] for k in base if k in prefs})
        for key in ("hl", "show_window", "keep_citations", "supervisor", "supervisor_steps"):
            if key in prefs:
                base[key] = prefs[key]
    return base


def _google_save_prefs(patch: dict) -> dict:
    prefs = _google_prefs()
    for key in ("hl", "show_window", "keep_citations", "supervisor", "supervisor_steps"):
        if key in patch:
            if key == "supervisor_steps":
                try:
                    prefs[key] = max(1, min(int(patch[key]), 12))
                except (TypeError, ValueError):
                    continue
            elif key == "supervisor":
                prefs[key] = bool(patch[key])
            else:
                prefs[key] = patch[key]
    cfg = load_config()
    cfg["google_prefs"] = prefs
    save_config(cfg)
    return prefs


_google_accounts_lock = threading.RLock()


def _google_accounts_load() -> dict:
    with _google_accounts_lock:
        path = GOOGLE_ACCOUNTS_FILE()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("accounts"), list):
                accounts = []
                for raw in data["accounts"]:
                    if not isinstance(raw, dict):
                        continue
                    rec = dict(raw)
                    ck = rec.get("cookie")
                    if isinstance(ck, str) and ck:
                        decoded = crypto.decode_cookie(ck) or ""
                        rec["cookie"] = decoded
                        if not decoded:
                            # Preserve unreadable ciphertext at rest so transient keyring errors never wipe sessions.
                            rec["_protected_cookie"] = ck
                    accounts.append(rec)
                return {"current": data.get("current"), "accounts": accounts}
        except (OSError, ValueError):
            pass
        return {"current": None, "accounts": []}


def _google_accounts_save(store: dict):
    with _google_accounts_lock:
        path = GOOGLE_ACCOUNTS_FILE()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            encoded = {"current": store.get("current"), "accounts": []}
            for raw in (store.get("accounts") or []):
                if not isinstance(raw, dict):
                    continue
                rec = dict(raw)
                protected = rec.pop("_protected_cookie", None)
                ck = rec.get("cookie")
                if isinstance(ck, str) and ck:
                    rec["cookie"] = crypto.protect_text(ck)
                elif protected:
                    rec["cookie"] = protected
                encoded["accounts"].append(rec)
            payload = json.dumps(encoded, ensure_ascii=False, indent=1)
            atomic_write_text(path, payload, mode=0o600)
        except OSError:
            LOG.exception("could not save google accounts")


GOOGLE_AUTH_COOKIES = ("SID", "HSID", "SSID", "APISID", "SAPISID",
                        "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PAPISID",
                        "__Secure-3PAPISID", "OSID")


def _google_cookie_pairs(raw: str) -> list:
    pairs = []
    for chunk in str(raw or "").split(";"):
        chunk = chunk.strip()
        if "=" in chunk:
            name, value = chunk.split("=", 1)
            name = name.strip()
            if name and " " not in name:
                pairs.append((name, value.strip()))
    return pairs


def _google_has_auth_cookie(raw: str) -> bool:
    """A real Google session carries at least one httpOnly auth cookie."""
    names = {name for name, _ in _google_cookie_pairs(raw)}
    return bool(names & set(GOOGLE_AUTH_COOKIES))


def _google_store_account(info: dict, added_by: str, cookie: str = "") -> dict:
    """Save a Google identity that was actually verified on the page."""
    email = str((info or {}).get("email") or "").strip()
    name = str((info or {}).get("name") or "").strip() or email
    if not email and cookie:
        # The window proved the session by its cookies but the page did not
        # name the person; ask Google directly so the card is not "email: ''".
        try:
            email = str((google_http.GoogleHTTP(cookie=cookie).account() or {}).get("email") or "")
            name = name or email
        except Exception:
            LOG.info("google account email lookup failed; keeping the session")
    with _google_accounts_lock:
        store = _google_accounts_load()
        record = next((a for a in store["accounts"]
                       if email and str(a.get("email") or "").lower() == email.lower()), None)
        if record is None:
            record = {"id": "google-" + uuid.uuid4().hex[:10], "created_at": time.time()}
            store["accounts"].append(record)
        record.update({"email": email, "name": name, "added_by": added_by,
                       "verified": True, "verified_at": time.time()})
        if cookie:
            record["cookie"] = cookie
        else:
            # Never lose a working session to a silent export failure: keep the
            # cookie this account already had instead of overwriting it with "".
            LOG.info("google account %s saved without a cookie (had one: %s)",
                     record.get("id"), bool(record.get("cookie")))
        # An account with no cookie cannot answer anything, so it must not become
        # the one in use while another account still has a session.
        has_any_cookie = bool(record.get("cookie"))
        if has_any_cookie or not any(a.get("cookie") for a in store["accounts"]):
            store["current"] = record["id"]
        _google_accounts_save(store)
        return dict(record)


def _google_on_signed_in(info: dict) -> None:
    """Called by the window watcher the moment Google reports a session.

    The cookie jar is taken out of the window here: everything after sign-in
    runs over plain HTTPS, and an account saved without its cookies is exactly
    the broken state where the app "knows" the email but cannot ask anything.
    """
    engine = _google_engine()
    cookie = ""
    if engine is not None:
        # Read the jar while the page is still live and keep trying: WebView2
        # writes the session cookies a moment after the sign-in page settles,
        # and one early read used to save the account with no session at all
        # ("cookies: no" in the log), after which every request failed.
        for _attempt in range(4):
            try:
                cookie = engine.cookies(tries=1)
            except Exception:
                LOG.exception("google window cookie export failed")
            if cookie:
                break
            time.sleep(0.7)
        if cookie and not _google_has_auth_cookie(cookie):
            LOG.info("google window jar has no auth cookie yet; waiting once more")
            time.sleep(1.2)
            try:
                again = engine.cookies(tries=1)
                if again:
                    cookie = again
            except Exception:
                LOG.exception("google window cookie re-export failed")
    try:
        _google_store_account(info, "window", cookie=cookie)
        LOG.info("google account verified in the window: %s (cookies: %s)",
                 info.get("email"), "yes" if cookie else "no")
        if cookie:
            LOG.info("google window cookies exported: %d bytes", len(cookie))
        else:
            LOG.info("google window exported no cookies: the HTTPS transport "
                     "will not answer for this session")
    except Exception:
        LOG.exception("google account save failed")
    if engine is not None:
        try:
            # A single-use window is *closed*, not hidden: its profile is
            # deleted, so the next sign-in starts from nothing. A persistent
            # one is only hidden -- the person may still be looking at it.
            closer = getattr(engine, "close_sign_in_window", None)
            if callable(closer):
                closer()
            else:
                engine.hide()  # the window has done its job
        except Exception:
            LOG.exception("google window close failed")


def _google_watching() -> bool:
    watch = getattr(_google_engine(), "_watch_stop", None)
    try:
        return bool(watch is not None and not watch.is_set())
    except Exception:
        return False


def _google_accounts_public() -> list:
    store = _google_accounts_load()
    out = []
    for acc in store.get("accounts") or []:
        if not isinstance(acc, dict):
            continue
        out.append({
            "id": acc.get("id"),
            "email": acc.get("email") or "",
            "name": acc.get("name") or "",
            "provider": "google",
            "added_by": acc.get("added_by") or "cookies",
            "has_cookie": bool(acc.get("cookie")),
            "current": acc.get("id") == store.get("current"),
            "expired": bool(acc.get("expired")),
            # Why it is marked: something a person can act on, not "error".
            "expired_reason": acc.get("expired_reason") or "",
            "expired_at": acc.get("expired_at") or 0,
        })
    return out


def _google_account_state() -> dict:
    """Public accounts plus the verdict on the one in use.

    arena.ai answers the same question with ``status.session_error``; the
    Google track needs the equivalent so the profile button can say the
    session died instead of pretending everything is fine.
    """
    accounts = _google_accounts_public()
    current = next((a for a in accounts if a.get("current")), None)
    return {
        "accounts": accounts,
        "session_expired": bool(current and current.get("expired")),
        "session_reason": (current or {}).get("expired_reason") or "",
        "current_account": (current or {}).get("email") or "",
    }


def _google_flag_account(acc_id: str, reason: str = "", ok: bool = False) -> None:
    """Mark the account in use as expired (or clear the mark) on disk."""
    with _google_accounts_lock:
        store = _google_accounts_load()
        accounts = [a for a in (store.get("accounts") or []) if isinstance(a, dict)]
        changed = False
        target = str(acc_id or store.get("current") or "")
        ids = {str(acc.get("id") or "") for acc in accounts}
        if acc_id and target not in ids:
            # An explicit id that no longer exists must not silently move the mark
            # to somebody else's account.
            LOG.info("google account flag: unknown account %s", target)
            return
        if target not in ids:
            target = ""
        if not target:
            # No current account: the one that can actually answer is the first
            # holding a cookie -- the same fallback _google_current_cookie uses.
            # Never mark every saved account expired because one turn failed.
            target = next((str(acc.get("id") or "") for acc in accounts
                           if acc.get("cookie")), "")
        if not target:
            LOG.info("google account flag: nothing to flag (no account in use)")
            return
        for acc in accounts:
            if str(acc.get("id") or "") != target:
                continue
            if ok:
                if acc.get("expired") or acc.get("expired_reason"):
                    acc.pop("expired", None)
                    acc.pop("expired_reason", None)
                    acc.pop("expired_at", None)
                    changed = True
            else:
                acc["expired"] = True
                acc["expired_reason"] = reason or "Google no longer accepts this session."
                acc["expired_at"] = time.time()
                changed = True
        if changed:
            _google_accounts_save(store)
            LOG.info("google account %s marked %s", target,
                     "ok" if ok else "expired")


def _google_live_account() -> dict:
    """Who Google says is signed in: asked over HTTPS, window as the fallback."""
    info = _google_http_account()
    if info.get("signed_in"):
        info["window"] = _google_window_present()
        return info
    engine = _google_engine()
    if engine is None or not getattr(engine, "window", None):
        return info or {"signed_in": False, "email": "", "name": "",
                        "window": False, "source": "http"}
    live = engine.account() if engine.ready() else {"signed_in": False, "email": "", "name": ""}
    live["window"] = True
    live["source"] = "window"
    return live


def _google_window_present() -> bool:
    """True when a Google window could be opened, not when one is already open.

    This used to ask "is there a window object", which was the same question
    back when the window was built at startup. Now that it is created on first
    use, that test answered "no" for a perfectly good build -- and the UI, which
    greys the sign-in button out on that answer, made Google unreachable.
    """
    engine = _google_engine()
    if engine is None:
        return False
    # Any attached window counts, including a lazy one that has not been opened
    # yet: the question is whether Google is reachable at all, not whether
    # someone has already pressed the button.
    return getattr(engine, "window", None) is not None


GOOGLE_TURN_BUDGET = 75.0   # seconds; past this the turn is reported, not awaited
# Error codes that mean "the saved Google session is no longer valid" — the
# account badge has to change the moment one of them reaches the chat.
_GOOGLE_SESSION_DEAD = ("signed_out", "no_auth_cookie", "no_cookie", "http_401",
                        "http_403")


class _GoogleDeadline(RuntimeError):
    """The turn spent its whole budget without an answer."""


def _google_ask_with_deadline(client, query: str, budget: float = None):
    """``client.ask`` with a hard ceiling on wall-clock time.

    ``requests`` timeouts bound a single socket operation, not a whole turn:
    a session Google keeps half-open, or a retry loop inside the transport,
    can keep the generator waiting with no event to send. This runs the ask in
    a worker thread and gives up after ``budget`` seconds, so the chat always
    receives either an answer or an error.
    """
    limit = float(budget if budget is not None else GOOGLE_TURN_BUDGET)
    box: dict = {}

    def work():
        try:
            box["result"] = client.ask(query)
        except BaseException as exc:  # handed back to the caller below
            box["error"] = exc

    worker = threading.Thread(target=work, daemon=True, name="google-turn")
    started = time.time()
    worker.start()
    worker.join(limit)
    if worker.is_alive():
        LOG.info("google turn exceeded %.0fs; giving up on it", limit)
        raise _GoogleDeadline()
    if "error" in box:
        raise box["error"]
    if "result" not in box:
        raise _GoogleDeadline()
    result = box["result"]
    if isinstance(result, dict):
        result.setdefault("elapsed", round(time.time() - started, 1))
    return result


def _google_track_stream(chat_id, message, *, already_reserved: bool = False):
    """One Google AI mode turn: drive the window, save what Google rendered."""
    existing = _load_chat(chat_id) or {}
    messages = list(existing.get("messages") or [])
    first = not any(m.get("role") == "assistant" for m in messages)
    messages.append({"role": "user", "text": message})
    title = existing.get("title")
    if not title or title == "New chat":
        title = " ".join(str(message).split())[:52] or "Google AI mode chat"
    _save_chat(chat_id, title=title, messages=messages, mode="direct",
               modality="text", source="google")
    LOG.info("google turn: chat %s first=%s (%s chars)", chat_id[:8], first, len(message))

    def generate():
        _set_track("google")
        try:
            yield from _google_events()
        finally:
            _set_track("arena")

    def _google_events():
        yield _sse({"type": "chat", "chat_id": chat_id})
        prefs = _google_prefs()
        hl = str(prefs.get("hl") or "en")
        # ``answer`` is rebound by the window branch (a sibling block, not a
        # closure), so ``done`` always carries the text that was streamed.
        answer = ""
        sources = []
        http_error = None

        # Plain HTTPS first: the answer lives in /async/folwr, so no window is
        # needed for a normal turn.
        client = _google_http_client(hl=hl)
        if client is None:
            http_error = google_http.GoogleHTTPError(
                "no_cookie",
                "No Google session is saved yet. Add one with 'Use cookies' or by "
                "signing in to the Google window.")
        else:
            yield _sse({"type": "agent", "stage": "Google AI mode is writing…"})
            effective = _google_compose_query(message, messages[:-1], hl)
            # A turn must never be able to sit here forever: the browser shows
            # a spinning card until *something* arrives, so the wait is bounded
            # and its expiry is reported like any other Google error.
            try:
                result = _google_ask_with_deadline(client, effective)
            except google_http.GoogleHTTPError as exc:
                LOG.info("google http turn failed: %s", exc.code)
                http_error = exc
            except _GoogleDeadline:
                LOG.info("google http turn: no answer in %ss", GOOGLE_TURN_BUDGET)
                http_error = google_http.GoogleHTTPError(
                    "timeout",
                    f"Google did not finish an answer in {int(GOOGLE_TURN_BUDGET)} s. "
                    "The request was dropped instead of waiting forever — try again, "
                    "or use the Google window for this one.")
            except Exception as exc:
                LOG.exception("google http turn crashed")
                http_error = google_http.GoogleHTTPError(
                    "google_internal", f"{type(exc).__name__}: {exc}")
            else:
                answer = result.get("text") or ""
                sources = result.get("sources") or []
                LOG.info("google http answer: %s chars in %ss, %s sources",
                         result.get("chars"), result.get("elapsed"), len(sources))

        # A refused session is the account's problem, not the chat's: mark it
        # once the answer really failed, so the profile button can say so.
        if not answer and http_error is not None and http_error.code in _GOOGLE_SESSION_DEAD:
            _google_flag_account("", reason=http_error.message)

        # Plain HTTPS is the transport. The window is only a shop window for
        # the two things HTTPS cannot do by itself: a human check, and showing
        # the page while the person signs in. It is never allowed to grind
        # silently for minutes on a question — that is what read as "Google
        # answers forever", with a hidden window chewing on it.
        window_sent = False
        if not answer:
            engine = _google_engine()
            has_window = engine is not None and getattr(engine, "window", None) is not None
            code = getattr(http_error, "code", "") if http_error else ""
            # The flags below tell the chat which button to offer, so they must
            # not depend on a window that happens to exist already: a person who
            # signed in with cookies has never opened one, and "wait a minute"
            # with no way to act is the dead end the log complained about.
            if code in ("human_check", "throttled") and not has_window:
                yield _sse({"type": "error", "code": code,
                            "message": (http_error.message if http_error else ""),
                            "window": True})
                has_window = False
            elif has_window and code in ("human_check", "throttled"):
                # Only a person can clear this: put the page in front of them
                # instead of waiting for an answer that will not come.
                engine.load(engine.search_url(message, hl))
                engine.show()
                yield _sse({"type": "error", "code": code,
                            "message": (http_error.message if http_error else "")
                                       + " The Google window is open on that page.",
                            "window": True})
                has_window = False
            elif code in _GOOGLE_SESSION_DEAD:
                # The cookies are gone: say exactly that, offer the window, and
                # stop. Spinning up a hidden window here used to hide the real
                # problem behind two to four minutes of nothing. The flag is set
                # whether or not a window exists yet — the button creates it.
                yield _sse({"type": "error", "code": code,
                            "message": (http_error.message if http_error else
                                        "Google does not accept this session.")
                                       + " Sign in to Google again: the sign-in button "
                                         "opens the Google window on a clean session.",
                            "sign_in": True})
            else:
                message_text = http_error.message if http_error else "Google AI mode failed."
                yield _sse({"type": "error",
                            "code": http_error.code if http_error else "google",
                            "message": message_text})
        # The plan goes to the chat *now*: with the supervisor switch on the
        # executor can take minutes, and a silent card reads as a hung answer.
        # Exactly once — the window may already have streamed its own text.
        if answer and not window_sent:
            yield _sse({"type": "text", "text": answer, "model": "a"})

        # Supervisor mode: the answer above is the plan, and an Arena Agent chat
        # carries it out. Google stays the planner; the executor only follows
        # the brief and asks back when it lacks material.
        supervisor_id = ""
        if answer and prefs.get("supervisor"):
            arena_client = get_client()
            if not _signed_in_somewhere(arena_client):
                yield _sse({"type": "notice", "level": "warn",
                            "text": "Superviser integration is on, but no Arena account is "
                                    "signed in — the plan was not executed. Sign in to Arena "
                                    "or turn the switch off."})
            else:
                planner = _google_http_client(hl=hl)
                yield _sse({"type": "agent", "stage": "Supervisor: Arena Agent is executing the plan…"})
                try:
                    report, supervisor_id = yield from _supervisor_run(
                        arena_client, chat_id, title or "", message, answer,
                        prefs.get("supervisor_steps") or 6, planner,
                        ru=str(hl).lower().startswith("ru"))
                except Exception as exc:
                    LOG.exception("supervisor run failed")
                    yield _sse({"type": "error", "code": "supervisor_failed",
                                "message": f"The supervisor run failed: {type(exc).__name__}: {exc}"})
                    report, supervisor_id = "", ""
                if report:
                    answer = (answer + "\n\n---\n\n**Superviser · Arena Agent**\n\n"
                              + report)
                    yield _sse({"type": "text", "text": answer, "model": "a", "replace": True})

        if answer:
            assistant = {"role": "assistant", "text": answer}
            if sources:
                assistant["sources"] = sources
            if supervisor_id:
                assistant["supervisor_chat"] = supervisor_id
            messages.append(assistant)
            try:
                _save_chat(chat_id, title=title, messages=messages, mode="direct",
                           modality="text", source="google")
            except Exception:
                LOG.exception("google chat save failed")
        yield _sse({"type": "done", "text_a": answer, "text_b": "", "dual": False,
                    "chat_id": chat_id, "google": True, "sources": sources,
                    "supervisor_chat": supervisor_id})

    return Response(
        stream_with_context(_sse_wrap(generate(), chat_id=chat_id, already_reserved=already_reserved)),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _google_call_bounded(fn, fallback, limit: float = 2.5, reraise=()):
    """Run ``fn`` on a worker thread and give up after ``limit`` seconds.

    The status endpoint is polled while a person clicks around, and every one
    of its inputs can block: a Google request with a 45 s socket timeout, or a
    WebView call that waits on an event that never fires. Both used to hang the
    endpoint, and with it the whole UI ("switching to Google mode froze"). A
    late answer is dropped; the caller gets ``fallback`` and stays responsive.
    """
    box: dict = {}

    def work():
        try:
            box["value"] = fn()
        except BaseException as exc:  # reported, never re-raised into a request
            box["error"] = exc

    worker = threading.Thread(target=work, daemon=True, name="google-status")
    worker.start()
    worker.join(limit)
    if worker.is_alive():
        LOG.info("google status: a lookup is still running after %.1fs; answering without it", limit)
        return fallback
    if "error" in box:
        if reraise and isinstance(box["error"], reraise):
            raise box["error"]
        LOG.info("google status: lookup failed: %s", box["error"])
        return fallback
    return box.get("value", fallback)


def _cache_browser_profiles() -> tuple[str, ...]:
    """Profiles that must survive this run, because a live window uses them."""
    keep = ["google-browser"]
    if _engine_on():
        keep.append("webview")
    engine = _google_engine()
    try:
        window = getattr(engine, "window", None)
        inner = getattr(window, "window", None)
        state = inner.state() if inner is not None and hasattr(inner, "state") else {}
    except Exception:
        state = {}
    if isinstance(state, dict) and state.get("running"):
        name = state.get("name")
        if name and str(name) not in keep:
            keep.append(str(name))
    return tuple(keep)


@app.route("/api/cache")
def api_cache():
    """What is cached, where, and how much space it takes."""
    from arena import appcache

    data = appcache.summary(CONFIG_DIR)
    return jsonify({"ok": True, "in_use": _cache_browser_profiles(),
                    "data_dir": str(CONFIG_DIR), **data})


@app.route("/api/cache/clear", methods=["POST"])
def api_cache_clear():
    """Empty the app's cache. Answers with what was removed, never a bare ok.

    A button that reports success without saying what it did is how the person
    ended up distrusting the sign-in tick: the screen said "done" and nothing
    visibly changed. Every removal and every skip is listed here.
    """
    from arena import appcache

    keep = _cache_browser_profiles()
    result = appcache.clear(CONFIG_DIR, keep=keep)
    # The in-process caches outlive the files, so the next request would keep
    # answering from memory and the button would look like it did nothing.
    _me_cache.update(t=0.0, user=None, err=None)
    _elo_cache.update(t=0.0, models={})
    # The update cache is keyed per channel (stable/beta), not one flat slot.
    _update_cache.clear()
    # The Google probe is keyed on ``at``/``key``, not ``t``: touching only
    # ``t`` left a stale signed-in verdict alive for the rest of its TTL.
    _GOOGLE_HTTP_ACCOUNT.update(key=None, at=0.0, info=None)
    LOG.info("cache cleared: %s removed, %s bytes freed, kept %s",
             len(result.get("removed") or []), result.get("freed") or 0,
             ", ".join(keep) or "nothing")
    return jsonify({"ok": True, "in_use": keep, "data_dir": str(CONFIG_DIR), **result})


def _window_action(code: str) -> dict | None:
    """The one button worth offering for this failure, as data.

    The page renders `action.kind`; it never parses the message. When the app
    cannot read the window at all, pasting cookies is the only road left, and
    it is the road people find hardest to discover on their own.
    """
    if code in ("failed", "unreadable", "none"):
        return {"kind": "cookies", "label": "Use cookies"}
    return None


def _google_window_diagnosis(engine) -> dict:
    """Why the sign-in window is what it is, in words a person can act on.

    "Nothing opens" is three different failures wearing one face: no browser
    was found, a browser opened but its debugging port never answered, or the
    window is up and the page inside it is asleep. Each needs a different
    answer, so the screen gets the state instead of guessing.
    """
    state = {}
    try:
        # GoogleEngine.state() is the desktop-window state on every platform:
        # attached/ready/host/open/error. It has no nested window object.
        state = engine.state() if engine is not None and hasattr(engine, "state") else {}
    except Exception:
        state = {}
    if not isinstance(state, dict):
        state = {}

    if not state or not state.get("attached"):
        # No window object: the CLI build serves this page, or the desktop
        # shell could not create the second WebView.
        return {
            "state": "none",
            "code": "none",
            "message": "The Google sign-in window is not available in this build.",
            "action": _window_action("none"),
        }

    error = str(state.get("error") or "")
    if error:
        return {"state": "failed", "code": "failed", "message": error,
                "action": _window_action("failed")}

    if not state.get("ready"):
        return {"state": "sleeping", "code": "sleeping",
                "message": "The window is open, the page has not answered yet.",
                "action": None}

    host = str(state.get("host") or getattr(engine, "host", "") or "")
    if not host:
        return {"state": "sleeping", "code": "sleeping",
                "message": "The window is open, the page has not answered yet.",
                "action": None}

    return {"state": "open", "code": "open",
            "message": f"The window is on {host}.",
            "action": None}


_GOOGLE_STATUS_COOKIE_EXPORT_AT = 0.0


@app.route("/api/google/status")
def api_google_status():
    global _GOOGLE_STATUS_COOKIE_EXPORT_AT
    engine = _google_engine()
    state = engine.state() if engine is not None else {"attached": False, "ready": False}
    box = _google_account_state()
    has_stored_cookie = bool(_google_current_cookie())
    fallback = {
        # Never claim signed_in=true from saved cookies alone; require live confirmation.
        "signed_in": False,
        "email": box["current_account"] if has_stored_cookie else "",
        "name": box["current_account"] if has_stored_cookie else "",
        "source": "stored",
        "window": _google_window_present(),
        "pending": True,
    }
    live = _google_call_bounded(
        _google_live_account,
        fallback,
        limit=2.5,
    )
    # Google itself just answered whether it still knows this session: keep the
    # saved account in step, so the profile button tells the truth without the
    # person having to click anything.
    if live.get("signed_in"):
        now_m = time.monotonic()
        if (not has_stored_cookie and engine is not None
                and (now_m - _GOOGLE_STATUS_COOKIE_EXPORT_AT) >= 15.0):
            _GOOGLE_STATUS_COOKIE_EXPORT_AT = now_m
            # Window is already signed in, but cookies were not yet exported
            # into google_accounts.json (e.g. after upgrading or a missed read).
            exported = _google_call_bounded(lambda: engine.cookies(tries=1), "", limit=2.5)
            if exported and _google_has_auth_cookie(exported):
                _google_store_account(live, "window", cookie=exported)
                has_stored_cookie = True
        if has_stored_cookie:
            # Only a real confirmation with usable cookies clears the mark.
            _google_flag_account("", ok=True)
            box = _google_account_state()
    signed_in = bool(live.get("signed_in")) and has_stored_cookie and not box["session_expired"]
    return jsonify({
        "ok": True,
        "desktop": engine is not None,
        "window": state,
        "diagnosis": _google_window_diagnosis(engine),
        "signed_in": signed_in,
        "configured": bool(box["accounts"]),
        "has_cookie": has_stored_cookie,
        "account": live,
        "accounts": box["accounts"],
        "session_expired": box["session_expired"],
        "session_reason": box["session_reason"],
        "prefs": _google_prefs(),
        "supervisor": bool(_google_prefs().get("supervisor")),
        "watching": _google_watching(),
    })


@app.route("/api/google/verify", methods=["POST"])
def api_google_verify():
    """Check the window against Google itself: who is signed in, if anyone."""
    _google_forget_account_cache()
    info = _google_http_account()
    if not info:
        engine = _google_engine()
        if engine is None:
            return jsonify({"ok": False, "signed_in": False,
                            "error": "No Google session is saved and this build has no "
                                     "Google window to check."}), 400
        info = engine.verify()
    if info.get("signed_in"):
        cookie = ""
        engine = _google_engine()
        if (info.get("source") == "window" or not _google_current_cookie()) and engine is not None:
            try:
                cookie = engine.cookies(tries=2)
            except Exception:
                LOG.exception("google verify cookie export failed")
        _google_store_account(info, "window" if info.get("source") == "window" else "cookies",
                              cookie=cookie or None)
        if cookie or _google_current_cookie():
            _google_flag_account("", ok=True)
    elif _google_current_cookie():
        _google_flag_account("", reason="Google does not see a session for the saved cookies.")
    return jsonify({"ok": True, "signed_in": bool(info.get("signed_in")),
                    "email": info.get("email") or "", "name": info.get("name") or "",
                    "error": info.get("error") or "",
                    "accounts": _google_accounts_public()})


@app.route("/api/google/sign-in", methods=["POST"])
def api_google_sign_in():
    engine = _google_engine()
    if engine is None:
        return jsonify({"ok": False,
                        "error": "The Google window is part of the Arena Desktop app."}), 400
    data = request.get_json(silent=True) or {}
    # A sign-in window opens on *no* account: keeping the old jar means Google
    # signs the person straight back into the session they wanted to replace.
    engine.open_sign_in(fresh=bool(data.get("fresh", True)))
    # Sign-in ends by itself: the moment Google reports a session the account
    # is stored and the window closes, instead of leaving it open for nothing.
    engine.watch_sign_in(_google_on_signed_in)
    # Hand the caller the window's own view of itself. Someone who reports
    # "nothing opens" and someone whose window is up but whose renderer is
    # asleep produce the same toast otherwise, and the fix is different.
    probe = engine.cookie_probe() if hasattr(engine, "cookie_probe") else {}
    return jsonify({"ok": True, "pending": True, "window": probe,
                    "diagnosis": _google_window_diagnosis(engine)})


@app.route("/api/google/open", methods=["POST"])
def api_google_open():
    engine = _google_engine()
    if engine is None:
        return jsonify({"ok": False, "error": "The Google window is part of the Arena Desktop app."}), 400
    data = request.get_json(silent=True) or {}
    if data.get("url"):
        opened = engine.open_url(str(data.get("url")))
        return jsonify({"ok": bool(opened), "state": engine.state()}), (200 if opened else 400)
    if data.get("account"):
        engine.open_account_menu()
    elif data.get("hide"):
        engine.hide()
    else:
        engine.show()
    return jsonify({"ok": True, "state": engine.state()})


@app.route("/api/google/prefs", methods=["POST"])
def api_google_prefs():
    data = request.get_json(silent=True) or {}
    return jsonify({"ok": True, "prefs": _google_save_prefs(data)})


@app.route("/api/google/account")
def api_google_account():
    return jsonify({"ok": True, "account": _google_live_account(),
                    "accounts": _google_accounts_public()})


@app.route("/api/google/accounts/cookies", methods=["POST"])
def api_google_account_cookies():
    """Add a Google session from a pasted Cookie header — but only if it works.

    Nothing is stored before Google itself confirms the session: pasted text
    that does not sign the window in is reported back instead of quietly
    becoming a fake account in the list.
    """
    data = request.get_json(silent=True) or {}
    raw = str(data.get("cookie") or "").strip()
    if not raw:
        return jsonify({"ok": False, "error": "Paste the Google cookie line first."}), 400
    if len(raw) > 65536:
        return jsonify({"ok": False, "error": "Cookie text is too large."}), 400
    if not _google_cookie_pairs(raw):
        return jsonify({"ok": False, "code": "no_pairs",
                        "error": "That does not look like cookies. Use name=value pairs "
                                 "separated by semicolons."}), 400
    if not _google_has_auth_cookie(raw):
        return jsonify({"ok": False, "code": "no_auth_cookie",
                        "error": "These cookies contain no Google session (SID, SSID, "
                                 "__Secure-1PSID, …). A document.cookie dump cannot carry "
                                 "them: they are httpOnly. Copy the whole Cookie request "
                                 "header from DevTools → Network, or export cookies with an "
                                 "extension."}), 400
    # Ask Google itself whether these cookies carry a session. The window is
    # only used when the build has one *and* HTTP could not decide.
    info = {}
    written = 0
    http_error = ""
    try:
        info = google_http.GoogleHTTP(raw, hl=str(_google_prefs().get("hl") or "en")).account()
    except google_http.GoogleHTTPError as exc:
        http_error = exc.message
        info = {}
    except Exception:
        LOG.exception("google cookie check crashed")
        info = {}
    if not info.get("signed_in"):
        engine = _google_engine()
        if engine is not None:
            written = engine.apply_cookies(raw)
            live = engine.verify()
            if live.get("signed_in"):
                info = {"signed_in": True, "email": live.get("email") or "",
                        "name": live.get("name") or "", "source": "window"}
    if not info.get("signed_in"):
        return jsonify({"ok": False, "code": "not_signed_in", "written": written,
                        "error": "Google still shows no session for these cookies: "
                                 + (http_error or
                                    "the line is probably incomplete or expired. Copy the "
                                    "Cookie request header for a google.com document again "
                                    "(it must include SID and __Secure-1PSID).")}), 400
    record = _google_store_account(
        {"email": info.get("email") or str(data.get("email") or "").strip(),
         "name": info.get("name") or ""}, "cookies", cookie=raw)
    _google_forget_account_cache()
    LOG.info("google account added by cookies and verified: %s (source: %s)",
             record.get("id"), info.get("source") or "http")
    return jsonify({"ok": True, "verified": True, "id": record.get("id"), "written": written,
                    "email": info.get("email") or "",
                    "accounts": _google_accounts_public(),
                    "live": _google_live_account()})


@app.route("/api/google/accounts/use", methods=["POST"])
def api_google_account_use():
    """Switch to a saved Google account: its cookies go into the window."""
    data = request.get_json(silent=True) or {}
    acc_id = str(data.get("id") or "")
    store = _google_accounts_load()
    record = next((a for a in store["accounts"] if a.get("id") == acc_id), None)
    if record is None:
        return jsonify({"ok": False, "error": "That Google account is not saved."}), 404
    cookie = str(record.get("cookie") or "")
    info = {}
    written = 0
    try:
        info = google_http.GoogleHTTP(cookie, hl=str(_google_prefs().get("hl") or "en")).account()
    except google_http.GoogleHTTPError:
        info = {}
    except Exception:
        LOG.exception("google account switch check crashed")
        info = {}
    engine = _google_engine()
    if not info.get("signed_in") and engine is not None:
        written = engine.apply_cookies(cookie)
        live = engine.verify()
        if live.get("signed_in"):
            info = live
    elif engine is not None:
        engine.apply_cookies(cookie)  # keep the window in step with the choice
    if not info.get("signed_in"):
        _google_flag_account(acc_id, reason="Google did not accept the saved cookies "
                                            "for this account.")
        if engine is None:
            return jsonify({"ok": False, "code": "not_signed_in",
                            "error": "Google did not accept the saved cookies for this "
                                     "account. Paste a fresh Cookie header.",
                            "accounts": _google_accounts_public(),
                            "live": _google_live_account()}), 400
        return jsonify({"ok": False, "code": "not_signed_in", "written": written,
                        "error": "Google did not accept the saved cookies for this account. "
                                 "Sign in again or paste a fresh Cookie header.",
                        "accounts": _google_accounts_public(),
                        "live": _google_live_account()}), 400
    with _google_accounts_lock:
        store = _google_accounts_load()
        rec = next((a for a in store["accounts"] if a.get("id") == acc_id), None)
        if rec is None:
            return jsonify({"ok": False, "error": "That Google account is not saved."}), 404
        store["current"] = acc_id
        rec["verified"] = True
        rec["verified_at"] = time.time()
        rec.pop("expired", None)
        rec.pop("expired_reason", None)
        rec.pop("expired_at", None)
        _google_accounts_save(store)
    _google_forget_account_cache()
    return jsonify({"ok": True, "written": written, "accounts": _google_accounts_public(),
                    "live": _google_live_account()})


@app.route("/api/google/accounts/remove", methods=["POST"])
def api_google_account_remove():
    data = request.get_json(silent=True) or {}
    acc_id = str(data.get("id") or "")
    with _google_accounts_lock:
        store = _google_accounts_load()
        before = len(store["accounts"])
        store["accounts"] = [a for a in store["accounts"] if a.get("id") != acc_id]
        if store.get("current") == acc_id:
            store["current"] = store["accounts"][0]["id"] if store["accounts"] else None
        _google_accounts_save(store)
        removed = len(store["accounts"]) < before
    return jsonify({"ok": removed,
                    "accounts": _google_accounts_public()})


def _google_import_chats(items: list) -> dict:
    """Store Google's own threads as chats; refresh the ones already known."""
    added = updated = 0
    known = {}
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        data = _load_chat(item["id"]) or {}
        url = str(data.get("external_url") or "")
        if url:
            known[url] = (item["id"], data)
    now = datetime.now(timezone.utc).isoformat()
    for raw in items or []:
        url = str((raw or {}).get("url") or "").strip()
        title = " ".join(str((raw or {}).get("title") or "").split())[:120]
        if not url:
            continue
        title = title or "Google AI mode thread"
        if url in known:
            chat_id, data = known[url]
            if title != (data.get("title") or ""):
                with _chat_file_lock:
                    data["title"] = title
                    data["updated_at"] = now
                    target_f = CHATS_DIR / chat_id / "chat.json"
                    tmp_f = target_f.with_name("chat.json.tmp")
                    tmp_f.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
                    os.replace(tmp_f, target_f)
                updated += 1
            continue
        chat_id = str(uuid.uuid4())
        record = {
            "id": chat_id, "title": title, "account_id": _current_account_id(),
            "created_at": now, "updated_at": now, "mode": "direct", "modality": "text",
            "model_a": None, "model_b": None, "eval_id": None, "source": "google",
            "imported": True, "external_url": url,
            "external_id": str((raw or {}).get("mtid") or _google_thread_mtid(url)),
            "messages": [],
        }
        with _chat_file_lock:
            chat_dir = CHATS_DIR / chat_id
            chat_dir.mkdir(parents=True, exist_ok=True)
            tmp_f = chat_dir / "chat.json.tmp"
            tmp_f.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp_f, chat_dir / "chat.json")
        known[url] = (chat_id, record)
        added += 1
    return {"added": added, "updated": updated}


@app.route("/api/google/threads")
def api_google_threads():
    """The Google account's AI mode threads — listed, not imported.

    Mirrors arena.ai's "Only on arena.ai" group: the sidebar shows the cloud
    list, and a thread becomes a local chat only when the person opens it.
    Rows already imported carry ``local_chat_id`` so nothing is imported twice.
    """
    client = _google_http_client()
    if client is None:
        return jsonify({"ok": False, "entries": [], "code": "no_cookie",
                        "error": "No Google session is saved yet."}), 400
    # A dead network must not freeze the sidebar: this list is fetched right
    # after switching to Google mode, and a 45 s socket wait there read as
    # "the app hung". Google's own thread service answers in a second or two.
    try:
        items = _google_call_bounded(
            lambda: client.threads(limit=40),
            None,
            limit=12.0,
            reraise=(google_http.GoogleHTTPError,),
        )
    except google_http.GoogleHTTPError as exc:
        code = 503 if exc.code == "network" else 400
        return jsonify({"ok": False, "entries": [], "code": exc.code,
                        "error": exc.message}), code
    if items is None:
        return jsonify({"ok": False, "entries": [], "code": "timeout",
                        "error": "Google did not return the thread list in time. "
                                 "The list will refresh on the next attempt."}), 504
    by_mtid = {}
    by_url = {}
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        data = _load_chat(item["id"]) or {}
        url = str(data.get("external_url") or "")
        if not url:
            continue
        by_url[url] = item["id"]
        mtid = str(data.get("external_id") or "") or _google_thread_mtid(url)
        if mtid:
            by_mtid[mtid] = item["id"]
    # Google starts a fresh thread (new ``mtid``) every time the same question
    # is typed again, so the account list is full of twins. One row per
    # question is enough, and an already imported thread must not show up as a
    # second cloud row just because its twin was the one imported.
    entries = []
    seen_titles = set()
    for item in items:
        url = str(item.get("url") or "")
        if not url:
            continue
        mtid = str(item.get("mtid") or "")
        title = item.get("title") or "Google AI mode thread"
        key = " ".join(title.split()).strip().casefold()
        if key in seen_titles:
            continue
        seen_titles.add(key)
        entries.append({
            "title": title,
            "url": url,
            "mtid": mtid,
            "local_chat_id": by_mtid.get(mtid) or by_url.get(url) or _google_local_twin(title),
        })
    return jsonify({"ok": True, "entries": entries, "count": len(entries)})


def _google_local_twin(title: str):
    """A Google chat already in the list that asks the same question."""
    key = " ".join(str(title or "").split()).strip().casefold()
    if not key:
        return None
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        if " ".join(str(item.get("title") or "").split()).strip().casefold() == key:
            return item["id"]
    return None


@app.route("/api/google/threads/open", methods=["POST"])
def api_google_thread_open():
    """Turn one Google thread into a local chat (the click on a cloud row)."""
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "").strip()
    if not url.startswith("http"):
        return jsonify({"ok": False, "error": "Missing thread URL"}), 400
    mtid = str(data.get("mtid") or "") or _google_thread_mtid(url)
    title = " ".join(str(data.get("title") or "").split())[:120] or "Google AI mode thread"

    # A thread is identified by Google's own ``mtid``: the same thread can come
    # back with a re-capitalised title and therefore a different URL, and a
    # second click must still land on the chat that already exists.
    chat_id = None
    for item in _list_chats():
        if item.get("source") != "google":
            continue
        if _google_thread_same(_load_chat(item["id"]) or {}, url, mtid):
            chat_id = item["id"]
            break
    imported = False
    if chat_id is None:
        counts = _google_import_chats([{"title": title, "url": url, "mtid": mtid}])
        imported = counts["added"] > 0
        for item in _list_chats():
            if item.get("source") != "google":
                continue
            if _google_thread_same(_load_chat(item["id"]) or {}, url, mtid):
                chat_id = item["id"]
                break
    if not chat_id:
        return jsonify({"ok": False, "error": "The thread could not be imported."}), 400

    # An imported row opens with Google's own answer in it, the way an arena.ai
    # chat opens with the history it had on the site.
    record = _load_chat(chat_id) or {}
    if not (record.get("messages") or []):
        query = _google_thread_query(url) or title
        if query and mtid:
            try:
                result = google_http.thread_answer(
                    _google_current_cookie(), mtid, query,
                    hl=str(_google_prefs().get("hl") or "ru"))
            except Exception as exc:
                LOG.info("google thread read failed: %s", exc)
            else:
                text = result.get("text") or ""
                if text:
                    record["messages"] = [{"role": "user", "text": query},
                                          {"role": "assistant", "text": text}]
                    if result.get("sources"):
                        record["sources"] = result["sources"]
                    record["updated_at"] = datetime.now(timezone.utc).isoformat()
                    with _chat_file_lock:
                        tmp_f = CHATS_DIR / chat_id / "chat.json.tmp"
                        tmp_f.write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
                        os.replace(tmp_f, CHATS_DIR / chat_id / "chat.json")
    return jsonify({"ok": True, "chat_id": chat_id, "imported": imported,
                    "messages": len(record.get("messages") or [])})


def _google_thread_same(record: dict, url: str, mtid: str) -> bool:
    """Does this saved chat stand for the Google thread in question?"""
    saved = str(record.get("external_url") or "")
    if not saved:
        return False
    if mtid:
        return _google_thread_mtid(saved) == mtid
    return saved == url


def _google_thread_query(url: str) -> str:
    """The question a saved thread's URL carries in its ``q`` parameter."""
    try:
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    except Exception:
        return ""
    return " ".join((params.get("q") or [""])[0].split())[:300]


def _google_thread_mtid(url: str) -> str:
    try:
        params = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
    except Exception:
        return ""
    return str((params.get("mtid") or [""])[0])


@app.route("/api/google/thread/read", methods=["POST"])
def api_google_thread_read():
    """Read one saved thread's answer back out of Google, for the imported view."""
    data = request.get_json(silent=True) or {}
    url = str(data.get("url") or "")
    mtid = str(data.get("mtid") or "")
    query = " ".join(str(data.get("q") or "").split())
    if not url or not mtid:
        return jsonify({"ok": False, "error": "Needs a thread URL and mtid"}), 400
    raw = _google_current_cookie()
    if not raw:
        return jsonify({"ok": False, "code": "no_cookie",
                        "error": "No Google session is saved yet."}), 400
    try:
        result = google_http.thread_answer(raw, mtid, query or str(data.get("title") or ""),
                                           hl=str(_google_prefs().get("hl") or "ru"))
    except google_http.GoogleHTTPError as exc:
        return jsonify({"ok": False, "code": exc.code, "error": exc.message}), 400
    return jsonify({"ok": True, "text": result.get("text") or "",
                    "sources": result.get("sources") or []})


@app.route("/api/google/import", methods=["POST"])
def api_google_import():
    """Pull the person's Google AI mode threads into the chat list."""
    client = _google_http_client()
    items = []
    reason = ""
    if client is not None:
        try:
            items = client.threads(limit=40)
        except google_http.GoogleHTTPError as exc:
            reason = exc.message
            items = []
    if not items:
        engine = _google_engine()
        if engine is None:
            return jsonify({"ok": False,
                            "error": reason or "No Google session is saved yet."}), 400
        result = engine.history()
        items = list(result.get("items") or [])
        reason = result.get("reason") or reason
    counts = _google_import_chats(items)
    return jsonify({"ok": True, "found": len(items), "added": counts["added"],
                    "updated": counts["updated"],
                    "reason": reason or "",
                    "chats": _list_chats()})


@app.route("/api/providers")
def api_providers_list():
    return jsonify({"ok": True, "providers": providers.list_providers()})


@app.route("/api/providers/<provider_id>/sign-in", methods=["POST"])
def api_provider_sign_in(provider_id):
    prov = providers.get_provider(provider_id)
    if prov is None:
        return jsonify({"ok": False, "error": f"Unknown provider: {provider_id}"}), 404
    result = prov.open_sign_in()
    code = 200 if result.get("ok") else 400
    return jsonify({**result, "provider": prov.to_public()}), code


@app.route("/api/providers/<provider_id>/open", methods=["POST"])
def api_provider_open(provider_id):
    prov = providers.get_provider(provider_id)
    if prov is None:
        return jsonify({"ok": False, "error": f"Unknown provider: {provider_id}"}), 404
    data = request.get_json(silent=True) or {}
    ok = prov.hide() if data.get("hide") else prov.show()
    return jsonify({"ok": bool(ok), "provider": prov.to_public()}), (200 if ok else 400)


@app.route("/api/providers/<provider_id>/verify", methods=["POST"])
def api_provider_verify(provider_id):
    prov = providers.get_provider(provider_id)
    if prov is None:
        return jsonify({"ok": False, "error": f"Unknown provider: {provider_id}"}), 404
    st = prov.verify()
    return jsonify({"ok": True, "provider": prov.to_public(), **st})


@app.route("/api/providers/<provider_id>/models")
def api_provider_models(provider_id):
    prov = providers.get_provider(provider_id)
    if prov is None:
        return jsonify({"ok": False, "error": f"Unknown provider: {provider_id}"}), 404
    force = str(request.args.get("refresh") or request.args.get("force") or "").lower() in ("1", "true", "yes")
    try:
        data = prov.list_models(force=force)
    except Exception as exc:
        LOG.exception("provider %s list_models failed", provider_id)
        return jsonify({"ok": False, "provider": provider_id, "models": [], "error": str(exc)}), 500
    return jsonify(data)


@app.route("/api/providers/<provider_id>/model", methods=["POST"])
def api_provider_select_model(provider_id):
    prov = providers.get_provider(provider_id)
    if prov is None:
        return jsonify({"ok": False, "error": f"Unknown provider: {provider_id}"}), 404
    data = request.get_json(silent=True) or {}
    model_id = str(data.get("model_id") or "").strip()
    fn = getattr(prov, "select_model", None)
    if callable(fn):
        res = fn(model_id)
        payload = {"ok": True, "provider": provider_id, **(res if isinstance(res, dict) else {})}
        if payload.get("ok", True):
            return jsonify(payload), 200
        return jsonify(payload), (409 if payload.get("code") == "unknown_model" else 500)
    return jsonify({"ok": True, "provider": provider_id, "applied": False, "model_id": model_id})


# ---------- Built-in Linux PTY Terminal Emulator ----------

_TERM_ID_RE = re.compile(r"^[a-f0-9]{8,32}$")


@app.route("/api/terminal/sessions", methods=["GET"])
def api_terminal_list():
    return jsonify({"ok": True, "sessions": TERMINAL_MANAGER.list()})


@app.route("/api/terminal/sessions", methods=["POST"])
def api_terminal_create():
    data = request.get_json(silent=True) or {}
    explicit_cwd = str(data.get("cwd") or data.get("workspace") or "").strip()
    if explicit_cwd:
        try:
            cand = Path(explicit_cwd).expanduser().resolve()
        except OSError:
            return jsonify({"ok": False, "error": "Invalid working directory path"}), 400
        if not cand.is_dir():
            return jsonify({"ok": False, "error": f"Directory does not exist: {explicit_cwd}"}), 400
        raw_cwd = str(cand)
    else:
        chosen = _chosen_ws()
        raw_cwd = str(chosen) if chosen else ""
    try:
        cols = int(data.get("cols") or 100)
        rows = int(data.get("rows") or 24)
    except (TypeError, ValueError):
        cols, rows = 100, 24
    title = str(data.get("title") or "").strip()[:64]
    try:
        sess = TERMINAL_MANAGER.create(cwd=raw_cwd, cols=cols, rows=rows, title=title)
    except RuntimeError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 429
    except Exception as exc:
        LOG.exception("terminal session spawn failed")
        return jsonify({"ok": False, "error": f"Could not start terminal: {exc}"}), 500
    return jsonify({"ok": True, "session": sess.to_public()})


@app.route("/api/terminal/sessions/<sid>/stream", methods=["GET"])
def api_terminal_stream(sid):
    if not _TERM_ID_RE.match(sid or ""):
        return jsonify({"ok": False, "error": "Invalid terminal session ID"}), 400
    sess = TERMINAL_MANAGER.get(sid)
    if sess is None:
        return jsonify({"ok": False, "error": "Terminal session not found"}), 404

    def generate():
        for ev in sess.subscribe():
            yield _sse(ev)

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/terminal/sessions/<sid>/input", methods=["POST"])
def api_terminal_input(sid):
    if not _TERM_ID_RE.match(sid or ""):
        return jsonify({"ok": False, "error": "Invalid terminal session ID"}), 400
    sess = TERMINAL_MANAGER.get(sid)
    if sess is None:
        return jsonify({"ok": False, "error": "Terminal session not found"}), 404
    data = request.get_json(silent=True) or {}
    if isinstance(data.get("b64"), str):
        try:
            raw = base64.b64decode(data["b64"])
        except Exception:
            return jsonify({"ok": False, "error": "Invalid base64 payload"}), 400
    else:
        text = data.get("data")
        if not isinstance(text, str):
            return jsonify({"ok": False, "error": "Missing input data"}), 400
        raw = text.encode("utf-8", errors="replace")
    ok = sess.write(raw)
    return jsonify({"ok": bool(ok), "alive": sess.alive})


@app.route("/api/terminal/sessions/<sid>/resize", methods=["POST"])
def api_terminal_resize(sid):
    if not _TERM_ID_RE.match(sid or ""):
        return jsonify({"ok": False, "error": "Invalid terminal session ID"}), 400
    sess = TERMINAL_MANAGER.get(sid)
    if sess is None:
        return jsonify({"ok": False, "error": "Terminal session not found"}), 404
    data = request.get_json(silent=True) or {}
    try:
        cols = int(data.get("cols") or sess.cols)
        rows = int(data.get("rows") or sess.rows)
    except (TypeError, ValueError):
        return jsonify({"ok": False, "error": "Invalid cols/rows"}), 400
    ok = sess.resize(cols, rows)
    return jsonify({"ok": bool(ok), "cols": sess.cols, "rows": sess.rows})


@app.route("/api/terminal/sessions/<sid>", methods=["DELETE"])
def api_terminal_close(sid):
    if not _TERM_ID_RE.match(sid or ""):
        return jsonify({"ok": False, "error": "Invalid terminal session ID"}), 400
    closed = TERMINAL_MANAGER.close(sid)
    return jsonify({"ok": True, "closed": bool(closed)})


def _provider_track_stream(
    prov,
    chat_id: str,
    message: str,
    workspace_hint: str = "",
    model_id: str = "",
    tools_enabled: bool | None = None,
    already_reserved: bool = False,
):
    """Stream one turn through a pluggable provider (DeepSeek/Claude/ChatGPT/Antigravity).

    When the tab belongs to a real workspace folder, web providers (DeepSeek,
    Claude, ChatGPT) run inside Arena Desktop's local folder-tools loop
    (``agent.LocalTools`` + ``PermissionBroker`` + MCP connectors) so every
    provider can read, write, edit, search, and run commands in the shared
    workspace under the user's chosen permission mode.
    """
    existing = _load_chat(chat_id) or {}
    messages = list(existing.get("messages") or [])
    first = not any(m.get("role") == "assistant" for m in messages)
    messages.append({"role": "user", "text": message})
    title = existing.get("title")
    if not title or title in ("New chat", f"New {prov.name} tab"):
        title = " ".join(str(message).split())[:52] or f"{prov.name} chat"
    raw_ws = (
        _norm_workspace_path(workspace_hint)
        if workspace_hint
        else (_norm_workspace_path(existing.get("workspace")) or _norm_workspace_path(_chosen_ws()) or "")
    )
    ws_path = ""
    ws_root = None
    if raw_ws:
        try:
            cand_ws = Path(raw_ws).expanduser().resolve()
            # Reject filesystem root and $HOME as workspace roots (same boundary guard as /api/workspaces).
            if cand_ws.is_dir() and cand_ws != cand_ws.parent and cand_ws != Path.home().resolve():
                ws_root = cand_ws
                ws_path = str(cand_ws)
        except OSError:
            pass
    conv_url = str(existing.get("external_url") or "")
    chosen_model = str(model_id or existing.get("model_a") or "").strip()
    display_name = prov.name
    if chosen_model and chosen_model.lower() not in ("default", "auto"):
        display_name = f"{prov.name} · {chosen_model}"
    mem_hash = existing.get("memory_hash")
    memory_prefix = ""
    if _memory_enabled():
        block, new_hash = _memory_block(ws_path or _chosen_ws(), exclude_chat_id=chat_id)
        if block and (first or new_hash != mem_hash):
            memory_prefix = block
            mem_hash = new_hash
    use_local_tools = bool(
        prov.kind == "webview"
        and ws_root is not None
        and (tools_enabled is not False)
    )
    guide_already_sent = bool(existing.get("tools_guide"))
    _stop.clear()
    _chat_stop_event(chat_id).clear()
    _save_chat(chat_id, title=title, messages=messages, mode="direct",
               modality="text", model_a=chosen_model or None,
               source=prov.id, tools_guide=guide_already_sent,
               workspace_dir=ws_path, external_url=conv_url or None)

    def generate():
        yield _sse({"type": "meta", "dual": False, "mode": "direct", "modality": "text",
                    "chat_id": chat_id, "provider": prov.id, "model_a": chosen_model or None,
                    "names": {"a": display_name, "b": None}})
        answer = ""
        reasoning = ""
        tools_log = []
        external_url = conv_url
        error_msg = ""
        stop_evt = getattr(_tl, "stop_event", None)
        perm_mode = _perm_mode()
        local_tools = (agent.LocalTools(ws_root, skills=_skill_set(ws_root), browser=_agent_browser(),
                                        browser_key=str(chat_id))
                       if use_local_tools and ws_root is not None else None)
        mcp_tools: dict = {}
        mcp_guide = ""
        conv_ctx = {"chat_id": chat_id, "tools": tools_log, "checkpoints": [], "todos": []}

        if local_tools is not None:
            yield _sse({"type": "agent", "root": str(ws_root), "mode": perm_mode, "dual": False})
            try:
                mcp_tools = CONNECTORS.ensure_started(timeout=15)
            except Exception as exc:
                mcp_tools = {}
                yield _sse({"type": "notice", "text": f"MCP connectors unavailable: {exc}"})
            local_tools.mcp_tools = mcp_tools
            mcp_guide = ((CONNECTORS.guide(mcp_tools) if mcp_tools else "") + agent.code_graph_guide()
                         + agent.skills_guide(local_tools.skills)
                         + agent.browser_guide(local_tools.browser is not None))

        turn_prompt = message
        turn_memory = memory_prefix
        if local_tools is not None and not guide_already_sent:
            turn_prompt = (
                agent.guide(
                    ws_root,
                    permissions.MODES[perm_mode],
                    agent.MODE_NOTES[perm_mode],
                    dual=False,
                    extra_tools=mcp_guide,
                )
                + message
            )

        max_rounds = agent.MAX_ROUNDS if local_tools is not None else 1
        saved = False

        def _persist_turn() -> tuple[str, dict | None]:
            nonlocal saved
            clean_ans = agent.strip_tool_calls(answer).strip() if local_tools is not None else answer
            ck_id = (conv_ctx.get("_checkpoint_a") or {}).get("id")
            cks = {"a": ck_id} if ck_id else None
            if saved:
                return clean_ans, cks
            saved = True
            turn_succeeded = bool((clean_ans or reasoning or tools_log) and not error_msg)
            if clean_ans or answer or reasoning or tools_log or error_msg:
                assistant = {
                    "role": "assistant",
                    "text": clean_ans,
                    "text_b": "",
                    "names": {"a": display_name, "b": None},
                }
                if reasoning:
                    assistant["reasoning"] = reasoning
                if tools_log:
                    assistant["tools"] = tools_log
                if cks:
                    assistant["checkpoints"] = cks
                if error_msg and not clean_ans:
                    assistant["error"] = error_msg
                messages.append(assistant)
            if clean_ans or answer or reasoning or tools_log or error_msg or (external_url and external_url != conv_url):
                try:
                    _save_chat(chat_id, title=title, messages=messages, mode="direct",
                               modality="text", model_a=chosen_model or None,
                               source=prov.id,
                               tools_guide=guide_already_sent or (use_local_tools and turn_succeeded),
                               memory_hash=mem_hash, workspace_dir=ws_path,
                               external_url=external_url or None)
                except Exception:
                    LOG.exception("provider %s chat save failed", prov.id)
            return clean_ans, cks

        try:
            for rnd in range(1, max_rounds + 1):
                if _stopped() or (stop_evt is not None and stop_evt.is_set()):
                    break
                round_text = ""
                round_reasoning = ""
                round_err = ""
                for ev in prov.stream_turn(
                    chat_id,
                    turn_prompt,
                    messages[:-1],
                    memory_block=turn_memory if rnd == 1 else "",
                    workspace=ws_path,
                    conversation_url=external_url,
                    model=chosen_model,
                    permission_mode=perm_mode,
                    is_followup_round=(rnd > 1),
                    stop_event=stop_evt,
                ):
                    etype = ev.get("type")
                    if etype == "text":
                        chunk = str(ev.get("text") or "")
                        if chunk:
                            round_text += chunk
                            answer += chunk
                            yield _sse({"type": "text", "text": chunk, "model": "a"})
                    elif etype == "text_replace":
                        full = str(ev.get("text") or "")
                        if full.startswith(round_text):
                            delta = full[len(round_text):]
                            if delta:
                                round_text = full
                                answer += delta
                                yield _sse({"type": "text", "text": delta, "model": "a"})
                        else:
                            # Replace only the current round's slice of answer
                            prefix = answer[:-len(round_text)] if round_text else answer
                            round_text = full
                            answer = prefix + full
                            yield _sse({"type": "text", "text": answer, "replace": True, "model": "a"})
                    elif etype == "reasoning":
                        chunk = str(ev.get("text") or "")
                        if chunk:
                            round_reasoning += chunk
                            reasoning += chunk
                            yield _sse({"type": "reasoning", "text": chunk, "model": "a"})
                    elif etype == "reasoning_replace":
                        full_r = str(ev.get("text") or "")
                        if full_r:
                            if full_r.startswith(round_reasoning):
                                delta_r = full_r[len(round_reasoning):]
                                if delta_r:
                                    round_reasoning = full_r
                                    reasoning += delta_r
                                    yield _sse({"type": "reasoning", "text": delta_r, "model": "a"})
                            else:
                                prefix_r = reasoning[:-len(round_reasoning)] if round_reasoning else reasoning
                                round_reasoning = full_r
                                reasoning = prefix_r + full_r
                                yield _sse({"type": "reasoning", "text": reasoning, "replace": True, "model": "a"})
                    elif etype == "agent":
                        yield _sse({"type": "agent", "stage": str(ev.get("stage") or "")})
                    elif etype == "tool":
                        tools_log.append(ev)
                        yield _sse({"type": "tool", "tool": ev.get("tool") or "tool",
                                    "summary": ev.get("summary") or ""})
                    elif etype == "meta_update":
                        if ev.get("external_url"):
                            external_url = str(ev["external_url"])
                    elif etype == "error":
                        round_err = str(ev.get("message") or f"{prov.name} failed.")
                        error_msg = round_err
                        yield _sse({
                            "type": "error",
                            "code": str(ev.get("code") or prov.id),
                            "message": round_err,
                            "provider": prov.id,
                            "window": bool(ev.get("open_window")),
                        })

                if local_tools is None or round_err or _stopped():
                    break
                calls = agent.parse_tool_calls(round_text)
                if not calls:
                    break

                perm_mode = _perm_mode()
                outcomes = []
                for call in calls:
                    if _stopped() or (stop_evt is not None and stop_evt.is_set()):
                        outcomes.append((call, "skipped: the user pressed Stop", ""))
                        continue
                    cname = call["name"]
                    if cname == "set_todos":
                        tparams = call.get("params") or {}
                        raw_t = str(tparams.get("todos") or tparams.get("items") or tparams.get("content") or "")
                        items = _parse_todos(raw_t)
                        done_n = sum(1 for it in items if it["status"] == "done")
                        info = {"tool": "set_todos", "model": "a", "name": "Checklist",
                                "summary": f"Checklist: {done_n}/{len(items)} done",
                                "inside": True, "path": raw_t[:400]}
                        yield _sse(dict(info, type="tool_call"))
                        ok = bool(items)
                        status = "ok" if ok else "error"
                        output = f"Checklist updated: {done_n}/{len(items)} done." if ok else "set_todos requires <todos>."
                        if ok:
                            conv_ctx["todos"] = items
                            yield _sse({"type": "todos", "lane": "a", "model": "a",
                                        "chat_id": chat_id, "items": items})
                        outcomes.append((call, status, output))
                        tools_log.append({"tool": "set_todos", "summary": info["summary"], "lane": "a",
                                          "diff": None, "ok": ok, "status": status, "todos": items})
                        yield _sse({"type": "tool_result", "model": "a", "tool": "set_todos",
                                    "ok": ok, "status": status, "output": output})
                        continue

                    if cname == "ask_user":
                        qparams = call.get("params") or {}
                        question = str(qparams.get("question") or "").strip()
                        options = [str(qparams.get(f"option{i}") or "").strip() for i in range(1, 5)]
                        options = [o for o in options if o][:4]
                        custom = str(qparams.get("custom") or "true").strip().lower() not in ("false", "no", "0")
                        info = {"tool": "ask_user", "model": "a", "name": "Question",
                                "summary": "Question: " + (" ".join(question.split())[:120] or "..."),
                                "inside": True, "path": question[:400]}
                        yield _sse(dict(info, type="tool_call"))
                        answer_text = ""
                        if not question:
                            ok, status, output = False, "error", "ask_user needs a <question>."
                        else:
                            qid = generate_uuidv7()
                            with _questions_lock:
                                _QUESTIONS[qid] = {
                                    "id": qid, "chat_id": chat_id, "question": question,
                                    "options": options, "custom": custom, "lane": "a",
                                    "subagent": None, "answer": None}
                            try:
                                yield _sse({"type": "question", "id": qid, "lane": "a", "model": "a",
                                            "question": question, "options": options, "custom": custom,
                                            "chat_id": chat_id, "subagent": None})
                                _notify("Arena Desktop", "The model is waiting for your answer.", "question")
                                answer_text = yield from _wait_for(lambda qid=qid: _question_answer(qid), QUESTION_TIMEOUT)
                            finally:
                                with _questions_lock:
                                    _QUESTIONS.pop(qid, None)
                            yield _sse({"type": "question_done", "id": qid, "lane": "a",
                                        "answer": answer_text or ""})
                            if answer_text:
                                ok, status, output = True, "ok", f'The user answered: "{answer_text}"'
                            else:
                                ok, status = False, "timeout"
                                output = ("The user did not answer in time. Proceed with your best "
                                          "judgment and state the assumption you made.")
                                answer_text = ""
                        outcomes.append((call, status, output))
                        tools_log.append({"tool": "ask_user", "summary": info["summary"], "lane": "a",
                                          "diff": None, "ok": ok, "status": status, "question": question,
                                          "options": options, "answer": answer_text})
                        yield _sse({"type": "tool_result", "model": "a", "tool": "ask_user",
                                    "ok": ok, "status": status, "output": (output or "")[:4000]})
                        continue

                    if cname == "propose_plan":
                        pparams = call.get("params") or {}
                        plan_text = str(pparams.get("plan") or pparams.get("content") or pparams.get("text") or "").strip()
                        first_line = " ".join((plan_text.splitlines() or [""])[0].split())[:120]
                        info = {"tool": "propose_plan", "model": "a", "name": "Plan",
                                "summary": "Plan: " + (first_line or "..."),
                                "inside": True, "path": plan_text[:400]}
                        yield _sse(dict(info, type="tool_call"))
                        answer_text = ""
                        if not plan_text:
                            ok, status, output = False, "error", "propose_plan needs a <plan> with the steps."
                        else:
                            qid = generate_uuidv7()
                            plan_options = ["Approve plan", "Cancel"]
                            with _questions_lock:
                                _QUESTIONS[qid] = {
                                    "id": qid, "chat_id": chat_id, "kind": "plan",
                                    "question": "Proposed plan", "plan": plan_text[:4000],
                                    "options": plan_options, "custom": True, "lane": "a",
                                    "subagent": None, "answer": None}
                            try:
                                yield _sse({"type": "question", "id": qid, "lane": "a", "model": "a",
                                            "kind": "plan", "question": "Proposed plan", "plan": plan_text[:4000],
                                            "options": plan_options, "custom": True,
                                            "chat_id": chat_id, "subagent": None})
                                _notify("Arena Desktop", "The model proposed a plan for your review.", "question")
                                answer_text = yield from _wait_for(lambda qid=qid: _question_answer(qid), QUESTION_TIMEOUT)
                            finally:
                                with _questions_lock:
                                    _QUESTIONS.pop(qid, None)
                            yield _sse({"type": "question_done", "id": qid, "lane": "a",
                                        "answer": answer_text or ""})
                            low = (answer_text or "").strip().lower()
                            if low == "approve plan":
                                ok, status = True, "approved"
                                output = ("The user approved your plan. Execute it now, step by step, "
                                          "keeping the set_todos checklist updated as you go.")
                            elif low == "cancel":
                                ok, status = False, "cancelled"
                                output = ("The user cancelled the plan. Make no changes; reply briefly "
                                          "and ask how they would like to proceed.")
                            elif answer_text:
                                ok, status = True, "revise"
                                output = (f'The user wants changes to the plan: "{answer_text}". '
                                          "Revise the plan accordingly and present it again with "
                                          "propose_plan - do not start editing yet.")
                            else:
                                ok, status = False, "timeout"
                                output = ("The user did not review the plan in time. Do not make changes; "
                                          "reply with the plan as plain text and finish.")
                                answer_text = ""
                        outcomes.append((call, status, output))
                        tools_log.append({"tool": "propose_plan", "summary": info["summary"], "lane": "a",
                                          "diff": None, "ok": ok, "status": status, "plan": plan_text[:4000],
                                          "answer": answer_text})
                        yield _sse({"type": "tool_result", "model": "a", "tool": "propose_plan",
                                    "ok": ok, "status": status, "output": (output or "")[:4000]})
                        continue

                    if cname == "read_files":
                        rparams = call.get("params") or {}
                        raw_paths = []
                        for key in ("paths", "files"):
                            chunk = str(rparams.get(key) or "")
                            raw_paths += [ln.strip() for ln in chunk.replace(",", "\n").splitlines() if ln.strip()]
                        paths = list(dict.fromkeys(raw_paths))[:8] or ["."]
                        described = [
                            local_tools.describe({"name": "read_file", "params": {"path": p}})
                            for p in paths
                        ]
                        info = dict(described[0], model="a")
                        info["tool"] = "read_files"
                        all_inside = all(bool(d.get("inside", False)) for d in described)
                        info["inside"] = all_inside
                        outside = [p for p, d in zip(paths, described, strict=True) if not d.get("inside", False)]
                        if outside:
                            info["summary"] = "Read (outside workspace: " + ", ".join(outside)[:120] + ")"
                            info["path"] = "\n".join(str(d.get("path") or p) for p, d in zip(paths, described, strict=True))[:800]
                        else:
                            info["summary"] = f"Read {len(paths)} file(s)"
                        yield _sse(dict(info, type="tool_call"))
                        verdict = yield from _permit(perm_mode, "read_file", info)
                        if verdict == "allow":
                            parts_out = []
                            all_ok = True
                            for p_rel in paths:
                                ok_i, out_i = local_tools.run({"name": "read_file", "params": {"path": p_rel}})
                                if not ok_i:
                                    all_ok = False
                                parts_out.append(f"=== {p_rel} ===\n{out_i}")
                            ok, status, output = all_ok, ("ok" if all_ok else "error"), "\n\n".join(parts_out)
                        else:
                            ok, output = False, ""
                            status = ("blocked: plan mode is read-only" if perm_mode == "plan"
                                      else "blocked by safety rules") if verdict == "blocked" else "denied by the user"
                        outcomes.append((call, status, output))
                        tools_log.append({"tool": "read_files", "summary": info["summary"], "lane": "a",
                                          "diff": None, "ok": ok, "status": status})
                        yield _sse({"type": "tool_result", "model": "a", "tool": "read_files",
                                    "ok": ok, "status": status, "output": (output or "")[:4000]})
                        continue

                    mcp_entry = mcp_tools.get(cname)
                    mcp_args = None
                    mcp_error = None
                    if mcp_entry:
                        try:
                            mcp_args = agent.coerce_mcp_arguments(call, mcp_entry.get("input_schema"))
                            args_display = json.dumps(mcp_args, ensure_ascii=False)[:4000]
                        except ValueError as exc:
                            mcp_error = str(exc)
                            args_display = str(call.get("params") or {})[:4000]
                        info = {
                            "tool": cname, "model": "a", "mcp": True,
                            "server": mcp_entry["server"], "mcp_tool": mcp_entry["tool"],
                            "summary": f"MCP {mcp_entry['server']}: {mcp_entry['tool']}",
                            "rel": mcp_entry["server"], "path": args_display, "inside": False,
                        }
                    else:
                        info = dict(local_tools.describe(call), model="a")
                    yield _sse(dict(info, type="tool_call"))
                    if mcp_entry:
                        if mcp_error:
                            ok, output, status = False, mcp_error, "error"
                        else:
                            annotations = mcp_entry.get("annotations") or {}
                            perm_tool = "read_file" if annotations.get("readOnlyHint") is True else "run_cmd"
                            verdict = yield from _permit(perm_mode, perm_tool, info)
                            if verdict == "allow":
                                try:
                                    output = CONNECTORS.call(cname, mcp_args or {})
                                    ok = not str(output).startswith(("MCP Error:", "Error: MCP tool"))
                                except Exception as exc:
                                    ok, output = False, f"{type(exc).__name__}: {exc}"
                                status = "ok" if ok else "error"
                            else:
                                ok, output = False, ""
                                status = ("blocked: plan mode is read-only" if perm_mode == "plan"
                                          else "blocked by safety rules") if verdict == "blocked" else "denied by the user"
                    elif cname not in permissions.KIND:
                        ok, output = local_tools.run(call, stop_event=stop_evt)
                        status = "error"
                    else:
                        verdict = yield from _permit(perm_mode, cname, info)
                        if verdict == "allow":
                            if cname in ("write_file", "edit_file", "delete"):
                                _checkpoint_capture(conv_ctx, "a", info)
                            ok, output = local_tools.run(call, stop_event=stop_evt)
                            status = "ok" if ok else "error"
                        else:
                            ok, output = False, ""
                            status = ("blocked: plan mode is read-only" if perm_mode == "plan"
                                      else "blocked by safety rules") if verdict == "blocked" else "denied by the user"
                    outcomes.append((call, status, output))
                    tools_log.append({"tool": cname, "summary": info.get("summary"), "lane": "a",
                                      "diff": info.get("diff"), "ok": ok, "status": status})
                    yield _sse({"type": "tool_result", "model": "a", "tool": cname,
                                "rel": info.get("rel"), "ok": ok, "status": status,
                                "output": (output or "")[:4000]})

                if _stopped() or rnd == max_rounds:
                    if rnd == max_rounds and not _stopped():
                        yield _sse({"type": "notice", "text": f"Stopped after {max_rounds} tool rounds. Send 'continue' to keep going."})
                    break
                turn_prompt = agent.format_results(outcomes, artifact_dir=ws_root / agent.ARTIFACTS_DIR)
                if rnd == max_rounds - 1:
                    turn_prompt += ("\n[Arena Desktop] You are near the tool-round limit for this reply. "
                                    "Finish the current step now and answer with your final summary; do not start new tool work.")
                answer += "\n\n"
                yield _sse({"type": "text", "text": "\n\n", "model": "a"})
                yield _sse({"type": "round", "n": rnd + 1})
        except Exception as exc:
            LOG.exception("provider %s turn failed", prov.id)
            error_msg = f"{prov.name} error: {exc}"
            yield _sse({"type": "error", "code": prov.id, "message": error_msg,
                        "provider": prov.id})
        finally:
            clean_answer, checkpoints = _persist_turn()
        done_ev = {
            "type": "done",
            "text_a": clean_answer,
            "text_b": "",
            "dual": False,
            "chat_id": chat_id,
            "provider": prov.id,
            "msg_index": max(0, len(messages) - 1),
            "history_chars": _history_chars(messages),
        }
        if checkpoints:
            done_ev["checkpoints"] = checkpoints
        yield _sse(done_ev)

    return Response(
        stream_with_context(_sse_wrap(generate(), chat_id=chat_id, already_reserved=already_reserved)),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _api_chat_impl():
    global _current_chat_id, _conversation_history, _ui_mode, _ui_modality
    data = request.get_json(silent=True) or {}
    # Work out the track once per request; helpers below read it.
    req_track = str(data.get("track") or "arena").strip().lower()
    _set_track("google" if req_track == "google" else "arena")
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "Empty message"}), 400
    extra_prov = providers.get_provider(req_track)
    if extra_prov is not None:
        pid_chat = data.get("chat_id") or str(uuid.uuid4())
        if not _validate_chat_id(pid_chat):
            return jsonify({"error": "Invalid chat ID", "code": "bad_request"}), 400
        probe = _load_chat(pid_chat) or {}
        if probe and probe.get("source") and probe.get("source") != extra_prov.id:
            return jsonify({"error": f"This chat belongs to another provider. Start a new {extra_prov.name} tab.",
                            "code": "wrong_track"}), 400
        if _chat_generating(pid_chat):
            return jsonify({"error": "This chat is still working on the previous message.",
                            "code": "busy"}), 409
        _stop.clear()
        _chat_stop_event(pid_chat).clear()
        req_model = str(data.get("model_id") or data.get("model_a") or data.get("model") or "").strip()
        req_tools = data.get("tools")
        _generation_started(pid_chat)
        try:
            return _provider_track_stream(extra_prov, pid_chat, message,
                                          workspace_hint=str(data.get("workspace") or ""),
                                          model_id=req_model,
                                          tools_enabled=None if req_tools is None else bool(req_tools),
                                          already_reserved=True)
        except Exception:
            _generation_finished(pid_chat)
            raise
    client = get_client()
    if data.get("track") == "google":
        google_id = data.get("chat_id") or str(uuid.uuid4())
        if not _validate_chat_id(google_id):
            return jsonify({"error": "Invalid chat ID", "code": "bad_request"}), 400
        # A Google turn must never rewrite an Arena chat: the two tracks keep
        # separate lists, and re-labelling would hide the other chat.
        probe = _load_chat(google_id) or {}
        if probe and probe.get("source") != "google":
            return jsonify({"error": "This chat belongs to Arena. Start a new Google AI mode chat.",
                            "code": "wrong_track"}), 400
        if _chat_generating(google_id):
            return jsonify({"error": "This chat is still working on the previous message.",
                            "code": "busy"}), 409
        _stop.clear()
        _chat_stop_event(google_id).clear()
        _generation_started(google_id)
        try:
            return _google_track_stream(google_id, message, already_reserved=True)
        except Exception:
            _generation_finished(google_id)
            raise
    if not _signed_in_somewhere(client):
        return jsonify({"error": "Not signed in. Press Sign in first.", "code": "auth"}), 401
    chat_id = data.get("chat_id") or str(uuid.uuid4())
    if not isinstance(chat_id, str) or not _validate_chat_id(chat_id):
        return jsonify({"error": "Invalid chat ID", "code": "bad_request"}), 400
    if _chat_generating(chat_id):
        return jsonify({"error": "This chat is still working on the previous message. "
                        "Other chats can be used meanwhile.", "code": "busy"}), 409
    _generation_started(chat_id)
    return _api_chat_arena_impl(data, client, message, chat_id)


def _api_chat_arena_impl(data, client, message, chat_id):
    global _current_chat_id, _conversation_history, _ui_mode, _ui_modality
    handed_off = False
    try:
        existing = _load_chat(chat_id) or {}
        locked = any(isinstance(m, dict) and m.get("role") in ("user", "assistant")
                     for m in (existing.get("messages") or []))
        req_mode = data.get("mode") if isinstance(data.get("mode"), str) and data.get("mode") else _ui_mode
        req_modality = (data.get("modality") if isinstance(data.get("modality"), str)
                        and data.get("modality") else _ui_modality)
        if locked:
            req_mode, req_modality = contracts.normalize_ui_selection(
                existing.get("mode"), existing.get("modality"))
            if req_modality == "auto":
                req_modality = "text"
        else:
            if req_mode == "agent" or (req_modality == "auto" and req_mode != "battle") \
                    or (req_modality == "auto" and existing.get("eval_id")):
                req_modality = "text"
        selection_error = _selection_error(req_mode, req_modality)
        if selection_error:
            return jsonify({"error": selection_error, "code": "unsupported_selection"}), 400
        _ui_mode, _ui_modality = req_mode, req_modality
        client.active_mode = contracts.api_mode(_ui_mode)
        client.active_modality = contracts.api_modality(_ui_modality)
        mode, modality = contracts.validate_ui_selection(_ui_mode, _ui_modality)
        if req_mode == "battle" and req_modality == "auto" and not locked and not existing.get("eval_id"):
            raw_attachments = data.get("attachments") if isinstance(data.get("attachments"), list) else []
            has_image = any(
                isinstance(item, dict) and str(item.get("contentType") or item.get("mediaType")
                                               or item.get("type") or item.get("mimeType") or "").startswith("image/")
                for item in raw_attachments)
            # Release the global setup lock across the up-to-20s auto-modality network call.
            released = False
            try:
                _chat_setup_lock.release()
                released = True
            except RuntimeError:
                released = False
            try:
                modality = _resolve_auto_modality(message, has_image=has_image)
            finally:
                if released:
                    _chat_setup_lock.acquire()
            req_modality = {"chat": "text", "webdev": "code"}.get(modality, modality)
            _ui_mode, _ui_modality = req_mode, req_modality
            client.active_mode = contracts.api_mode(_ui_mode)
            client.active_modality = modality
        model_a, model_b = data.get("model_id") or None, data.get("model_id_b") or None
        fanout_models = [str(m) for m in (data.get("fanout_models") or [])
                         if isinstance(m, (str, int)) and str(m)][0:4]
        if len(fanout_models) < 2:
            fanout_models = []
        if fanout_models and not model_a:
            model_a = fanout_models[0]
        if locked:
            if req_mode in ("direct", "side-by-side"):
                model_a, model_b = existing.get("model_a"), existing.get("model_b")
            elif req_mode in ("battle", "agent"):
                model_a = model_b = None

        if req_mode == "battle":
            if model_a or model_b:
                return jsonify({"error": "Battle mode does not accept chosen models; Arena selects both models.",
                                "code": "unsupported_selection"}), 400
        elif req_mode == "agent":
            if model_a or model_b:
                return jsonify({"error": "Agent mode does not accept a chosen model; its model is assigned automatically.",
                                "code": "unsupported_selection"}), 400
            auto = _auto_agent_model(required_inputs=_attachment_kinds(data.get("attachments")))
            model_a = auto.get("model_id", auto.get("id")) if auto else None
        else:
            if not model_a:
                return jsonify({"error": "Pick a model first: Direct and Side by Side need one.", "code": "bad_request"}), 400
            allowed_ids = _allowed_model_ids(req_mode, req_modality)
            if allowed_ids and str(model_a) not in allowed_ids:
                return jsonify({"error": "That model is not available for this mode and modality in Arena's catalog.",
                                "code": "unsupported_selection"}), 400
            if fanout_models and allowed_ids and any(str(mid) not in allowed_ids for mid in fanout_models):
                return jsonify({"error": "One fan-out model is not available for this mode and modality in Arena's catalog.",
                                "code": "unsupported_selection"}), 400
            if req_mode == "direct" and model_b:
                return jsonify({"error": "Direct mode accepts exactly one model.", "code": "unsupported_selection"}), 400
            if req_mode == "side-by-side":
                if not model_b:
                    return jsonify({"error": "Pick a second model for Side by Side.", "code": "bad_request"}), 400
                if str(model_a) == str(model_b):
                    return jsonify({"error": "Side by Side compares two different models.", "code": "unsupported_selection"}), 400
                if allowed_ids and str(model_b) not in allowed_ids:
                    return jsonify({"error": "Model B is not available for this mode and modality in Arena's catalog.",
                                    "code": "unsupported_selection"}), 400
        if modality == "video" and len(message) > contracts.VIDEO_MESSAGE_MAX_LENGTH:
            return jsonify({"error": f"Video prompts can be up to {contracts.VIDEO_MESSAGE_MAX_LENGTH} characters. "
                            "Shorten the prompt and send again.", "code": "too_large"}), 400
        _current_chat_id = chat_id
        _stop.clear()
        _chat_stop_event(chat_id).clear()
        agent_backend = None
        if req_mode == "agent":
            stored_backend = existing.get("agent_backend") or ((existing.get("native") or {}).get("backend"))
            requested_backend = data.get("agent_backend") if data.get("agent_backend") in ("arena", "local") else None
            agent_backend = stored_backend or requested_backend or "local"
        native_turn = req_mode == "agent" and agent_backend == "arena"
        turn_attachments, attachment_error = _request_attachments(data, native_turn)
        if attachment_error:
            return jsonify({"error": attachment_error, "code": "unsupported_attachment"}), 400
        if turn_attachments and req_mode in ("direct", "side-by-side"):
            attachment_targets = []
            if req_mode == "direct" and fanout_models:
                attachment_targets.extend((mid, "A fan-out model") for mid in fanout_models)
            else:
                attachment_targets.append((model_a, "Model A" if req_mode == "side-by-side" else "The selected model"))
            if req_mode == "side-by-side":
                attachment_targets.append((model_b, "Model B"))
            for target_id, target_label in attachment_targets:
                model_error = _model_attachment_error(target_id, turn_attachments, target_label)
                if model_error:
                    return jsonify({"error": model_error, "code": "unsupported_attachment_model"}), 400
        if req_mode == "agent" and agent_backend == "arena":
            tz = data.get("timezone") if isinstance(data.get("timezone"), str) else None
            title = existing.get("title") or message[:50]
            nat_history = list(existing.get("messages") or [])
            user_entry = {"role": "user", "text": message}
            if turn_attachments:
                user_entry["attachments"] = turn_attachments
            nat_history.append(user_entry)
            _conversation_history = nat_history
            try:
                _save_chat(chat_id, title=title, messages=list(nat_history), mode="agent",
                           modality="text", model_a=None, model_b=None,
                           eval_id=(existing.get("native") or {}).get("session_id") or existing.get("eval_id"),
                           agent_backend="arena", native=existing.get("native"))
            except Exception:
                LOG.exception("native chat early save failed")
            base_native_prefix = ""
            native_mem_hash = existing.get("memory_hash")
            native_digest = existing.get("pending_digest") or ""
            if _memory_enabled():
                block, mem_hash = _memory_block(_chosen_ws(), exclude_chat_id=chat_id)
                fresh_native = not (existing.get("native") or {}).get("session_id")
                if block and (fresh_native or native_digest or mem_hash != native_mem_hash):
                    base_native_prefix += block
                    native_mem_hash = mem_hash
            if native_digest:
                base_native_prefix += _digest_block(native_digest)

            def native_generate():
                _tl.error = None
                yield _sse({"type": "meta", "dual": False, "mode": "agent", "modality": "text",
                            "chat_id": chat_id, "permission_mode": _perm_mode(),
                            "names": {"a": "Agent", "b": None}})
                # Run gateway auto-start inside the streaming generator (outside _chat_setup_lock)
                # so starting cloudflared never blocks other chat tabs.
                native_prefix = base_native_prefix
                gateway_key = existing.get("gateway_session") or ""
                gateway_block = ""
                try:
                    gateway_block = _gateway_injection(data)
                    current_key = _gateway_session_key() if gateway_block else ""
                    fresh_session = not (existing.get("native") or {}).get("session_id")
                    if gateway_block and current_key and (fresh_session or current_key != gateway_key):
                        native_prefix += gateway_block + "\n"
                        gateway_key = current_key
                        LOG.info("gateway: injected session block into %s native chat",
                                 "new" if fresh_session else "continued")
                    if gateway_block and data.get("tools") is not False:
                        handle = _register_subagent_context(chat_id, client, tz)
                        if handle:
                            native_prefix += _subagent_guide(handle) + "\n"
                except Exception:
                    LOG.exception("gateway injection failed")
                native_message = native_prefix + message
                cfg = load_config()
                if data.get("tools") is not False and _gateway_enabled(cfg) and cfg.get("gateway_auto") is not False and not gateway_block:
                    yield _sse({"type": "notice", "model": "a", "text":
                                "Gateway is not ready. The agent cannot access local tools or start sub-agents on this turn; check Settings → Gateway."})
                out = {"text": "", "reasoning": "", "tools": [], "files": [],
                       "native": existing.get("native"), "error": None}
                saved = False
                session_persisted = bool((existing.get("native") or {}).get("session_id"))
                try:
                    run = _native_agent_run(client, native_message, existing, tz, result=out,
                                            files=turn_attachments or None)
                    returned = None
                    while True:
                        try:
                            event = next(run)
                        except StopIteration as stop:
                            returned = stop.value
                            break
                        if not session_persisted and (out.get("native") or {}).get("session_id"):
                            session_persisted = True
                            try:
                                _save_chat(chat_id, title=title, messages=list(nat_history), mode="agent",
                                           modality="text", model_a=None, model_b=None,
                                           eval_id=out["native"]["session_id"],
                                           agent_backend="arena", native=out["native"],
                                           gateway_session=gateway_key or None)
                            except Exception:
                                LOG.exception("native chat session save failed")
                        yield event
                    if returned is not None:
                        out = returned
                    if out.get("files") and data.get("tools") is not False:
                        bridge_state = out.get("native") or existing.get("native") or {}
                        out["native"] = bridge_state
                        yield from _native_file_bridge(out["files"], bridge_state)
                finally:
                    if not saved:
                        saved = True
                        reply = {"role": "assistant", "text": out.get("text", ""), "text_b": "",
                                 "names": {"a": "Agent", "b": None}}
                        if out.get("reasoning"):
                            reply["reasoning"] = out["reasoning"]
                        if out.get("tools"):
                            reply["tools"] = out["tools"]
                        if out.get("error") and not out.get("text"):
                            reply["error"] = out["error"]
                        nat_history.append(reply)
                        native_state = out.get("native") or existing.get("native")
                        try:
                            _save_chat(chat_id, title=title, messages=nat_history, mode="agent",
                                       modality="text", model_a=None, model_b=None,
                                       eval_id=(native_state or {}).get("session_id"),
                                       agent_backend="arena", native=native_state,
                                       memory_hash=native_mem_hash,
                                       gateway_session=gateway_key or None,
                                       pending_digest=("" if native_digest else None))
                        except Exception:
                            LOG.exception("native chat save failed")
                yield _sse({"type": "done", "text_a": out.get("text", ""), "text_b": "",
                            "dual": False, "chat_id": chat_id,
                            "history_chars": _history_chars(nat_history)})

            handed_off = True
            return Response(
                stream_with_context(_sse_wrap(native_generate(), chat_id=chat_id, already_reserved=True)),
                mimetype="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        existing_pair = contracts.normalize_ui_selection(existing.get("mode"), existing.get("modality")) if existing else (None, None)
        if existing_pair[1] == "auto" and (existing.get("messages") or existing.get("eval_id")):
            existing_pair = (existing_pair[0], "text")
        same = bool(existing) and existing_pair == (req_mode, req_modality)
        if req_mode == "agent" and same:
            preferred = _auto_agent_model(existing.get("model_a"),
                                          required_inputs=_attachment_kinds(turn_attachments))
            if preferred:
                model_a = preferred.get("model_id", preferred.get("id"))
        if req_mode == "agent" and agent_backend == "local" and turn_attachments:
            if not model_a:
                return jsonify({"error": "No available Agent model accepts this attachment. "
                                "Remove the attachment or try again after the model catalog refreshes.",
                                "code": "unsupported_attachment_model"}), 400
            model_error = _model_attachment_error(model_a, turn_attachments, "The automatic Agent model")
            if model_error:
                return jsonify({"error": model_error, "code": "unsupported_attachment_model"}), 400
        eval_id = existing.get("eval_id") if same else None
        wire_attachments = [
            {key: item[key] for key in ("name", "contentType", "url") if item.get(key)}
            for item in turn_attachments
        ]
        conv = {"eval_id": eval_id, "new": not eval_id, "mode": mode, "modality": modality,
                "model_a": model_a, "model_b": model_b, "chat_id": chat_id,
                "auto_model": req_mode == "agent", "reasoning": {"a": "", "b": ""},
                "lane_errors": {"a": [], "b": []},
                "attachments": wire_attachments or None,
                "guide_sent": bool(existing.get("tools_guide")),
                "mcp_guide_hash": existing.get("mcp_guide_hash"),
                "skills_hash": existing.get("skills_hash"),
                "memory_hash": existing.get("memory_hash"),
                "delegate_sent": bool(existing.get("delegate_guide")),
                "title": existing.get("title") or message[:50], "tools": []}
        history = list(existing.get("messages") or [])
        user_entry = {"role": "user", "text": message}
        if turn_attachments:
            user_entry["attachments"] = turn_attachments
        history.append(user_entry)
        _conversation_history = history
        if conv["new"] and not conv.get("eval_id"):
            conv["eval_id"] = generate_uuidv7()
        try:
            _save_chat(chat_id, title=conv["title"], messages=list(history), mode=req_mode,
                       modality=req_modality, model_a=model_a, model_b=model_b,
                       eval_id=conv.get("eval_id") if not conv["new"] else None,
                       tools_guide=bool(existing.get("tools_guide")) or None,
                       agent_backend=(agent_backend if req_mode == "agent" else None))
        except Exception:
            LOG.exception("chat early save failed")
        conv["prefix"] = ""
        conv["digest_used"] = False
        if modality not in ("image", "video"):
            digest = existing.get("pending_digest") or ""
            if _memory_enabled():
                block, mem_hash = _memory_block(_chosen_ws(), exclude_chat_id=chat_id)
                if block and (conv["new"] or digest or mem_hash != conv.get("memory_hash")):
                    conv["prefix"] += block
                    conv["memory_hash"] = mem_hash
            if digest:
                conv["prefix"] += _digest_block(digest)
                conv["digest_used"] = True
        ui_mode, ui_modality = req_mode, req_modality
        if ui_mode == "agent":
            names = {"a": "Agent", "b": None}
        elif ui_mode == "battle":
            names = {"a": _model_name(model_a) or "Arena model", "b": _model_name(model_b) or "Arena model"}
        else:
            names = {"a": _model_name(model_a), "b": _model_name(model_b)}
        dual = mode in ("battle", "side-by-side")
        tools_req = data.get("tools")
        if data.get("tools") is False:
            conv["mirror_ok"] = False
        tools_on = (ui_mode == "agent" and tools_req is not False) or (
            ui_mode != "agent"
            and _chosen_ws() is not None and modality in ("chat", "search")
            and (tools_req is None or tools_req is True))
        conv["allow_delegate"] = bool(tools_on) and not existing.get("parent_id")

        def generate():
            _tl.error = None
            yield _sse({"type": "meta", "dual": dual, "mode": ui_mode, "modality": ui_modality,
                        "chat_id": conv["chat_id"], "permission_mode": _perm_mode(), "names": names})
            send = (conv.get("prefix") or "") + message
            if modality == "webdev" and not dual and not conv["new"]:
                changed, note = _local_edits(_code_root(conv["chat_id"], conv["title"], "a", conv["mode"]))
                if changed:
                    send = note + send
                    yield _sse({"type": "notice", "text": "Sent your local edits to the AI: " + ", ".join(changed)})
            history_chars = _history_chars(history)
            out = {"a": "", "b": ""}
            partial = {"a": "", "b": ""}
            saved = False
            reply = None

            def _persist():
                nonlocal saved, reply
                if saved:
                    return reply
                saved = True
                final_a = out.get("a") or partial["a"]
                final_b = out.get("b") or partial["b"]
                clean = agent.strip_tool_calls if (tools_on or fanout_models) else str
                reply = {"role": "assistant", "text": clean(final_a), "text_b": clean(final_b), "names": names}
                reasoning = conv.get("reasoning") or {}
                if reasoning.get("a"):
                    reply["reasoning"] = reasoning["a"]
                if reasoning.get("b"):
                    reply["reasoning_b"] = reasoning["b"]
                if conv["tools"]:
                    reply["tools"] = conv["tools"]
                ckpts = {l: (conv.get(f"_checkpoint_{l}") or {}).get("id")
                         for l in ("a", "b") if (conv.get(f"_checkpoint_{l}") or {}).get("id")}
                if ckpts:
                    reply["checkpoints"] = ckpts
                if conv.get("sandbox"):
                    reply["sandbox"] = conv["sandbox"]
                if dual or modality == "webdev":
                    arena_ids = conv.get("last_arena_ids") or {}
                    if arena_ids.get("a") and (not dual or arena_ids.get("b")):
                        reply["arena_message_ids"] = arena_ids
                if conv.get("preview_artifacts"):
                    reply["artifacts"] = conv["preview_artifacts"]
                lane_errors = {key: list(values) for key, values in (conv.get("lane_errors") or {}).items() if values}
                if lane_errors:
                    reply["lane_errors"] = lane_errors
                if not (final_a or final_b) and _tl.error:
                    reply["error"] = _tl.error
                history.append(reply)
                try:
                    _save_chat(conv["chat_id"], title=conv["title"], messages=history, mode=ui_mode,
                               modality=ui_modality, model_a=model_a, model_b=model_b,
                               eval_id=(conv.get("eval_id") if not conv["new"] else None),
                               tools_guide=bool(tools_on) or bool(existing.get("tools_guide")),
                               agent_backend=("local" if ui_mode == "agent" else None),
                               mcp_guide_hash=conv.get("mcp_guide_hash"),
                               skills_hash=conv.get("skills_hash"),
                               memory_hash=conv.get("memory_hash"),
                               delegate_guide=bool(conv.get("delegate_sent")),
                               pending_digest=("" if conv.get("digest_used") else None))
                except Exception:
                    LOG.exception("chat save failed")
                return reply

            try:
                if fanout_models:
                    runner = _fanout_run(client, message, conv, fanout_models)
                elif tools_on:
                    runner = _agent_run(client, send, conv)
                else:
                    runner = _turn_auto(client, send, conv)
                returned = None
                while True:
                    try:
                        chunk = next(runner)
                    except StopIteration as stop:
                        returned = stop.value
                        break
                    # Track streamed text deltas so mid-stream disconnects still persist partial output.
                    if isinstance(chunk, str) and chunk.startswith("data: "):
                        try:
                            ev_obj = json.loads(chunk[6:].strip())
                            if isinstance(ev_obj, dict) and ev_obj.get("type") == "text":
                                lane_key = "b" if ev_obj.get("model") == "b" else "a"
                                if ev_obj.get("replace"):
                                    partial[lane_key] = str(ev_obj.get("text") or "")
                                else:
                                    partial[lane_key] += str(ev_obj.get("text") or "")
                        except ValueError:
                            pass
                    yield chunk
                out = returned or {"a": "", "b": ""}
                if modality == "webdev" and not _tl.error:
                    yield from _collect_webdev_previews(client, conv)
            finally:
                _persist()

            if (not reply["text"].strip() and not reply["text_b"].strip()
                    and modality in ("chat", "search")
                    and not conv.get("media_saved") and not conv["tools"] and not _tl.error):
                yield _sse({"type": "notice", "level": "warn",
                            "text": "The model returned an empty reply. In a long conversation this usually "
                                    "means Arena's context limit for this chat was reached — press Compact "
                                    "(next to Workspace Sync) to continue here with a fresh context."})
            total_chars = _history_chars(history)
            warn_at = CONTEXT_WARN_CHARS * 5 // 8 if tools_on else CONTEXT_WARN_CHARS
            if history_chars < warn_at <= total_chars:
                yield _sse({"type": "notice", "level": "warn",
                            "text": f"This conversation is getting long (~{total_chars // 1000}k characters) "
                                    "and may be close to Arena's context limit. Press Compact (next to "
                                    "Workspace Sync) to continue in a fresh session with a summary — "
                                    "otherwise replies may start coming back empty."})
            done_event = {"type": "done", "text_a": out["a"], "text_b": out["b"], "dual": dual,
                          "chat_id": conv["chat_id"], "history_chars": total_chars,
                          "msg_index": len(history) - 1}
            if reply.get("arena_message_ids"):
                done_event["arena_message_ids"] = reply["arena_message_ids"]
            if reply.get("checkpoints"):
                done_event["checkpoints"] = reply["checkpoints"]
            yield _sse(done_event)

        handed_off = True
        return Response(
            stream_with_context(_sse_wrap(generate(), chat_id=chat_id, already_reserved=True)),
            mimetype="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )
    finally:
        if not handed_off:
            _generation_finished(chat_id)


# ---------- Guard, permissions, engine, diagnostics, workspace ----------

@app.route("/api/diag/dump", methods=["POST", "GET"])
def api_diag_dump():
    reason = str(request.values.get("reason") or "manual dump")
    try:
        from arena import diag
        diag.dump_threads(reason)
        LOG.warning("[diag] dump on demand: %s", reason)
        return jsonify({"ok": True, "reason": reason,
                        "trace": str(diag.trace_path())})
    except Exception as exc:
        LOG.exception("diag dump failed")
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/diag", methods=["POST"])
def api_diag():
    data = request.get_json(silent=True) or {}
    message = str(data.get("message") or "")[:400]
    kind = str(data.get("kind") or "info")
    try:
        from arena import diag
        if kind in ("error", "slow"):
            LOG.warning("[ui] %s", message)
        else:
            diag.note(f"[ui] {message}")
    except Exception:
        LOG.exception("diag sink failed")
    return jsonify({"ok": True})


@app.before_request
def _diag_request_start():
    """Diagnostics: every HTTP request, its thread and its arrival time.

    A freeze that happens while a request is in flight is invisible in a normal
    log. This records the start of every call with the thread that runs it, so
    the last line before silence names the exact request that never returned.
    """
    try:
        from arena import diag
        if diag.enabled():
            diag.note(f"HTTP {request.method} {request.path} "
                      f"(thread {threading.current_thread().name})")
            _diag_mark(request.path)
    except Exception:
        pass


@app.after_request
def _diag_request_end(response):
    """Diagnostics: how long the request took, so slow ones stand out."""
    try:
        from arena import diag
        if diag.enabled():
            started = getattr(_diag_tl, "started", None)
            if started is not None:
                cost = time.time() - started
                level = diag.LOG.warning if cost >= 1.0 else diag.LOG.info
                level("[diag] HTTP %s %s -> %s in %.2fs",
                      request.method, request.path, response.status_code, cost)
    except Exception:
        pass
    return response


_diag_tl = threading.local()


def _diag_mark(path: str) -> None:
    _diag_tl.started = time.time()
    _diag_tl.path = path


@app.before_request
def _local_same_origin_only():
    """Only this app's own page may drive the API: blocks other sites, DNS rebinding and generated previews."""
    if request.host.rsplit(":", 1)[0] not in ("127.0.0.1", "localhost"):
        return jsonify({"error": "Unknown host"}), 403
    # Boot screen polls readiness before any token exists: never 403 it.
    if request.method == "GET" and request.path == "/api/readiness":
        return None
    if request.path.startswith("/api/"):
        token = request.headers.get("X-Arena-Token") or ""
        instance = request.headers.get("X-Arena-Instance-Token") or ""
        handoff = (request.path == "/api/deep-link" and request.method == "POST" and INSTANCE_TOKEN
                   and hmac.compare_digest(instance, str(INSTANCE_TOKEN)))
        if not handoff and not hmac.compare_digest(token, _API_TOKEN):
            return jsonify({"error": "Missing or invalid API token"}), 403
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return None
    origin = request.headers.get("Origin")
    if origin and origin != request.host_url.rstrip("/"):
        return jsonify({"error": "Cross-origin request blocked"}), 403
    if (request.path.startswith("/api/") and request.get_data() and not request.is_json
            and request.path != "/api/uploads"):
        return jsonify({"error": "JSON body required"}), 415
    if (request.path.startswith("/api/") and request.is_json and request.get_data()
            and request.path != "/api/uploads"):
        parsed = request.get_json(silent=True)
        if parsed is not None and not isinstance(parsed, dict):
            return jsonify({"error": "JSON object body required"}), 400
    return None


@app.route("/api/permission-mode", methods=["GET", "POST"])
def api_permission_mode():
    if request.method == "POST":
        mode = (request.get_json(silent=True) or {}).get("mode")
        if mode not in permissions.MODES:
            return jsonify({"ok": False, "error": f"Unknown permission mode: {mode}"}), 400
        _settings_store({"permission_mode": mode})
    mode = permissions.normalize(_settings_value("permission_mode"))
    return jsonify({"ok": True, "mode": mode, "label": permissions.MODES[mode],
                    "modes": permissions.MODES, "track": _request_track()})


@app.route("/api/permissions")
def api_permissions():
    return jsonify(BROKER.pending())


@app.route("/api/permissions/<pid>", methods=["POST"])
def api_permission_answer(pid):
    decision = (request.get_json(silent=True) or {}).get("decision")
    if decision not in ("allow", "always", "deny"):
        return jsonify({"ok": False, "error": "decision must be allow, always or deny"}), 400
    if not BROKER.resolve(pid, decision):
        return jsonify({"ok": False, "error": "This request was already answered or has expired."}), 404
    return jsonify({"ok": True})


@app.route("/api/engine")
def api_engine():
    return jsonify(dict(ENGINE.state(), desktop=_engine_on()))


@app.route("/api/engine/show", methods=["POST"])
def api_engine_show():
    if not _engine_on():
        return jsonify({"ok": False, "error": "The arena.ai window exists only in the desktop app."}), 400
    ENGINE.show()
    return jsonify({"ok": True})


@app.route("/api/engine/hide", methods=["POST"])
def api_engine_hide():
    if _engine_on():
        ENGINE.close_pane()
    return jsonify({"ok": True})


@app.route("/api/stop", methods=["POST"])
def api_stop():
    data = request.get_json(silent=True) or {}
    chat_id = data.get("chat_id")
    if chat_id:
        # Stop only this chat; other chats keep working.
        _chat_stop_event(str(chat_id)).set()
        cancelled = _NATIVE_SUBAGENTS.cancel_parent(str(chat_id))
    else:
        _stop.set()
        with _generation_lock:
            for ev in _chat_stops.values():
                ev.set()
        cancelled = BROKER.cancel_all() + _NATIVE_SUBAGENTS.cancel_all()
    if _engine_on() and ENGINE.challenge == "recaptcha":
        ENGINE.cancel_check()
    return jsonify({"ok": True, "cancelled": cancelled})


@app.route("/api/doctor")
def api_doctor():
    """Check each outside contract the app relies on and explain failures in plain words."""
    checks = []

    def add(name, ok, detail):
        checks.append({"name": name, "ok": ok, "detail": detail})

    client = get_client()
    html = ""
    try:
        r = requests.get(contracts.ORIGIN, timeout=15, headers={"User-Agent": client.session.headers.get("User-Agent", "")})
        html = r.text
        add("arena.ai reachable", r.status_code == 200, f"HTTP {r.status_code}" if r.status_code == 200
            else contracts.classify_error(r.status_code, html[:4000])["message"])
    except requests.RequestException as e:
        add("arena.ai reachable", False, f"Network error: {e}")
    live = (ENGINE.page_site_key() if _engine_on() and ENGINE.ready() else None) or contracts.discover_site_keys(html).get("v3")
    if not live:
        add("reCAPTCHA key", None, "not found in the page; the engine falls back to the built-in key")
    else:
        add("reCAPTCHA key", True, "matches the built-in key" if live == contracts.KEYS["v3"]
            else "arena.ai uses a new key; the engine reads it from the page, so chats keep working")
    try:
        models = _catalog_models()
        add("Model catalog", bool(models), f"{len(models)} models" if models
            else "empty: arena.ai may have changed /nextjs-api/model-catalog")
    except Exception as e:
        add("Model catalog", False, str(e))
    st = ENGINE.state()
    if _engine_on():
        add("arena.ai engine", st["ready"], "ready" if st["ready"] else
            (f"waiting for a {st['challenge']} check: press Show arena.ai" if st["challenge"]
             else f"loading ({st['host'] or 'no page yet'})"))
    else:
        add("arena.ai engine", None, "off: run Arena Desktop for in-app sign-in and human checks")
    if _signed_in_somewhere(client):
        user, err = _check_session(client, force=True)
        add("Session", bool(user), (user.get("email") or "guest session") if user else (err or "not signed in"))
    else:
        add("Session", False, "not signed in")
    ws = _workspace_dir()
    try:
        ws.mkdir(parents=True, exist_ok=True)
        probe = ws / ".arena-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        add("Workspace writable", True, str(ws))
    except OSError as e:
        add("Workspace writable", False, f"{ws}: {e}")
    add("Contract overrides", None if _overrides else True,
        ", ".join(_overrides) if _overrides else "none (built-in contracts)")
    return jsonify({"checks": checks, "permission_mode": _perm_mode()})


def _allowed_root(raw) -> Path | None:
    try:
        p = Path(str(raw or "")).expanduser().resolve()
    except (OSError, ValueError):
        return None
    for base in (workspace.PROJECTS_DIR.resolve(), _workspace_dir().resolve()):
        if p == base or base in p.parents:
            return p
    return None


@app.route("/api/workspace")
def api_workspace():
    root = _workspace_dir()
    return jsonify({"workspace": str(root), "exists": root.is_dir(), "projects_dir": str(workspace.PROJECTS_DIR),
                    "panel_root": str(_panel_workspace_root()), "projects": workspace.list_projects(),
                    "track": _request_track()})


@app.route("/api/workspace/graph/stats")
def api_workspace_graph_stats():
    root = _panel_workspace_root()
    if not root.is_dir():
        return jsonify({"indexed": False, "status": "empty", "files": 0, "nodes": 0, "edges": 0})
    from arena.code_graph import CodeGraph
    sync_flag = str(request.args.get("sync", "1")).strip().lower() not in ("0", "false", "no")
    return jsonify(CodeGraph(root).stats(sync_first=sync_flag))


def _workspace_panel_path(rel: str = "."):
    root = _panel_workspace_root()
    value = (rel or ".").strip()
    if value in ("", "."):
        return root, root
    candidate = Path(value).expanduser()
    if candidate.is_absolute():
        raise PermissionError("Workspace panel paths must be relative")
    target = (root / candidate).resolve()
    if target != root and root not in target.parents:
        raise PermissionError("Access denied: outside the workspace folder")
    return target, root


@app.route("/api/workspace/tree")
def api_workspace_tree():
    try:
        target, root = _workspace_panel_path(request.args.get("path", "."))
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify({"error": f"Workspace is unavailable: {e}"}), 500
    if not target.is_dir():
        return jsonify({"error": "Not a directory"}), 400
    try:
        limit = max(1, min(500, int(request.args.get("limit", "300"))))
    except ValueError:
        limit = 300
    entries = []
    truncated = False
    try:
        children = sorted(target.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError as e:
        return jsonify({"error": str(e)}), 500
    for child in children:
        if child.name == ".arena-write-test":
            continue
        if len(entries) >= limit:
            truncated = True
            break
        try:
            stat = child.stat()
            entries.append({
                "name": child.name,
                "path": child.relative_to(root).as_posix(),
                "is_dir": child.is_dir(),
                "size": stat.st_size if child.is_file() else 0,
                "modified_at": datetime.fromtimestamp(stat.st_mtime, timezone.utc).isoformat(),
            })
        except OSError:
            continue
    rel = "." if target == root else target.relative_to(root).as_posix()
    return jsonify({"root": str(root), "path": rel, "entries": entries, "truncated": truncated})


@app.route("/api/workspace/file")
def api_workspace_file():
    try:
        target, root = _workspace_panel_path(request.args.get("path", ""))
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if not target.is_file():
        return jsonify({"error": "File not found"}), 404
    if target.stat().st_size > 512 * 1024:
        return jsonify({"error": "File is too large for preview (512 KB limit)"}), 400
    try:
        data = target.read_bytes()
    except OSError as e:
        return jsonify({"error": str(e)}), 500
    if b"\x00" in data[:8192]:
        return jsonify({"error": "Binary files cannot be previewed as text"}), 415
    return jsonify({
        "path": target.relative_to(root).as_posix(),
        "name": target.name,
        "size": len(data),
        "content": data.decode("utf-8", errors="replace"),
    })


@app.route("/api/workspace/download")
def api_workspace_download():
    # Raw bytes for drag-from-tree-into-composer: the client wraps them in
    # a File and runs the normal attachment upload (same limits apply).
    try:
        target, _root = _workspace_panel_path(request.args.get("path", ""))
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if not target.is_file():
        return jsonify({"error": "File not found"}), 404
    if target.stat().st_size > 30 * 1024 * 1024:
        return jsonify({"error": "File is too large to attach (30 MB limit)"}), 400
    return send_file(target, as_attachment=True, download_name=target.name)


@app.route("/api/workspace/preview/<path:subpath>")
def api_workspace_preview(subpath):
    # Inline serving for the workspace preview: relative assets of an HTML
    # page resolve inside the workspace like a tiny static server. Path
    # containment via _workspace_panel_path; the document itself is
    # sandboxed by CSP (opaque origin, scripts cannot reach the app API).
    try:
        target, _root = _workspace_panel_path(subpath)
    except PermissionError as e:
        return jsonify({"error": str(e)}), 403
    if not target.is_file():
        return jsonify({"error": "File not found"}), 404
    if target.stat().st_size > 30 * 1024 * 1024:
        return jsonify({"error": "File is too large to preview (30 MB limit)"}), 400
    import mimetypes
    mime, _enc = mimetypes.guess_type(target.name)
    resp = send_file(target, mimetype=mime or "application/octet-stream", conditional=True)
    resp.headers["Content-Security-Policy"] = "sandbox allow-scripts allow-modals allow-popups"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


def _sync_workspace_dir_for_all_tracks(cfg: dict, path_str: str) -> None:
    """Keep Arena and Google tabs inside the active workspace on the same folder."""
    scoped = dict(cfg.get("google_settings") or {})
    if path_str:
        cfg["workspace_dir"] = path_str
        scoped["workspace_dir"] = path_str
    else:
        cfg.pop("workspace_dir", None)
        scoped.pop("workspace_dir", None)
    if scoped or "google_settings" in cfg:
        cfg["google_settings"] = scoped


def _workspace_id_for_path(path_str: str) -> str:
    return "ws-" + hashlib.sha1(path_str.encode("utf-8")).hexdigest()[:10]


def _workspaces_load() -> dict:
    """Return normalized multi-workspace state from config.json.

    Always includes the built-in ``general`` workspace (no project folder)
    first, followed by any saved project folder workspaces. Migrates an
    existing top-level ``workspace_dir`` automatically on first read.
    """
    cfg = load_config()
    raw_list = cfg.get("workspaces")
    items = []
    seen_paths = set()
    if isinstance(raw_list, list):
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            path_str = _norm_workspace_path(entry.get("path"))
            if not path_str or path_str in seen_paths:
                continue
            seen_paths.add(path_str)
            ws_id = str(entry.get("id") or _workspace_id_for_path(path_str))
            name = str(entry.get("name") or Path(path_str).name or path_str).strip()
            items.append({"id": ws_id, "name": name, "path": path_str})
    # Ensure the currently selected workspace_dir is represented in the list.
    current_dir = _norm_workspace_path(cfg.get("workspace_dir"))
    if current_dir and current_dir not in seen_paths:
        items.append({
            "id": _workspace_id_for_path(current_dir),
            "name": Path(current_dir).name or current_dir,
            "path": current_dir,
        })
        seen_paths.add(current_dir)
    active_id = str(cfg.get("active_workspace_id") or "")
    valid_ids = {"general"} | {it["id"] for it in items}
    if active_id not in valid_ids:
        if current_dir:
            match = next((it["id"] for it in items if it["path"] == current_dir), "general")
            active_id = match
        else:
            active_id = "general"
    chats = _list_chats()
    counts = {"general": 0}
    for it in items:
        counts[it["path"]] = 0
    for chat in chats:
        if chat.get("parent_id"):
            continue
        cws = _norm_workspace_path(chat.get("workspace"))
        if cws and cws in counts:
            counts[cws] += 1
        elif not cws:
            counts["general"] += 1
    out = [{"id": "general", "name": "General", "path": "", "builtin": True,
            "chat_count": counts["general"]}]
    for it in items:
        out.append({
            "id": it["id"],
            "name": it["name"],
            "path": it["path"],
            "builtin": False,
            "exists": Path(it["path"]).is_dir(),
            "chat_count": counts.get(it["path"], 0),
        })
    active = next((w for w in out if w["id"] == active_id), out[0])
    return {
        "workspaces": out,
        "active_id": active["id"],
        "active_path": active["path"],
    }


def _workspaces_save_items(_cfg: dict, folder_items: list, active_id: str) -> None:
    clean_items = [
        {"id": it["id"], "name": it["name"], "path": it["path"]}
        for it in folder_items if it.get("path")
    ]
    active_path = next((it["path"] for it in folder_items if it["id"] == active_id), "")

    def _apply(cfg: dict) -> None:
        cfg["workspaces"] = clean_items
        cfg["active_workspace_id"] = active_id
        _sync_workspace_dir_for_all_tracks(cfg, active_path)

    _update_config(_apply)


@app.route("/api/workspaces", methods=["GET", "POST"])
def api_workspaces():
    if request.method == "GET":
        return jsonify({"ok": True, **_workspaces_load()})
    payload = request.get_json(silent=True) or {}
    raw = str(payload.get("path") or "").strip().strip('"')
    if not raw:
        return jsonify({"ok": False, "error": "No folder given"}), 400
    root = Path(raw).expanduser()
    if not root.is_absolute():
        return jsonify({"ok": False, "error": "Use a full folder path, like /home/you/project"}), 400
    root = root.resolve()
    if root == Path(root.anchor) or root == Path.home().resolve():
        return jsonify({"ok": False, "error": "Pick a project folder, not a whole drive or your home folder."}), 400
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Cannot use that folder: {e}"}), 400
    path_str = str(root)
    state = _workspaces_load()
    folder_items = [w for w in state["workspaces"] if not w.get("builtin")]
    existing = next((w for w in folder_items if w["path"] == path_str), None)
    if existing:
        active_id = existing["id"]
    else:
        active_id = _workspace_id_for_path(path_str)
        name = str(payload.get("name") or root.name or path_str).strip()
        folder_items.append({"id": active_id, "name": name, "path": path_str})
    cfg = load_config()
    _workspaces_save_items(cfg, folder_items, active_id)
    updated = _workspaces_load()
    return jsonify({"ok": True, **updated})


@app.route("/api/workspaces/switch", methods=["POST"])
def api_workspaces_switch():
    payload = request.get_json(silent=True) or {}
    target_id = str(payload.get("id") or "").strip()
    state = _workspaces_load()
    folder_items = [w for w in state["workspaces"] if not w.get("builtin")]
    valid_ids = {"general"} | {w["id"] for w in folder_items}
    if target_id not in valid_ids:
        return jsonify({"ok": False, "error": "Workspace not found"}), 404
    cfg = load_config()
    _workspaces_save_items(cfg, folder_items, target_id)
    return jsonify({"ok": True, **_workspaces_load()})


@app.route("/api/workspaces/<ws_id>", methods=["DELETE"])
@app.route("/api/workspaces/<ws_id>/remove", methods=["POST"])
def api_workspaces_remove(ws_id):
    if ws_id == "general":
        return jsonify({"ok": False, "error": "The General workspace cannot be removed."}), 400
    state = _workspaces_load()
    folder_items = [w for w in state["workspaces"] if not w.get("builtin")]
    kept = [w for w in folder_items if w["id"] != ws_id]
    if len(kept) == len(folder_items):
        return jsonify({"ok": False, "error": "Workspace not found"}), 404
    active_id = state["active_id"]
    if active_id == ws_id:
        active_id = kept[-1]["id"] if kept else "general"
    cfg = load_config()
    _workspaces_save_items(cfg, kept, active_id)
    return jsonify({"ok": True, **_workspaces_load()})


@app.route("/api/workspace/set", methods=["POST"])
def api_workspace_set():
    payload = request.get_json(silent=True) or {}
    track = "google" if str(payload.get("track") or "").lower() == "google" else "arena"
    _set_track(track)
    if payload.get("clear"):
        state = _workspaces_load()
        folder_items = [w for w in state["workspaces"] if not w.get("builtin")]
        cfg = load_config()
        if payload.get("track") == "google":
            def _clear_google_ws(cfg: dict) -> None:
                scoped = dict(cfg.get("google_settings") or {})
                scoped.pop("workspace_dir", None)
                cfg["google_settings"] = scoped
            _update_config(_clear_google_ws)
        else:
            _workspaces_save_items(cfg, folder_items, "general")
        return jsonify({"ok": True, "workspace": str(_workspace_dir()), "cleared": True,
                        "track": track})
    raw = (payload.get("path") or "").strip().strip('"')
    if not raw:
        return jsonify({"ok": False, "error": "No folder given"}), 400
    root = Path(raw).expanduser()
    if not root.is_absolute():
        return jsonify({"ok": False, "error": "Use a full folder path, like /home/you/project"}), 400
    root = root.resolve()
    if root == Path(root.anchor) or root == Path.home().resolve():
        return jsonify({"ok": False, "error": "Pick a project folder, not a whole drive or your home folder."}), 400
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return jsonify({"ok": False, "error": f"Cannot use that folder: {e}"}), 400
    path_str = str(root)
    state = _workspaces_load()
    folder_items = [w for w in state["workspaces"] if not w.get("builtin")]
    existing = next((w for w in folder_items if w["path"] == path_str), None)
    if existing:
        ws_id = existing["id"]
    else:
        ws_id = _workspace_id_for_path(path_str)
        folder_items.append({"id": ws_id, "name": root.name or path_str, "path": path_str})
    cfg = load_config()
    if payload.get("track") == "google":
        def _set_google_ws(cfg: dict) -> None:
            scoped = dict(cfg.get("google_settings") or {})
            scoped["workspace_dir"] = path_str
            cfg["google_settings"] = scoped
        _update_config(_set_google_ws)
    else:
        _workspaces_save_items(cfg, folder_items, ws_id)
    return jsonify({"ok": True, "workspace": path_str, "track": track, "workspace_id": ws_id})


@app.route("/api/workspace/save", methods=["POST"])
def api_workspace_save():
    """The user pressed Save to disk on a code answer: that click is the approval."""
    data = request.get_json(silent=True) or {}
    key = (data.get("chat_id") or _current_chat_id, data.get("lane") or "a")
    item = _last_webdev.get(key)
    if not item:
        return jsonify({"ok": False, "error": "No code files from this chat to save. Send a Code message first."}), 404
    root = workspace.project_dir(key[0], item["title"], key[1], base=_chosen_ws())
    plan = workspace.plan_project(root, item["files"])
    written, deleted = workspace.apply_project(plan)
    return jsonify({"ok": True, "root": str(root), "written": written, "deleted": deleted,
                    "files": plan["files"], "preview": _preview_url(root)})


@app.route("/api/workspace/zip")
def api_workspace_zip():
    root = _allowed_root(request.args.get("path"))
    if not root or not root.is_dir():
        return jsonify({"error": "Only project folders can be zipped."}), 403
    try:
        archive = workspace.zip_dir(root)
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 413
    return send_file(io.BytesIO(archive), mimetype="application/zip", as_attachment=True,
                     download_name=f"{root.parent.name}-{root.name}.zip")


@app.route("/api/workspace/open", methods=["POST"])
def api_workspace_open():
    root = _allowed_root((request.get_json(silent=True) or {}).get("path"))
    if not root or not root.is_dir():  # folders only: opening a file would run it
        return jsonify({"ok": False, "error": "Only project folders can be opened."}), 403
    opener = shutil.which("xdg-open")
    if not opener:
        return jsonify({"ok": False, "error": "No system file manager opener (xdg-open) was found.", "path": str(root)}), 400
    try:
        subprocess.Popen([opener, str(root)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True)
    except Exception as exc:
        return jsonify({"ok": False, "error": f"Could not open the folder: {exc}", "path": str(root)}), 500
    return jsonify({"ok": True})


# ---------- Workspace Git panel ----------
# Deliberately narrow: status/diff/stage/unstage/commit inside the folder
# already selected as Workspace.  No shell, no push/pull, no branch changes,
# and no operation on a parent repository when Workspace is only a subfolder.

_GIT_DIFF_LIMIT = 200_000
_GIT_MAX_PATHS = 250


class _GitError(RuntimeError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def _git_run(root: Path, args, check=True, timeout=30):
    executable = shutil.which("git")
    if not executable:
        raise _GitError("Git is not installed or is not available on PATH.", 501)
    env = dict(os.environ)
    env.update({"GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    safe_flags = [
        "-c", "core.fsmonitor=false",
        "-c", "core.sshCommand=false",
        "-c", "protocol.ext.allow=never",
    ]
    try:
        result = subprocess.run(
            [executable, *safe_flags, "-C", str(root), *args],
            cwd=str(root), capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, env=env)
    except subprocess.TimeoutExpired as exc:
        raise _GitError(f"Git {' '.join(args[:2])} timed out.", 408) from exc
    except OSError as exc:
        raise _GitError(f"Could not run Git: {exc}", 500) from exc
    if check and result.returncode != 0:
        detail = (result.stderr or result.stdout or "Git command failed.").strip()
        raise _GitError(detail[:1200] or "Git command failed.", 400)
    return result


def _git_repo_root() -> Path:
    root = _panel_workspace_root()
    if not root.is_dir():
        raise _GitError("Choose an existing Workspace folder first.", 400)
    result = _git_run(root, ["rev-parse", "--show-toplevel"], check=False)
    if result.returncode != 0:
        raise _GitError("The selected Workspace folder is not a Git repository.", 404)
    top = Path(result.stdout.strip()).expanduser().resolve()
    if top != root:
        raise _GitError(
            "The Git panel works only when the selected Workspace is the repository root. "
            f"Select {top} as the Workspace folder to use it.", 400)
    return root


def _git_validate_paths(values, root: Path):
    if not isinstance(values, list) or not values:
        raise _GitError("Choose at least one file.", 400)
    if len(values) > _GIT_MAX_PATHS:
        raise _GitError(f"Choose no more than {_GIT_MAX_PATHS} files at a time.", 400)
    paths = []
    for value in values:
        if not isinstance(value, str) or not value.strip() or value.strip() == ".":
            raise _GitError("One Git path is empty or invalid.", 400)
        try:
            raw_cand = root / value.strip()
            if raw_cand.is_symlink():
                raise PermissionError("Refusing to operate on a symlink in Git.")
            target, checked_root = _workspace_panel_path(value)
        except PermissionError as exc:
            raise _GitError(str(exc), 403) from exc
        if checked_root != root or target == root:
            raise _GitError("Git paths must name files or folders inside the Workspace.", 400)
        rel = target.relative_to(root).as_posix()
        if rel not in paths:
            paths.append(rel)
    return paths


def _git_status_payload(root: Path):
    branch = _git_run(root, ["branch", "--show-current"]).stdout.strip()
    detached = not branch
    if detached:
        head = _git_run(root, ["rev-parse", "--short", "HEAD"], check=False)
        branch = head.stdout.strip() or "No commits yet"

    raw = _git_run(root, ["status", "--porcelain=v1", "-z", "--untracked-files=normal"]).stdout
    records = [part for part in raw.split("\0") if part]
    files = []
    index = 0
    while index < len(records):
        record = records[index]
        index += 1
        if len(record) < 4:
            continue
        x_status, y_status = record[0], record[1]
        path = record[3:]
        original = None
        if x_status in "RC" or y_status in "RC":
            if index < len(records):
                original = records[index]
                index += 1
        untracked = x_status == "?" and y_status == "?"
        conflict = (x_status == "U" or y_status == "U" or
                    (x_status + y_status) in {"AA", "DD"})
        files.append({
            "path": path,
            "orig_path": original,
            "index_status": x_status,
            "worktree_status": y_status,
            "staged": bool(not untracked and x_status not in (" ", "?")),
            "unstaged": bool(not untracked and y_status not in (" ", "?")),
            "untracked": untracked,
            "conflict": conflict,
        })

    commits = []
    log = _git_run(root, ["log", "-5", "--pretty=format:%H%x1f%h%x1f%s%x1f%cr%x1e"], check=False)
    if log.returncode == 0:
        for chunk in log.stdout.split("\x1e"):
            Fields = chunk.strip("\n").split("\x1f")
            if len(Fields) == 4 and Fields[0]:
                commits.append({"hash": Fields[0], "short_hash": Fields[1],
                                "subject": Fields[2], "relative_time": Fields[3]})
    staged_count = sum(1 for item in files if item["staged"])
    unstaged_count = sum(1 for item in files if item["unstaged"])
    untracked_count = sum(1 for item in files if item["untracked"])
    return {
        "ok": True, "available": True, "root": str(root), "branch": branch,
        "detached": detached, "files": files, "staged_count": staged_count,
        "unstaged_count": unstaged_count, "untracked_count": untracked_count,
        "clean": not files, "recent_commits": commits,
    }


@app.route("/api/workspace/git/status")
def api_workspace_git_status():
    try:
        return jsonify(_git_status_payload(_git_repo_root()))
    except _GitError as exc:
        return jsonify({"ok": False, "available": False, "error": str(exc)}), exc.status


@app.route("/api/workspace/git/diff")
def api_workspace_git_diff():
    try:
        root = _git_repo_root()
        paths = _git_validate_paths([request.args.get("path", "")], root)
        path = paths[0]
        staged = request.args.get("staged") == "1"
        untracked = _git_run(root, ["ls-files", "--others", "--exclude-standard", "--", path]).stdout.strip()
        if untracked and not staged:
            return jsonify({"ok": True, "path": path, "staged": False, "untracked": True,
                            "diff": "", "truncated": False,
                            "message": "Untracked file. Stage it to include it in Git; its contents are still available in Files."})
        args = ["diff", "--no-ext-diff", "--no-textconv", "--no-color"]
        if staged:
            args.append("--cached")
        args.extend(["--", path])
        diff = _git_run(root, args).stdout
        return jsonify({"ok": True, "path": path, "staged": staged, "untracked": False,
                        "diff": diff[:_GIT_DIFF_LIMIT], "truncated": len(diff) > _GIT_DIFF_LIMIT})
    except _GitError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status


def _git_mutation(action: str):
    root = _git_repo_root()
    data = request.get_json(silent=True) or {}
    if action == "commit":
        message = str(data.get("message") or "").strip()
        if not message:
            raise _GitError("Write a commit message first.", 400)
        if len(message) > 5000:
            raise _GitError("The commit message is too long (5,000 characters maximum).", 400)
        staged = _git_run(root, ["diff", "--cached", "--quiet"], check=False)
        if staged.returncode == 0:
            raise _GitError("Stage at least one change before committing.", 400)
        if staged.returncode not in (0, 1):
            raise _GitError((staged.stderr or "Could not inspect staged changes.").strip()[:1200], 400)
        _git_run(root, ["commit", "-m", message], timeout=120)
        payload = _git_status_payload(root)
        payload["committed"] = payload["recent_commits"][0] if payload["recent_commits"] else None
        return payload

    if action == "stage" and data.get("all") is True:
        _git_run(root, ["add", "-A", "--", "."])
        return _git_status_payload(root)
    paths = _git_validate_paths(data.get("paths"), root)
    if action == "stage":
        _git_run(root, ["add", "--", *paths])
    elif action == "unstage":
        has_head = _git_run(root, ["rev-parse", "--verify", "HEAD"], check=False).returncode == 0
        if has_head:
            _git_run(root, ["restore", "--staged", "--", *paths])
        else:
            _git_run(root, ["rm", "--cached", "-r", "--", *paths])
    else:  # pragma: no cover - routes constrain the action
        raise _GitError("Unknown Git action.", 400)
    return _git_status_payload(root)


@app.route("/api/workspace/git/stage", methods=["POST"])
def api_workspace_git_stage():
    try:
        return jsonify(_git_mutation("stage"))
    except _GitError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status


@app.route("/api/workspace/git/unstage", methods=["POST"])
def api_workspace_git_unstage():
    try:
        return jsonify(_git_mutation("unstage"))
    except _GitError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status


@app.route("/api/workspace/git/commit", methods=["POST"])
def api_workspace_git_commit():
    try:
        return jsonify(_git_mutation("commit"))
    except _GitError as exc:
        return jsonify({"ok": False, "error": str(exc)}), exc.status


# ---------- Arena account connectors (official, live from arena.ai) ----------
#
# arena.ai exposes its Agent Mode connectors under /api/connectors: a live
# catalog ({slug, displayName, description, logoUrl, authStatus}), a status
# endpoint, POST /:slug/link-token (Merge/AgentHandler link widget token),
# DELETE /:slug and POST /sync.  Fetching the catalog live means connectors
# Arena adds later appear here automatically.  Connecting runs the same
# AgentHandlerLink widget arena.ai's own page uses, inside the separate Arena
# window, so the authorization lands on the signed-in Arena account.  These
# account connectors serve Arena's native Agent on the website; the local
# Agent below uses local MCP servers instead.

_CONNECTOR_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_connector_link_pending: dict | None = None

_LINK_WIDGET_JS = r"""
(function () {
  var TOKEN = __TOKEN__;
  window.__apLink = { state: 'loading', error: null };
  function fail(e) { window.__apLink = { state: 'error', error: String((e && e.message) || e) }; }
  function start() {
    try {
      var config = {
        linkToken: TOKEN,
        onSuccess: function () { window.__apLink = { state: 'success', error: null }; },
        onExit: function () {
          if (window.__apLink.state !== 'success') window.__apLink = { state: 'exit', error: null };
        },
        onValidationError: function (e) {
          window.__apLink = { state: 'error', error: String((e && (e.detail || e.message)) || 'validation error') };
        }
      };
      window.AgentHandlerLink.initialize(Object.assign({}, config, { onReady: function () {
        try {
          window.AgentHandlerLink.openLink(config);
          if (window.__apLink.state === 'loading') window.__apLink = { state: 'open', error: null };
        } catch (e) { fail(e); }
      }}));
    } catch (e) { fail(e); }
  }
  if (window.AgentHandlerLink) { start(); return 'started'; }
  var s = document.createElement('script');
  s.src = 'https://ah-cdn.merge.dev/initialize.js';
  s.onload = start;
  s.onerror = function () { fail('widget script failed to load'); };
  document.body.appendChild(s);
  return 'started';
})()
"""


def _valid_connector_slug(slug) -> bool:
    return isinstance(slug, str) and bool(_CONNECTOR_SLUG_RE.match(slug))


def _normalize_arena_connector(raw, statuses: dict | None = None) -> dict | None:
    if not isinstance(raw, dict):
        return None
    slug = raw.get("slug")
    if not _valid_connector_slug(slug):
        return None
    status = raw.get("authStatus")
    if statuses and slug in statuses:
        status = statuses[slug]
    if status not in ("connected", "disconnected", "unusable"):
        status = "disconnected"
    name = raw.get("displayName")
    if not (isinstance(name, str) and name.strip()):
        name = slug
    description = raw.get("description") if isinstance(raw.get("description"), str) else ""
    logo = None
    for key in ("logoUrl", "logo_url", "iconUrl", "icon_url", "imageUrl", "image_url", "logo", "icon"):
        value = raw.get(key)
        if isinstance(value, dict):
            value = value.get("url") or value.get("src")
        if isinstance(value, str) and value.strip():
            logo = value.strip()
            break
    if logo:
        if logo.startswith("//"):
            logo = "https:" + logo
        elif logo.startswith("/"):
            logo = contracts.ORIGIN + logo
        if not logo.startswith(("https://", "http://", "data:image/")):
            logo = None
    return {"slug": slug, "name": name, "description": description,
            "logo_url": logo, "auth_status": status, "connected": status == "connected"}


def _fetch_arena_connectors():
    """Live Arena connector catalog merged with per-account statuses.

    Returns (connectors, error, http_status)."""
    data, error, status = _arena_get_json(contracts.PATHS["connectors"], timeout=35)
    if error:
        return None, error, status
    raw_list = data.get("connectors") if isinstance(data, dict) else None
    if not isinstance(raw_list, list):
        return None, "arena.ai returned an unexpected connectors reply", status or 502
    statuses = {}
    sdata, serr, _ = _arena_get_json(contracts.PATHS["connectors_status"], timeout=35)
    if not serr and isinstance(sdata, dict) and isinstance(sdata.get("connectors"), list):
        for item in sdata["connectors"]:
            if isinstance(item, dict) and isinstance(item.get("slug"), str):
                statuses[item["slug"]] = item.get("authStatus")
    out, seen = [], set()
    for raw in raw_list:
        norm = _normalize_arena_connector(raw, statuses)
        if norm and norm["slug"] not in seen:
            seen.add(norm["slug"])
            out.append(norm)
    return out, None, 200


def _connector_link_state() -> dict:
    raw = ENGINE.run_script("window.__apLink ? JSON.stringify(window.__apLink) : null")
    if isinstance(raw, str) and raw:
        try:
            data = json.loads(raw)
        except ValueError:
            return {}
        if isinstance(data, dict):
            return data
    return {}


@app.route("/api/arena-connectors")
def api_arena_connectors():
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "connectors": [], "error": "Not signed in", "code": "auth"}), 401
    connectors, error, status = _fetch_arena_connectors()
    if error:
        code = 503 if status == 0 else (status or 502)
        return jsonify({"ok": False, "connectors": [], "error": error, "code": "arena_connectors"}), code
    return jsonify({"ok": True, "connectors": connectors, "source": "arena"})


@app.route("/api/arena-connectors/<slug>/connect", methods=["POST"])
def api_arena_connector_connect(slug):
    global _connector_link_pending
    if not _valid_connector_slug(slug):
        return jsonify({"ok": False, "error": "Invalid connector slug"}), 400
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "error": "Not signed in", "code": "auth"}), 401
    if not _engine_on():
        return jsonify({"ok": False, "code": "engine_required",
                        "error": "Connecting an Arena connector needs the desktop app: "
                                 "the authorization widget opens inside the Arena window.",
                        "fallback_url": contracts.ORIGIN + "/agent"}), 400
    if (_connector_link_pending and _connector_link_pending.get("slug") == slug
            and time.time() - _connector_link_pending.get("started", 0) < 600
            and _connector_link_state().get("state") in ("loading", "ready", "open")):
        ENGINE.show()
        return jsonify({"ok": True, "pending": True, "slug": slug})
    if not ENGINE.wait_ready(30):
        ENGINE.show()
        hint = (f"arena.ai is waiting for a {ENGINE.challenge} check" if ENGINE.challenge
                else "arena.ai window is still loading")
        return jsonify({"ok": False, "code": "engine_not_ready",
                        "error": f"{hint}. Finish it in the Arena window, then try again."}), 503
    quoted = urllib.parse.quote(slug, safe="")
    data, error, status = _arena_get_json(
        contracts.PATHS["connector_link_token"].format(slug=quoted), timeout=35, method="POST")
    if error:
        code = 503 if status == 0 else (status or 502)
        return jsonify({"ok": False, "error": error, "code": "arena_connectors"}), code
    token = data.get("linkToken") if isinstance(data, dict) else None
    if not isinstance(token, str) or not token:
        return jsonify({"ok": False, "error": "arena.ai did not return a link token for this connector."}), 502
    ENGINE.show()
    result = ENGINE.run_script(_LINK_WIDGET_JS.replace("__TOKEN__", json.dumps(token)))
    if result not in (None, "started"):
        return jsonify({"ok": False, "code": "engine_script",
                        "error": "Could not open the authorization widget in the Arena window."}), 502
    _connector_link_pending = {"slug": slug, "started": time.time(), "synced": False}
    return jsonify({"ok": True, "pending": True, "slug": slug})


@app.route("/api/arena-connectors/<slug>/connect/poll")
def api_arena_connector_connect_poll(slug):
    global _connector_link_pending
    if not _valid_connector_slug(slug):
        return jsonify({"ok": False, "error": "Invalid connector slug"}), 400
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "error": "Not signed in", "code": "auth"}), 401
    pending = _connector_link_pending if _connector_link_pending and _connector_link_pending.get("slug") == slug else None
    state = _connector_link_state().get("state") if _engine_on() else None
    started = pending.get("started", 0) if pending else 0
    # arena.ai's own flow syncs accounts once the widget reports success.  A
    # delayed one-off sync also covers the state being unreadable (for example
    # the Arena page navigated while the widget was open).
    if pending and not pending.get("synced") and (state == "success" or (state is None and time.time() - started > 30)):
        _arena_get_json(contracts.PATHS["connectors_sync"], timeout=35, method="POST")
        pending["synced"] = True
    connectors, error, _status = _fetch_arena_connectors()
    entry = next((c for c in connectors or [] if c["slug"] == slug), None)
    connected = bool(entry and entry["connected"])

    def finish(payload):
        global _connector_link_pending
        _connector_link_pending = None
        if _engine_on():
            ENGINE.hide()
        return jsonify(payload)

    if connected:
        return finish({"ok": True, "done": True, "connected": True, "slug": slug,
                       "connectors": connectors or []})
    if state == "error":
        detail = _connector_link_state().get("error") or "authorization widget failed"
        return finish({"ok": False, "done": True, "connected": False, "outcome": "error",
                       "error": f"Arena connector authorization failed: {detail}"})
    if state == "exit" or not pending or time.time() - started > 600:
        outcome = "exit" if state == "exit" else "timeout"
        return finish({"ok": True, "done": True, "connected": False, "outcome": outcome, "slug": slug})
    if error:
        return jsonify({"ok": True, "done": False, "connected": False, "state": state, "warning": error})
    return jsonify({"ok": True, "done": False, "connected": False, "state": state, "slug": slug})


@app.route("/api/arena-connectors/<slug>/disconnect", methods=["POST"])
def api_arena_connector_disconnect(slug):
    if not _valid_connector_slug(slug):
        return jsonify({"ok": False, "error": "Invalid connector slug"}), 400
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"ok": False, "error": "Not signed in", "code": "auth"}), 401
    quoted = urllib.parse.quote(slug, safe="")
    _data, error, status = _arena_get_json(
        contracts.PATHS["connector"].format(slug=quoted), timeout=35, method="DELETE")
    if error:
        code = 503 if status == 0 else (status or 502)
        return jsonify({"ok": False, "error": error, "code": "arena_connectors"}), code
    connectors, _lerr, _ = _fetch_arena_connectors()
    return jsonify({"ok": True, "slug": slug, "connectors": connectors or []})


# ---------- Native Arena Agent ----------

_NATIVE_AGENT_FILL_JS = r"""
(function () {
  var text = %s;
  var tries = 0;
  function setNative(el, v) {
    var proto = el.tagName === 'TEXTAREA' ? window.HTMLTextAreaElement.prototype
      : window.HTMLInputElement.prototype;
    var desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, v); else el.value = v;
    el.dispatchEvent(new InputEvent('input', {bubbles: true, data: v, inputType: 'insertText'}));
    el.dispatchEvent(new Event('change', {bubbles: true}));
  }
  function attempt() {
    tries += 1;
    var el = document.querySelector('textarea:not([disabled])')
      || document.querySelector('[contenteditable="true"]');
    if (el) {
      el.focus();
      if (el.tagName === 'TEXTAREA' || el.tagName === 'INPUT') setNative(el, text);
      else {
        document.execCommand('selectAll', false, null);
        document.execCommand('insertText', false, text);
      }
      window.__apNativeFill = 'filled';
      return;
    }
    if (tries < 40) setTimeout(attempt, 500); else window.__apNativeFill = 'not-found';
  }
  attempt();
  return 'scheduled';
})()
"""


@app.route("/api/agent/native", methods=["POST"])
def api_agent_native():
    """Open Arena's native Agent Mode in the Arena window and pre-fill the prompt.

    The native agent runs on Arena's own runtime (separate from evaluations),
    so nothing shows up as a Direct chat and no single model is exposed.
    The local Agent loop remains available for folder tools.
    """
    client = get_client()
    if not _signed_in_somewhere(client):
        return jsonify({"error": "Not signed in. Press Sign in first.", "code": "auth"}), 401
    data = request.get_json(silent=True) or {}
    message = (data.get("message") or "").strip()
    if not message:
        return jsonify({"error": "Empty message"}), 400
    fallback = f"{contracts.ORIGIN}/agent"
    if not _engine_on():
        return jsonify({"ok": False, "code": "engine_required", "fallback_url": fallback,
                        "error": "Native Arena Agent opens in the desktop app's arena.ai window."}), 400
    ENGINE.open_path("/agent")
    ENGINE.show()

    def _fill():
        try:
            if ENGINE.wait_ready(30):
                ENGINE.run_script(_NATIVE_AGENT_FILL_JS % json.dumps(message, ensure_ascii=False))
        except Exception:
            LOG.exception("native agent prompt fill failed")

    threading.Thread(target=_fill, daemon=True).start()
    return jsonify({"ok": True, "url": fallback})


# ---------- MCP connectors ----------

def _connector_error(e):
    if isinstance(e, KeyError):
        return jsonify({"ok": False, "error": str(e)}), 404
    if isinstance(e, ValueError):
        return jsonify({"ok": False, "error": str(e)}), 400
    return jsonify({"ok": False, "error": f"{type(e).__name__}: {e}"}), 500


@app.route("/api/connectors")
def api_connectors():
    return jsonify(CONNECTORS.list())


@app.route("/api/connectors/reload", methods=["POST"])
def api_connectors_reload():
    return jsonify(CONNECTORS.list())


@app.route("/api/connectors/config/open", methods=["POST"])
def api_connectors_config_open():
    try:
        path = connectors.open_config_file(CONNECTORS.config_path)
    except Exception as e:
        return _connector_error(e)
    return jsonify({"ok": True, "path": str(path)})


@app.route("/api/connectors/preset", methods=["POST"])
def api_connectors_preset():
    data = request.get_json(silent=True) or {}
    try:
        result = CONNECTORS.install_preset(str(data.get("preset_id") or ""), data.get("values") or {})
        server = None
        if data.get("connect", True):
            server = CONNECTORS.connect(str(data.get("preset_id") or ""), timeout=60)
            result = CONNECTORS.list()
        return jsonify(dict(result, server=server))
    except Exception as e:
        return _connector_error(e)


@app.route("/api/connectors/cli", methods=["POST"])
def api_connectors_cli():
    data = request.get_json(silent=True) or {}
    try:
        name = connectors.validate_server_name(str(data.get("name") or ""))
        result = CONNECTORS.add_cli(
            name,
            str(data.get("command") or ""),
            env=data.get("env") if isinstance(data.get("env"), dict) else {},
            cwd=str(data.get("cwd") or "") or None,
            description=str(data.get("description") or ""),
        )
        server = None
        if data.get("connect", True):
            server = CONNECTORS.connect(name, timeout=60)
            result = CONNECTORS.list()
        return jsonify(dict(result, server=server))
    except Exception as e:
        return _connector_error(e)


@app.route("/api/connectors/<name>/connect", methods=["POST"])
def api_connector_connect(name):
    try:
        server = CONNECTORS.connect(name, timeout=60)
        return jsonify(dict(CONNECTORS.list(), server=server))
    except Exception as e:
        return _connector_error(e)


@app.route("/api/connectors/<name>/test", methods=["POST"])
def api_connector_test(name):
    return api_connector_connect(name)


@app.route("/api/connectors/<name>/disconnect", methods=["POST"])
def api_connector_disconnect(name):
    CONNECTORS.disconnect(name)
    return jsonify(CONNECTORS.list())


@app.route("/api/connectors/<name>/enabled", methods=["POST"])
def api_connector_enabled(name):
    data = request.get_json(silent=True) or {}
    try:
        return jsonify(CONNECTORS.set_enabled(name, bool(data.get("enabled"))))
    except Exception as e:
        return _connector_error(e)


@app.route("/api/connectors/<name>/delete", methods=["POST"])
def api_connector_delete(name):
    try:
        return jsonify(CONNECTORS.remove(name))
    except Exception as e:
        return _connector_error(e)


def _is_public_https_url(url: str) -> bool:
    """Validate an HTTPS URL points solely to a public, non-loopback, non-private IP."""
    import ipaddress
    import socket
    u = urllib.parse.urlparse(url)
    host = (u.hostname or "").strip().lower()
    if u.scheme != "https" or not host or host in ("localhost", "localhost.localdomain"):
        return False
    cgnat = ipaddress.ip_network("100.64.0.0/10")

    def _ip_ok(ip_str: str) -> bool:
        try:
            addr = ipaddress.ip_address(ip_str)
        except ValueError:
            return False
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_unspecified or addr.is_reserved):
            return False
        if isinstance(addr, ipaddress.IPv4Address) and addr in cgnat:
            return False
        return True

    try:
        # Direct IP literal check first
        ipaddress.ip_address(host)
        return _ip_ok(host)
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, u.port or 443, type=socket.SOCK_STREAM)
    except OSError:
        return False
    if not infos:
        return False
    return all(_ip_ok(info[4][0]) for info in infos)


def _download_public_https(
    url: str,
    *,
    max_bytes: int,
    timeout: int = 60,
    max_redirects: int = 5,
) -> tuple[bytes, str, str]:
    """Stream-download a public HTTPS URL with per-hop SSRF validation and hard byte cap."""
    cur_url = str(url or "").strip()
    r = None
    for _hop in range(max_redirects + 1):
        if not _is_public_https_url(cur_url):
            raise ValueError("Only public https links are allowed.")
        r = requests.get(cur_url, timeout=timeout, stream=True, allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            next_url = urllib.parse.urljoin(cur_url, r.headers["Location"])
            r.close()
            r = None
            cur_url = next_url
            continue
        break
    if r is None:
        raise ValueError("Too many redirects.")
    try:
        r.raise_for_status()
        chunks = []
        total_len = 0
        for chunk in r.iter_content(1 << 16):
            if not chunk:
                continue
            chunks.append(chunk)
            total_len += len(chunk)
            if total_len > max_bytes:
                raise OverflowError(f"File is larger than {max_bytes // (1024 * 1024)} MB.")
        mime = (r.headers.get("Content-Type") or "").split(";")[0].strip()
        return b"".join(chunks), mime, cur_url
    finally:
        r.close()


@app.route("/api/media/save", methods=["POST"])
def api_media_save():
    """Download a generated image, video or audio file into the projects folder."""
    url = str((request.get_json(silent=True) or {}).get("url") or "")
    folder = workspace.PROJECTS_DIR / "media"
    max_media_bytes = 300 * 1024 * 1024
    try:
        if url.startswith("data:"):
            head, sep, payload = url.partition(",")
            if not sep:
                return jsonify({"ok": False, "error": "Invalid data URL."}), 400
            if len(payload) > (max_media_bytes * 4) // 3 + 16:
                return jsonify({"ok": False, "error": "File is larger than 300 MB."}), 413
            mime = head[5:].split(";")[0]
            blob, stem = base64.b64decode(payload), "media"
            if len(blob) > max_media_bytes:
                return jsonify({"ok": False, "error": "File is larger than 300 MB."}), 413
        else:
            blob, mime, final_url = _download_public_https(url, max_bytes=max_media_bytes, timeout=60)
            stem = Path(urllib.parse.urlparse(final_url).path).stem or "media"
    except OverflowError as e:
        return jsonify({"ok": False, "error": str(e)}), 413
    except ValueError as e:
        return jsonify({"ok": False, "error": str(e)}), 400
    except requests.RequestException as e:
        return jsonify({"ok": False, "error": f"Download failed: {e}"}), 502
    ext = mimetypes.guess_extension(mime) or Path(urllib.parse.urlparse(url).path).suffix or ".bin"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"{workspace.slug(stem)}-{uuid.uuid4().hex[:6]}{ext}"
    target.write_bytes(blob)
    return jsonify({"ok": True, "path": str(target), "folder": str(folder)})


_shutdown_lock = threading.Lock()
_shutdown_done = False


def shutdown_runtime() -> dict:
    """Cleanly stop background runtime resources (Gateway, MCP, sub-agents, preview server, instance file)."""
    global _shutdown_done
    with _shutdown_lock:
        if _shutdown_done:
            return {"already": True}
        _shutdown_done = True
    report = {}
    try:
        report["permissions_cancelled"] = BROKER.cancel_all()
    except Exception:
        LOG.exception("shutdown: broker cancel failed")
    try:
        report["subagents_cancelled"] = _NATIVE_SUBAGENTS.cancel_all()
    except Exception:
        LOG.exception("shutdown: subagent cancel failed")
    try:
        if _GATEWAY is not None:
            _GATEWAY.stop()
            report["gateway_stopped"] = True
    except Exception:
        LOG.exception("shutdown: gateway stop failed")
    try:
        CONNECTORS.shutdown()
        report["connectors_shutdown"] = True
    except Exception:
        LOG.exception("shutdown: connectors shutdown failed")
    try:
        providers.shutdown_all()
        browser_agent.shutdown()
        report["providers_shutdown"] = True
    except Exception:
        LOG.exception("shutdown: providers shutdown failed")
    try:
        report["terminals_closed"] = TERMINAL_MANAGER.shutdown_all()
    except Exception:
        LOG.exception("shutdown: terminal shutdown failed")
    try:
        report["shell_procs_killed"] = agent.shutdown_shell_procs()
    except Exception:
        LOG.exception("shutdown: shell procs shutdown failed")
    try:
        with _preview_lock:
            srv = _preview.get("server")
            _preview["server"] = None
            _preview["port"] = None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
            report["preview_stopped"] = True
    except Exception:
        LOG.exception("shutdown: preview server stop failed")
    try:
        from arena import deep_links
        inst = deep_links.read_instance()
        if inst and int(inst.get("pid") or 0) == os.getpid():
            deep_links.instance_path().unlink(missing_ok=True)
            report["instance_removed"] = True
    except Exception:
        LOG.exception("shutdown: instance file cleanup failed")
    try:
        from arena.config import cleanup_pid
        cleanup_pid()
    except Exception:
        pass
    return report


def run_server(port: int = 5000, open_browser: bool = True):
    """Start the Flask server and optionally open browser."""
    global _BOOT_NONCE
    if not _BOOT_NONCE:
        _BOOT_NONCE = secrets.token_urlsafe(24)
    _start_automation_scheduler()
    if open_browser:
        threading.Timer(1.0, lambda: webbrowser.open(f"http://127.0.0.1:{port}/?boot={_BOOT_NONCE}")).start()
    try:
        app.run(host="127.0.0.1", port=port, debug=False, threaded=True)
    finally:
        shutdown_runtime()
