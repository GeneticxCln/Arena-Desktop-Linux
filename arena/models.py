"""
Dynamic model catalog management, caching, multi-color rendering, and modality routing.
Supports 400+ dynamic models from arena.ai with no static hardcoding.
"""

import hashlib
import json
import time
from typing import Any

import requests
from rich.panel import Panel
from rich.table import Table

from arena.config import API_PREFIX, BASE_URL, CONFIG_DIR
from arena.console import con

CACHE_FILE = CONFIG_DIR / "models_cache.json"
CACHE_TTL_SECONDS = 3600  # 1 hour cache TTL

# Special Router Model ID
MAX_ROUTER_ID = "019b24bb-5caf-71c3-b854-37d0c7086f21"

# Distinct primary brand colors
ORG_COLOR_MAP = {
    "openai": "#10B981",       # Emerald Green
    "anthropic": "#F97316",    # Claude Coral / Orange
    "google": "#38BDF8",       # Sky Blue
    "xai": "#D946EF",          # Grok Magenta / Purple
    "alibaba": "#F59E0B",      # Qwen Amber / Gold
    "meta": "#06B6D4",         # Cyan
    "deepseek": "#3B82F6",     # Electric Blue
    "mistral": "#EF4444",      # Crimson Red
    "zai": "#8B5CF6",          # Violet
    "stepfun": "#EC4899",      # Pink
    "minimax": "#14B8A6",      # Teal
    "freebuff": "#22C55E",     # Freebuff Emerald
    "tencent": "#2B82EE",      # Tencent Blue
    "opencode": "#F97316",     # OpenCode Orange
    "ollama": "#94A3B8",       # Ollama Slate
    "cohere": "#F43F5E",       # Rose
    "nvidia": "#76B900",       # Nvidia Green
    "boss-bandit": "#EAB308",  # Router Gold
}

# Dynamic color wheel for any newly introduced organizations
DYNAMIC_COLOR_PALETTE = [
    "#34D399", "#A78BFA", "#F472B6", "#FB923C", "#4ADE80",
    "#22D3EE", "#E879F9", "#FACC15", "#818CF8", "#F87171"
]

MODALITIES = {
    "chat": {
        "label": "Text / Chat",
        "badge": "[TEXT]",
        "arena": "text",
        "api_modality": "chat",
        "desc": "General reasoning, multi-turn coding and conversation",
    },
    "webdev": {
        "label": "Code / Webdev",
        "badge": "[CODE]",
        "arena": "code",
        "api_modality": "webdev",
        "desc": "Builds and deploys interactive web applications live on Arena",
    },
    "search": {
        "label": "Search / Grounding",
        "badge": "[SEARCH]",
        "arena": "search",
        "api_modality": "search",
        "desc": "Grounded search with live web sources and citations",
    },
    "image": {
        "label": "Image Generation",
        "badge": "[IMAGE]",
        "arena": "text-to-image",
        "api_modality": "image",
        "desc": "High quality image synthesis from text briefs",
    },
    "video": {
        "label": "Video Generation",
        "badge": "[VIDEO]",
        "arena": "text-to-video",
        "api_modality": "video",
        "desc": "Short video clips generated from a text brief",
    },
}


def _first_icon_url(*sources) -> str | None:
    """First plausible icon/logo URL in a catalog entry, if Arena sends one.

    The current public catalog schema has no per-model icon (the website
    renders organization logos from the org name), but keep any icon field
    Arena adds later instead of silently dropping it during sync.
    """
    keys = ("iconUrl", "icon_url", "logoUrl", "logo_url", "imageUrl", "image_url",
            "avatarUrl", "avatar_url", "icon", "logo")
    for src in sources:
        if not isinstance(src, dict):
            continue
        for key in keys:
            value = src.get(key)
            if isinstance(value, dict):
                value = value.get("url") or value.get("src")
            if isinstance(value, str) and value.strip():
                url = value.strip()
                if url.startswith("//"):
                    return "https:" + url
                if url.startswith("/"):
                    return BASE_URL + url
                if url.startswith(("https://", "http://", "data:image/")):
                    return url
    return None


def get_org_color(org_name: str) -> str:
    """Return distinct color for known org or dynamically generate one from palette."""
    clean = (org_name or "unknown").strip().lower()
    if clean in ORG_COLOR_MAP:
        return ORG_COLOR_MAP[clean]
    idx = int(hashlib.md5(clean.encode()).hexdigest(), 16) % len(DYNAMIC_COLOR_PALETTE)
    return DYNAMIC_COLOR_PALETTE[idx]


def sync_models(cookie: str | None = None, force: bool = False,
                fetch_json=None) -> list[dict[str, Any]]:
    """
    Dynamically fetch and update the model catalog from arena.ai.
    Uses disk caching with TTL; force=True bypasses cache.

    `fetch_json` lets the web app supply its signed-in transport (browser
    engine / session cookies): the public endpoint answers 403 to
    anonymous requests, which used to freeze the catalog on the last
    successful anonymous fetch forever (new models never appeared).
    """
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)

    if not force and CACHE_FILE.exists():
        try:
            cached_data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
            cached_time = cached_data.get("_cached_at", 0)
            if (time.time() - cached_time) < CACHE_TTL_SECONDS:
                return cached_data.get("models", [])
        except Exception:
            pass

    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Origin": BASE_URL,
        "Referer": f"{BASE_URL}/",
    }
    if cookie:
        headers["Cookie"] = cookie

    try:
        if fetch_json is not None:
            raw_catalog = fetch_json()
        else:
            r = requests.get(f"{BASE_URL}{API_PREFIX}/model-catalog", headers=headers, timeout=12)
            r.raise_for_status()
            raw_catalog = r.json()
    except Exception:
        if CACHE_FILE.exists():
            try:
                cached_data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
                return cached_data.get("models", [])
            except Exception:
                pass
        return []

    models: list[dict[str, Any]] = []
    seen = set()

    if isinstance(raw_catalog, dict):
        if isinstance(raw_catalog.get("models"), list) and not any(
            isinstance(raw_catalog.get(k), list) for k in ("arenas", "data", "catalog", "blocks")
        ):
            raw_catalog = [{"arena": "text", "models": raw_catalog["models"]}]
        else:
            for key in ("arenas", "data", "catalog", "blocks"):
                if isinstance(raw_catalog.get(key), list):
                    raw_catalog = raw_catalog[key]
                    break
            else:
                raw_catalog = []
    for arena_block in raw_catalog or []:
        if not isinstance(arena_block, dict):
            continue
        arena_name = arena_block.get("arena", "text")
        block_models = arena_block.get("models")
        if not isinstance(block_models, list):
            continue
        for m in block_models:
            m_id = m.get("id")
            if not m_id:
                continue
            key = (m_id, arena_name)
            if key not in seen:
                seen.add(key)
                display_name = m.get("displayName") or m.get("publicName") or m_id
                public_name = m.get("publicName") or display_name
                raw_org = m.get("organization")
                org = raw_org if isinstance(raw_org, str) and raw_org.strip() else "community"
                provider = m.get("provider", "")
                rank = m.get("rank")
                # Arena's catalog schema defines this as a boolean.  Do not
                # default a missing flag to selectable: model catalogs also
                # contain Battle/leaderboard entries that users may not pick.
                # Accept the truthy encodings a JSON schema drift could
                # produce (1 / "true") without weakening the missing-flag rule.
                _flag = m.get("userSelectable", m.get("user_selectable"))
                user_selectable = (_flag is True or _flag == 1
                                   or (isinstance(_flag, str) and _flag.lower() == "true"))
                capabilities = m.get("capabilities", {})
                input_support = model_input_support({"capabilities": capabilities})

                # Tag router model
                is_router = (m_id == MAX_ROUTER_ID or display_name.lower() == "max" or org == "boss-bandit")

                models.append({
                    "id": m_id,
                    "name": display_name,
                    "public_name": public_name,
                    "org": org,
                    "provider": provider,
                    "arena": arena_name,
                    "rank": rank,
                    "user_selectable": user_selectable,
                    "capabilities": capabilities,
                    "supports_image_input": input_support["image"],
                    "supports_file_input": input_support["file"],
                    "is_router": is_router,
                    "icon_url": _first_icon_url(m, raw_org if isinstance(raw_org, dict) else None,
                                                provider if isinstance(provider, dict) else None),
                })

    if not models:
        if CACHE_FILE.exists():
            try:
                cached_data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
                prev = cached_data.get("models", [])
                if prev:
                    return prev
            except Exception:
                pass
        return []

    try:
        import os as _os
        import tempfile as _tempfile
        CACHE_FILE.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({
            "_cached_at": time.time(),
            "total": len(models),
            "models": models,
        }, indent=2)
        tmp_path = None
        try:
            with _tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=CACHE_FILE.parent,
                prefix=f".{CACHE_FILE.name}.", suffix=".tmp", delete=False,
            ) as fh:
                tmp_path = fh.name
                fh.write(payload)
            _os.replace(tmp_path, CACHE_FILE)
            tmp_path = None
        finally:
            if tmp_path:
                try:
                    _os.unlink(tmp_path)
                except OSError:
                    pass
    except Exception:
        pass

    return models


def fetch_models(cookie: str | None = None) -> list[dict[str, Any]]:
    """Fetch cached or live models."""
    return sync_models(cookie=cookie, force=False)


def get_popular_models(all_models: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Sort text/code models by performance rank for quick selection."""
    selectable = [m for m in all_models if m.get("arena") in ("text", "code") and m.get("user_selectable")]
    return sorted(
        selectable,
        key=lambda x: (x.get("rank") is None, x.get("rank") if x.get("rank") is not None else 9999, x.get("name", "")),
    )


def _capability_maps(model: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    caps = model.get("capabilities") if isinstance(model.get("capabilities"), dict) else {}
    inputs = caps.get("inputCapabilities") if isinstance(caps.get("inputCapabilities"), dict) else {}
    if not inputs and isinstance(caps.get("input"), dict):
        inputs = caps["input"]
    outputs = caps.get("outputCapabilities") if isinstance(caps.get("outputCapabilities"), dict) else {}
    if not outputs and isinstance(caps.get("output"), dict):
        outputs = caps["output"]
    return inputs, outputs


def _truthy_capability(value: Any) -> bool:
    # Capability values have been booleans or small dicts so far; accept
    # list/string/number encodings too so a schema drift on a brand-new
    # model cannot silently make it unsupported everywhere.
    if value is True:
        return True
    if isinstance(value, (dict, list)):
        return bool(value)
    if isinstance(value, str):
        return value.strip().lower() in ("true", "yes", "1", "supported")
    return isinstance(value, (int, float)) and value != 0


def _video_input_required(model: dict[str, Any]) -> bool:
    inputs, _ = _capability_maps(model)
    video = inputs.get("video")
    return isinstance(video, dict) and video.get("required") is True


def _supports_modality(model: dict[str, Any], modality: str) -> bool:
    """Match Arena's own capability predicates, with an arena fallback.

    New catalog entries carry input/output capabilities.  Older cached
    entries used by this project may only know which Arena block they came
    from, so use that block only when capability data is absent.
    """
    inputs, outputs = _capability_maps(model)
    if inputs or outputs:
        if modality == "chat":
            return _truthy_capability(inputs.get("text")) and _truthy_capability(outputs.get("text"))
        if modality == "webdev":
            return _truthy_capability(outputs.get("web"))
        if modality == "search":
            return _truthy_capability(inputs.get("text")) and _truthy_capability(outputs.get("search"))
        if modality == "image":
            return _truthy_capability(inputs.get("text")) and _truthy_capability(outputs.get("image"))
        if modality == "video":
            return (_truthy_capability(inputs.get("text")) and _truthy_capability(outputs.get("video"))
                    and not _video_input_required(model))
        return False
    target_arena = MODALITIES.get(modality, MODALITIES["chat"])["arena"]
    return model.get("arena") == target_arena


def model_input_support(model: dict[str, Any]) -> dict[str, bool | None]:
    """Return image/file input support as Arena evaluates it.

    Arena's composer checks ``!!inputCapabilities.image`` and
    ``!!inputCapabilities.file``.  In JavaScript an empty object/array means
    "supported" (it can carry more specific format limits), so presence is
    the signal.  The Python-side `_truthy_capability` deliberately treats
    empty collections as a non-meaningful capability value for output
    detection; it must not be used for input support.  ``None`` means the
    catalogue row carried no input capability map at all.
    """
    if not isinstance(model, dict):
        return {"image": None, "file": None}
    caps = model.get("capabilities")
    if isinstance(caps, (list, tuple, set)):
        names = {str(item).strip().lower() for item in caps if str(item).strip()}
        if names:
            # A capability/tag list is not an exhaustive input-capability
            # map (demo and older cached rows use labels such as "Router").
            # Presence proves support; absence remains unknown rather than
            # turning into a false attachment ban.
            return {
                "image": True if names & {"image", "images", "vision", "image_input", "image-upload"} else None,
                "file": True if names & {"file", "files", "pdf", "document", "documents", "file_input", "file-upload"} else None,
            }
        return {"image": None, "file": None}

    inputs, _outputs = _capability_maps(model)
    # Normalised rows already carry these booleans.  Treat an explicit False
    # as authoritative rather than falling back to "unknown".
    known: dict[str, bool | None] = {}
    for kind, field in (("image", "supports_image_input"), ("file", "supports_file_input")):
        value = model.get(field)
        known[kind] = bool(value) if value is not None else None
    if all(value is not None for value in known.values()):
        return known
    if not inputs:
        return known

    def _presence(kind: str, keys: tuple[str, ...]) -> bool | None:
        if known[kind] is not None:
            return known[kind]
        present_keys = [key for key in keys if key in inputs]
        if not present_keys:
            return False
        for key in present_keys:
            value = inputs.get(key)
            if value is None or value is False:
                continue
            if isinstance(value, (int, float)) and value == 0:
                continue
            if isinstance(value, str) and value.strip().lower() in {"", "false", "no", "none", "unsupported"}:
                continue
            return True
        return False

    return {
        "image": _presence("image", ("image", "images", "vision", "image_input")),
        "file": _presence("file", ("file", "files", "pdf", "document", "documents", "file_input")),
    }


def model_can_receive_attachment(model: dict[str, Any], media_type: str) -> bool | None:
    """Can this model receive a message attachment of *media_type*?"""
    media = (media_type or "").split(";", 1)[0].strip().lower()
    support = model_input_support(model)
    if media.startswith("image/"):
        return support["image"]
    return support["file"]


def get_router_model(all_models: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return live Max Router only when Arena marks it user-selectable."""
    for model in all_models or []:
        if not model.get("user_selectable"):
            continue
        if not (model.get("is_router") or model.get("id") == MAX_ROUTER_ID
                or model.get("provider") == "boss-bandit" or model.get("org") == "boss-bandit"):
            continue
        # Current catalog data identifies Max with text input/output.  Very
        # old test/cache rows may have no capabilities; their arena is text.
        if _supports_modality(model, "chat"):
            return model
    return None


def get_auto_agent_model(all_models: list[dict[str, Any]], preferred_id: str | None = None,
                         required_inputs: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """Pick an internal model for Agent without exposing a model choice.

    Max/routers are deliberately excluded: Agent must keep working when the
    router is absent from an account's catalog.  A previously used non-router
    model is retained when it is still selectable, otherwise the best-ranked
    selectable text model is used.
    """
    candidates = []
    for model in get_models_for_modality(all_models, "chat", mode="direct"):
        model_id = model.get("id")
        is_router = bool(model.get("is_router") or model_id == MAX_ROUTER_ID
                         or model.get("provider") == "boss-bandit" or model.get("org") == "boss-bandit")
        if model_id and not is_router:
            candidates.append(model)
    required = tuple(dict.fromkeys(kind for kind in required_inputs if kind in ("image", "file")))
    if required:
        explicit = []
        unknown = []
        for model in candidates:
            support = model_input_support(model)
            if any(support[kind] is False for kind in required):
                continue
            if all(support[kind] is True for kind in required):
                explicit.append(model)
            else:
                unknown.append(model)
        candidates = explicit + unknown
    if preferred_id:
        for model in candidates:
            if str(model.get("id")) == str(preferred_id):
                return model
    return candidates[0] if candidates else None


def get_models_for_modality(all_models: list[dict[str, Any]], modality: str = "chat",
                            mode: str = "direct") -> list[dict[str, Any]]:
    """Return models the user may actually pick for a UI mode/modality.

    Battle and Video are server-selected.  Agent has no visible or selectable
    model at all; its internal assignment is handled by
    ``get_auto_agent_model``.  Manual model selection exists only for Direct
    and Side by Side.  Max Router is a Direct-only, text-only entry and is
    never offered for Side by Side.
    """
    if mode in ("battle", "agent") or modality == "video":
        return []
    if mode not in ("direct", "direct-battle", "side-by-side"):
        return []

    matches: list[dict[str, Any]] = []
    seen_ids = set()
    for model in all_models or []:
        model_id = model.get("id")
        if not model_id or model_id in seen_ids or not model.get("user_selectable"):
            continue
        is_router = bool(model.get("is_router") or model_id == MAX_ROUTER_ID
                         or model.get("provider") == "boss-bandit" or model.get("org") == "boss-bandit")
        if is_router and not (mode in ("direct", "direct-battle") and modality == "chat"):
            continue
        if _supports_modality(model, modality):
            seen_ids.add(model_id)
            matches.append(model)

    # Max first in its one legal picker (Direct + Text), then rank/name.
    return sorted(
        matches,
        key=lambda x: (
            not x.get("is_router"),
            x.get("rank") is None,
            x.get("rank") if x.get("rank") is not None else 9999,
            x.get("name", ""),
        ),
    )


def check_model_capability(model: dict[str, Any], modality: str, mode: str = "direct") -> bool:
    """Verify whether a model may be selected for this mode and modality."""
    if not model or not model.get("user_selectable"):
        return False
    if mode == "battle" or modality == "video":
        return False
    is_router = bool(model.get("is_router") or model.get("id") == MAX_ROUTER_ID
                     or model.get("provider") == "boss-bandit" or model.get("org") == "boss-bandit")
    if mode == "agent":
        return False
    if is_router:
        return mode in ("direct", "direct-battle") and modality == "chat" and _supports_modality(model, "chat")
    if mode not in ("direct", "direct-battle", "side-by-side"):
        return False
    return _supports_modality(model, modality)


def display_available_models(
    models: list[dict[str, Any]],
    active_id: str | None = None,
    modality: str = "chat",
    max_display: int = 40
) -> None:
    """
    Render a rich, color-coded display of available models for a specific modality.
    """
    mod_info = MODALITIES.get(modality, MODALITIES["chat"])
    filtered = get_models_for_modality(models, modality)

    con.print(Panel(
        f"[bold #299BFF]Available Models for {mod_info['label']}[/bold #299BFF] ({len(filtered)} models)\n"
        f"[dim]{mod_info['desc']} · Colored by Organization[/dim]",
        border_style="#299BFF",
        width=85,
    ))

    table = Table(show_lines=False, header_style="bold white", width=85)
    table.add_column("#", style="dim", width=4, justify="right")
    table.add_column("Rank", style="bold yellow", width=6, justify="center")
    table.add_column("Model Name", style="bold white", width=32)
    table.add_column("Organization", width=16)
    table.add_column("Capabilities", style="dim", width=16)

    for i, m in enumerate(filtered[:max_display], 1):
        org = str(m.get("org") or "community")
        org_color = get_org_color(org)
        org_styled = f"[{org_color}]{org.upper()}[/{org_color}]"

        is_active = (m["id"] == active_id)
        marker = " [bold #10B981]★ active[/bold #10B981]" if is_active else ""
        
        if m.get("is_router"):
            rank_str = "ROUTER"
            name_display = f"[bold #EAB308]⚡ {m['name']} (Auto-Router)[/bold #EAB308]{marker}"
            caps_str = "Text router"
        else:
            rank_str = f"#{m['rank']}" if m.get("rank") is not None else "-"
            name_display = f"[{org_color}]{m['name']}[/{org_color}]{marker}"
            caps_list = []
            raw_caps = m.get("capabilities")
            c = raw_caps.get("outputCapabilities") if isinstance(raw_caps, dict) else {}
            if not isinstance(c, dict):
                c = {}
            if c.get("web"): caps_list.append("web")
            if c.get("search"): caps_list.append("search")
            if c.get("text"): caps_list.append("text")
            caps_str = ", ".join(caps_list) if caps_list else m.get("arena", "text")

        table.add_row(
            str(i),
            rank_str,
            name_display,
            org_styled,
            caps_str,
        )

    con.print(table)
    if len(filtered) > max_display:
        con.print(f"  [dim]+ {len(filtered) - max_display} more models available for this modality.[/dim]\n")
def format_models_table(models: list[dict[str, Any]], active_id: str | None = None, title: str = "Models") -> Table:
    """Render models into a clean Rich table with dynamic org colors."""
    t = Table(title=title, show_lines=False, header_style="bold cyan", width=85)
    t.add_column("#", style="dim", width=4, justify="right")
    t.add_column("Rank", style="bold yellow", width=6, justify="center")
    t.add_column("Model Name", style="bold white", width=32)
    t.add_column("Organization", width=16)
    t.add_column("Arena", style="dim", width=10)

    for i, m in enumerate(models, 1):
        org = str(m.get("org") or "community")
        org_color = get_org_color(org)
        org_styled = f"[{org_color}]{org.upper()}[/{org_color}]"
        marker = " [bold #10B981]★ active[/bold #10B981]" if m["id"] == active_id else ""
        rank_str = f"#{m['rank']}" if m.get("rank") is not None else "-"
        t.add_row(str(i), rank_str, f"[{org_color}]{m['name']}[/{org_color}]{marker}", org_styled, m.get("arena", "text"))

    return t
