"""Tencent AI Studio (Hy AI Studio) web provider — aistudio.tencent.ai (pure WebKitGTK, no CLI / no API key)."""
from __future__ import annotations

import json
import re
import time
from typing import Optional

from arena.providers.web_engine import WebChatEngine, _looks_like_human_check

_USERINFO_URL = "https://api.hy.tencent.ai/api/new-portal/getuserinfo"
_MODEL_TAB_INFO_URL = "https://api.hy.tencent.ai/api/vision_platform/public/auditOpenAPI/model/modelTabInfo"
_MODEL_LIST_URL = "https://api.hy.tencent.ai/api/vision_platform/public/auditOpenAPI/model/list"


class TencentProvider(WebChatEngine):
    id = "tencent"
    name = "Tencent AI Studio"
    short_name = "Tencent"
    badge = "T"
    badge_class = "is-tencent"
    description = "aistudio.tencent.ai in a signed-in WebKitGTK window (Tencent Hy4 / Hunyuan)"
    origin = "https://aistudio.tencent.ai/"
    window_title = "Tencent AI Studio - Arena Desktop"
    cookie_urls = (
        "https://aistudio.tencent.ai/",
        "https://api.hy.tencent.ai/",
        "https://tencent.ai/",
    )
    # Auth is verified directly against api.hy.tencent.ai/api/new-portal/getuserinfo;
    # keep common session cookie names only as a secondary fallback.
    auth_cookie_names = ("hy_token", "hy_session", "token", "session", "sessionid")
    login_url_hints = ("/login", "/signin", "/auth")
    conversation_url_hint = ("/chat/", "/session/", "/c/")
    observed_fetch_patterns = (
        "*stream*",
        "/api/chat",
        "/chat/completions",
        "/chat/send",
        "/chat/stream",
        "/chat/message",
        "/hy/chat",
        "/api/hy",
        "/api/sse",
        "/completions",
        "/conversations",
        "/conversation",
        "/auditOpenAPI/chat",
        "/new-portal/chat",
    )
    # Send is a TDesign <div> (.hy-chat-input-send-btn); clicking it submits cleanly.
    prefer_enter_submit = False

    composer_selectors = (
        "div.hy-chat-input-wrapper textarea.t-textarea__inner",
        'textarea[placeholder*="Ask me anything" i]',
        "textarea.t-textarea__inner",
        '[contenteditable="true"][role="textbox"]',
        "textarea",
    )
    send_selectors = (
        "div.hy-chat-input-send-btn:not(.hy-chat-input-send-btn--disabled)",
        ".hy-chat-input-send-btn:not(.hy-chat-input-send-btn--disabled)",
        '.hy-chat-input__content-bottom--right [class*="send-btn"]:not([class*="disabled"])',
        'button[aria-label*="Send" i]',
        'button[type="submit"]',
    )
    stop_selectors = (
        ".hy-chat-input-stop-btn",
        '[class*="stop-btn"]',
        '[class*="stop-icon"]',
        '[class*="abort"]',
        'button[aria-label*="Stop" i]',
    )
    assistant_selectors = (
        ".hyc-content-md",
        ".hyc-component-text",
        '[class*="hyc-content"]',
        '[class*="hy-markdown"]',
        '[class*="speech-markdown"]',
        ".t-chat__text--assistant",
        '[class*="t-chat-item"][class*="assistant"]',
        '[class*="agent-chat__bubble--ai"]',
        '[class*="hy-chat"] [class*="assistant"] [class*="markdown"]',
        '[class*="chat-message"][class*="assistant"] [class*="markdown"]',
        '[class*="assistant"] .markdown-body',
        '[class*="answer"] [class*="markdown"]',
        '[class*="reply"] [class*="markdown"]',
        ".markdown-body",
        ".prose",
        '[data-role="assistant"]',
    )
    reasoning_selectors = (
        '[class*="hyc-content-reason"]',
        '[class*="think-content"]',
        '[class*="thinking"]',
        '[class*="reasoning"]',
        '[class*="thought"]',
        ".t-chat__detail-reasoning",
    )
    default_models = (
        {
            "id": "default",
            "name": "Hy4 flash (Account default)",
            "org": "Tencent",
            "description": "Open Tencent AI Studio window & refresh to retrieve live Hy models from aistudio.tencent.ai",
            "capabilities": ["Text", "Code", "Reasoning", "Fast"],
        },
    )

    def __init__(self) -> None:
        super().__init__()
        self._model_id_to_label: dict[str, str] = {}

    def _is_non_chat_url(self, href: str) -> bool:
        low = (href or "").lower()
        return any(seg in low for seg in ("/modelsquare", "/gallery", "/login", "/signin"))

    def _has_login_button(self) -> bool:
        res = self.eval_js(
            r"""(() => {
              const btn = document.querySelector('button.side-menu-layout__r__btn');
              if (btn && btn.offsetParent !== null) {
                const txt = (btn.innerText || btn.textContent || '').trim().toLowerCase();
                if (/^(log\s*in|sign\s*in)$/.test(txt)) return true;
              }
              return false;
            })()""",
            timeout=2.0,
        )
        return bool(res is True)

    def _probe_userinfo_signed_in(self) -> Optional[bool]:
        """Query api.hy.tencent.ai/api/new-portal/getuserinfo with credentials included."""
        res = self.fetch_json(_USERINFO_URL, timeout=4.0)
        status = int(res.get("status") or 0)
        if status == 401 or status == 403:
            return False
        if res.get("ok") and status == 200:
            data = res.get("data")
            if isinstance(data, dict):
                if data.get("error"):
                    return False
                code = data.get("code")
                if code is not None and code not in (0, "0", 200, "200"):
                    return False
                ret = data.get("ret")
                if ret is not None and ret not in (0, "0"):
                    return False
                inner = data.get("data")
                if "data" in data and (inner is None or (isinstance(inner, dict) and not inner)):
                    return False
                user_obj = inner if isinstance(inner, dict) else data
                if any(user_obj.get(k) for k in ("uid", "userId", "user_id", "email", "name", "nick", "nickname", "openid")):
                    return True
                return False
            return None
        return None

    def _shows_signed_out_page(self) -> bool:
        href = self.page_url()
        if self._is_login_url(href):
            return True
        api_signed = self._probe_userinfo_signed_in()
        if api_signed is not None:
            return not api_signed
        return self._has_login_button()

    def verify(self) -> dict:
        if self.window is None:
            return self.status()
        probe = self.probe_page()
        href = str(probe.get("href") or "")
        title = str(probe.get("title") or "")
        body = str(probe.get("body_sample") or "")
        if _looks_like_human_check(title, body):
            self._signed_in_cache = False
            self._signed_in_at = time.time()
            return {
                "available": self.has_desktop_runtime(),
                "signed_in": False,
                "open": self.visible,
                "window": True,
                "human_check": True,
                "detail": f"{self.name} wants a manual human check in its window.",
            }

        if self._is_login_url(href):
            signed = False
        else:
            api_signed = self._probe_userinfo_signed_in()
            if api_signed is not None:
                signed = api_signed
            else:
                signed = bool(probe.get("has_composer")) and not self._has_login_button()

        self._signed_in_cache = signed
        self._signed_in_at = time.time()
        return {
            "available": self.has_desktop_runtime(),
            "signed_in": signed,
            "open": self.visible,
            "window": True,
            "detail": (
                "Signed in (aistudio.tencent.ai)"
                if signed
                else f"Open the {self.name} window to sign in."
            ),
        }

    def _read_active_model_label(self) -> str:
        dom = self.eval_js(
            r"""(() => {
              const disp = document.querySelector('.home4-model-ctrl-value-display');
              if (disp) {
                const attrVal = (disp.getAttribute('value') || '').trim();
                if (attrVal) return JSON.stringify({ label: attrVal });
                const clone = disp.cloneNode(true);
                clone.querySelectorAll('.new-badge, [class*="badge"]').forEach((n) => n.remove());
                const txt = (clone.innerText || clone.textContent || '').replace(/\s+/g, ' ').trim();
                if (txt) return JSON.stringify({ label: txt });
              }
              const inp = document.querySelector('.home4-model-ctrl input.t-input__inner');
              const val = inp ? String(inp.value || '').trim() : '';
              return JSON.stringify({ label: val });
            })()""",
            timeout=2.5,
        )
        return str(dom.get("label") or "").strip() if isinstance(dom, dict) else ""

    @staticmethod
    def _clean_model_label(label: str) -> str:
        cleaned = " ".join(str(label or "").split()).strip()
        cleaned = re.sub(r"\s+New$", "", cleaned, flags=re.IGNORECASE).strip()
        return cleaned

    def _probe_live_models(self) -> Optional[dict]:
        """Retrieve live Hy chat models from aistudio.tencent.ai's DOM selector & modelTabInfo API."""
        active_lbl = self._clean_model_label(self._read_active_model_label())
        active_low = active_lbl.lower()
        models: list[dict] = []
        seen: set[str] = set()

        def _add(mid: str, name: str, desc: str, *, think: bool = False, vision: bool = False) -> None:
            clean_name = self._clean_model_label(name or mid)
            clean_id = " ".join(str(mid or clean_name).split()).strip()
            if not clean_name or len(clean_name) > 64:
                return
            k = clean_id.lower()
            if k in seen or clean_name.lower() in seen:
                return
            seen.add(k)
            seen.add(clean_name.lower())
            low = f"{clean_id} {clean_name} {desc}".lower()
            caps = ["Text", "Code"]
            if think or any(w in low for w in ("hy4", "think", "reason", "flagship", "agentic")):
                caps.append("Reasoning")
            if vision or "multimodal" in low or "vision" in low:
                caps.append("Vision")
            if "flash" in low or "lite" in low or "turbo" in low:
                caps.append("Fast")
            self._model_id_to_label[k] = clean_name
            is_active = bool(active_low and active_low in (clean_name.lower(), k))
            models.append({
                "id": clean_id,
                "name": clean_name,
                "org": "Tencent",
                "description": (desc or "Available on aistudio.tencent.ai")[:120],
                "capabilities": caps,
                "active": is_active,
            })

        # 1. Scrape the live chat model dropdown (.home4-model-ctrl -> li.home4-model-ctrl__item)
        opened = self.eval_js(
            r"""(() => {
              const trigger = document.querySelector('.home4-model-ctrl .t-input, .home4-model-ctrl, .home4-model-ctrl-value-display');
              if (!trigger) return JSON.stringify({ ok: false });
              trigger.click();
              return JSON.stringify({ ok: true });
            })()""",
            timeout=2.5,
        )
        if isinstance(opened, dict) and opened.get("ok"):
            time.sleep(0.35)
            scraped = self.eval_js(
                r"""(() => {
                  const out = [];
                  const isVis = (n) => {{
                    if (!n) return false;
                    const r = n.getBoundingClientRect();
                    if (r.width <= 0 || r.height <= 0) return false;
                    const cs = getComputedStyle(n);
                    return cs.display !== 'none' && cs.visibility !== 'hidden' && cs.opacity !== '0';
                  }};
                  let items = Array.from(document.querySelectorAll('li.home4-model-ctrl__item')).filter(isVis);
                  if (!items.length) {{
                    items = Array.from(document.querySelectorAll('.t-popup__content ul.t-select__list li.t-select-option')).filter(isVis);
                  }}
                  for (const el of items) {
                    const clone = el.cloneNode(true);
                    clone.querySelectorAll('.new-badge, [class*="badge"]').forEach((n) => n.remove());
                    const lines = (clone.innerText || clone.textContent || '')
                      .split('\n').map((s) => s.trim()).filter(Boolean);
                    if (!lines.length) continue;
                    out.push({ name: lines[0], desc: lines.slice(1).join(' - ').slice(0, 120) });
                  }
                  document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true }));
                  return JSON.stringify({ items: out });
                })()""",
                timeout=3.0,
            )
            if isinstance(scraped, dict):
                for item in scraped.get("items") or []:
                    lbl = str(item.get("name") or "").strip()
                    if lbl:
                        _add(lbl, lbl, str(item.get("desc") or ""))

        # 2. Enrich / fallback via modelTabInfo API (returns live chat tab models even if dropdown didn't open)
        if not models:
            tab_res = self.fetch_json(_MODEL_TAB_INFO_URL, timeout=4.5)
            tab_data = tab_res.get("data")
            items_raw = []
            if isinstance(tab_data, dict):
                inner = tab_data.get("data") if "data" in tab_data else tab_data
                if isinstance(inner, list):
                    items_raw = inner
                elif isinstance(inner, dict):
                    for key in ("models", "list", "modelList", "tabs", "items"):
                        if isinstance(inner.get(key), list):
                            items_raw = inner[key]
                            break
                    if not items_raw and inner.get("modelName"):
                        items_raw = [inner]
            for item in items_raw:
                if not isinstance(item, dict):
                    continue
                mid = str(item.get("modelName") or item.get("modelID") or item.get("id") or "").strip()
                name = str(item.get("displayName") or item.get("title") or item.get("name") or mid).strip()
                desc = str(item.get("description") or item.get("desc") or "").strip()
                if mid or name:
                    _add(mid or name, name or mid, desc, think=bool(item.get("thinkMode")))

        if not models and active_lbl:
            _add(active_lbl, active_lbl, "Currently active on aistudio.tencent.ai")

        if not models:
            return None
        if not any(m.get("active") for m in models):
            models[0]["active"] = True
        active_id = next((m["id"] for m in models if m.get("active")), models[0]["id"])
        return {
            "live": True,
            "active_model": active_id,
            "models": models,
        }

    def _apply_model_selection(self, model_id: str) -> bool:
        want = self._clean_model_label(model_id)
        if not want or want.lower() == "default":
            return True
        want_label = self._model_id_to_label.get(want.lower(), want)
        cur = self._clean_model_label(self._read_active_model_label()).lower()
        if cur and cur in (want.lower(), want_label.lower()):
            return True

        opened = self.eval_js(
            r"""(() => {
              const trigger = document.querySelector('.home4-model-ctrl .t-input, .home4-model-ctrl, .home4-model-ctrl-value-display');
              if (!trigger) return JSON.stringify({ ok: false });
              trigger.click();
              return JSON.stringify({ ok: true });
            })()""",
            timeout=2.5,
        )
        if not (isinstance(opened, dict) and opened.get("ok")):
            return False
        time.sleep(0.35)
        res = self.eval_js(
            f"""(() => {{
              const wantA = {json.dumps(want_label.lower())};
              const wantB = {json.dumps(want.lower())};
              const norm = (s) => String(s || '').replace(/\\s+/g, ' ').replace(/\\s+new$/i, '').trim().toLowerCase();
              const items = Array.from(document.querySelectorAll(
                'li.home4-model-ctrl__item, .t-popup__content ul.t-select__list li.t-select-option'
              ));
              for (const el of items) {{
                const clone = el.cloneNode(true);
                clone.querySelectorAll('.new-badge, [class*="badge"]').forEach((n) => n.remove());
                const lines = (clone.innerText || clone.textContent || '')
                  .split('\\n').map((s) => s.trim()).filter(Boolean);
                const first = norm(lines[0] || '');
                if (first && (first === wantA || first === wantB)) {{
                  el.click();
                  return JSON.stringify({{ ok: true, clicked: lines[0] }});
                }}
              }}
              document.dispatchEvent(new KeyboardEvent('keydown', {{ key: 'Escape', code: 'Escape', bubbles: true }}));
              return JSON.stringify({{ ok: false }});
            }})()""",
            timeout=3.0,
        )
        if isinstance(res, dict) and res.get("ok"):
            time.sleep(0.2)
            return True
        return False

    def _install_fetch_observer(self, patterns: tuple[str, ...]) -> bool:
        """Install observation-only hooks for BOTH window.fetch and XMLHttpRequest (Tencent/TDesign uses XHR/SSE)."""
        ok = super()._install_fetch_observer(patterns)
        xhr_hook = f"""(() => {{
          if (window.__apXhrHooked) return 'reset';
          window.__apXhrHooked = true;
          const origOpen = XMLHttpRequest.prototype.open;
          const origSend = XMLHttpRequest.prototype.send;
          XMLHttpRequest.prototype.open = function(method, url) {{
            this.__apMethod = String(method || 'GET').toUpperCase();
            this.__apUrl = String(url || '');
            return origOpen.apply(this, arguments);
          }};
          XMLHttpRequest.prototype.send = function() {{
            const xhr = this;
            const method = xhr.__apMethod || 'GET';
            const url = xhr.__apUrl || '';
            const pats = window.__apObsPatterns || {json.dumps(list(patterns))};
            const wantAnyStream = pats.includes('*stream*');
            const urlMatched = method === 'POST' && pats.some((p) => p !== '*stream*' && url.indexOf(p) !== -1);
            let lastLen = 0;
            let attachedObs = null;
            const recordUrl = (ct) => {{
              try {{
                if (Array.isArray(window.__apObsUrls) && window.__apObsUrls.length < 20 && (method === 'POST' || ct.includes('event-stream'))) {{
                  const entry = 'XHR ' + method + ' ' + url.split('?')[0].slice(0, 120) + ' [' + ct.split(';')[0] + ']';
                  if (!window.__apObsUrls.includes(entry)) window.__apObsUrls.push(entry);
                }}
              }} catch (e) {{}}
            }};
            const onUpdate = () => {{
              try {{
                const ct = String(xhr.getResponseHeader && xhr.getResponseHeader('content-type') || '').toLowerCase();
                if (xhr.readyState >= 2) recordUrl(ct);
                const isStream = ct.includes('event-stream') || ct.includes('ndjson') || ct.includes('octet-stream');
                const isTextType = !xhr.responseType || xhr.responseType === 'text';
                if (!attachedObs && isTextType && xhr.readyState >= 3 && (urlMatched || (wantAnyStream && method === 'POST' && isStream))) {{
                  const cur = window.__apObs;
                  if (!(cur && cur.active && !cur.done && cur.isStream && (!isStream || (Array.isArray(cur.chunks) && cur.chunks.length > 0)))) {{
                    attachedObs = {{
                      active: true,
                      isStream,
                      status: Number(xhr.status || 0),
                      url: url.slice(0, 200),
                      chunks: [],
                      done: false,
                      error: '',
                      seq: (cur && cur.seq ? cur.seq + 1 : 1)
                    }};
                    window.__apObs = attachedObs;
                  }}
                }}
                if (attachedObs && isTextType && typeof xhr.responseText === 'string' && xhr.responseText.length > lastLen) {{
                  const delta = xhr.responseText.slice(lastLen);
                  lastLen = xhr.responseText.length;
                  if (delta) attachedObs.chunks.push(delta);
                }}
              }} catch (e) {{}}
              finally {{
                if (attachedObs && xhr.readyState === 4) {{
                  try {{ attachedObs.status = Number(xhr.status || attachedObs.status || 0); }} catch (e) {{}}
                  attachedObs.done = true;
                }}
              }}
            }};
            xhr.addEventListener('progress', onUpdate);
            xhr.addEventListener('readystatechange', onUpdate);
            xhr.addEventListener('error', () => {{ if (attachedObs) {{ attachedObs.error = 'xhr_error'; attachedObs.done = true; }} }});
            return origSend.apply(this, arguments);
          }};
          return 'installed';
        }})()"""
        self.eval_js(xhr_hook, timeout=3.0)
        return ok

    def _read_messages_snapshot(self) -> dict:
        """Read Tencent AI Studio assistant replies while excluding user prompt bubbles and chrome."""
        script = f"""(() => {{
          const msgSels = {json.dumps(list(self.assistant_selectors))};
          const thinkSels = {json.dumps(list(self.reasoning_selectors))};
          const stopSels = {json.dumps(list(self.stop_selectors))};
          const isExcluded = (n) => Boolean(
            n.closest(
              'form, fieldset, nav, aside, header, footer, textarea, input, ' +
              '[contenteditable="true"], .ProseMirror, .hy-chat-input-wrapper, ' +
              '.side-menu-layout__l, [class*="side-menu"], [class*="sidebar"], [class*="history-list"], ' +
              '[class*="user-msg"], [class*="user-message"], [class*="msg-user"], [class*="bubble--user"], ' +
              '.t-chat__item--user, .t-chat__text--user, ' +
              '[class*="is-user"], [class*="question"], [data-role="user"], [data-testid="user-message"], ' +
              '[data-message-author-role="user"]'
            )
          );
          const isOwnPrompt = (txt) => {{
            const t = String(txt || '').trim();
            return t.startsWith('[Arena Desktop]') || t.startsWith('Tool results:') || t.startsWith('User message:');
          }};
          const blockTags = new Set(['P', 'DIV', 'LI', 'PRE', 'BLOCKQUOTE', 'H1', 'H2', 'H3', 'H4', 'H5', 'H6', 'TR']);
          const extractText = (root) => {{
            if (!root) return '';
            const parts = [];
            const walk = (node) => {{
              if (!node) return;
              if (node.nodeType === 3) {{ parts.push(node.nodeValue || ''); return; }}
              if (node.nodeType !== 1) return;
              const tag = node.tagName;
              if (tag === 'BR') {{ parts.push('\\n'); return; }}
              if (tag === 'STYLE' || tag === 'SCRIPT' || tag === 'NOSCRIPT') return;
              const isBlock = blockTags.has(tag);
              if (isBlock && parts.length && !parts[parts.length - 1].endsWith('\\n')) parts.push('\\n');
              for (const child of node.childNodes) walk(child);
              if (isBlock && parts.length && !parts[parts.length - 1].endsWith('\\n')) parts.push('\\n');
            }};
            walk(root);
            return parts.join('').replace(/\\n{{3,}}/g, '\\n\\n').trim();
          }};
          let nodes = [];
          let matchedSel = '';
          for (const s of msgSels) {{
            try {{
              const found = Array.from(document.querySelectorAll(s)).filter((n) => {{
                if (isExcluded(n)) return false;
                const t = (n.innerText || n.textContent || '').trim();
                return t.length > 0 && !isOwnPrompt(t);
              }});
              if (found.length) {{ nodes = found; matchedSel = s; break; }}
            }} catch (e) {{}}
          }}
          if (!nodes.length && String(location.pathname || '').includes('/chat/')) {{
            const broad = Array.from(document.querySelectorAll(
              '[class*="markdown"], [class*="md-body"], [class*="chat-content"], [class*="chat-item"], [class*="message-content"], [class*="answer"], [class*="bot"], [class*="hy-"] p, [class*="hyc-"]'
            )).filter((n) => {{
              if (isExcluded(n)) return false;
              const t = (n.innerText || n.textContent || '').trim();
              return t.length > 0 && !isOwnPrompt(t) && t.length < 100000;
            }});
            if (broad.length) {{ nodes = broad; matchedSel = 'tencent-broad-chat'; }}
          }}
          let text = '';
          let reasoning = '';
          if (nodes.length) {{
            const last = nodes[nodes.length - 1];
            const clone = last.cloneNode(true);
            clone.querySelectorAll('button, svg, [contenteditable="true"], .ProseMirror').forEach((n) => n.remove());
            for (const ts of thinkSels) {{
              try {{
                clone.querySelectorAll(ts).forEach((n) => {{
                  const t = extractText(n);
                  if (t) reasoning += (reasoning ? '\\n' : '') + t;
                  n.remove();
                }});
              }} catch (e) {{}}
            }}
            text = extractText(clone);
          }}
          let streaming = false;
          for (const s of stopSels) {{
            try {{
              const btn = document.querySelector(s);
              if (btn && !btn.disabled && btn.getAttribute('aria-hidden') !== 'true' && btn.offsetParent !== null) {{
                streaming = true;
                break;
              }}
            }} catch (e) {{}}
          }}
          // Collect non-sensitive perf resource endpoints + DOM class hints if nothing matched yet
          let debugInfo = '';
          if (!nodes.length && String(location.pathname || '').includes('/chat/')) {{
            try {{
              const perf = (performance.getEntriesByType('resource') || [])
                .filter((e) => e && e.name && e.name.includes('api.hy.tencent.ai'))
                .slice(-8)
                .map((e) => e.name.split('?')[0].replace('https://api.hy.tencent.ai', ''));
              const clsCounts = [];
              const seenCls = new Set();
              for (const el of document.querySelectorAll('div[class], section[class], article[class], p')) {{
                if (isExcluded(el)) continue;
                const t = (el.innerText || '').trim();
                if (!t || isOwnPrompt(t) || t.length < 2 || t.length > 20000) continue;
                const c = String(el.className || '').trim().slice(0, 60);
                if (c && !seenCls.has(c) && clsCounts.length < 12) {{
                  seenCls.add(c);
                  clsCounts.push(el.tagName.toLowerCase() + '.' + c.replace(/\\s+/g, '.') + '(' + t.length + ')');
                }}
              }}
              debugInfo = 'api=' + JSON.stringify(perf) + ' dom=' + JSON.stringify(clsCounts);
            }} catch (e) {{}}
          }}
          return JSON.stringify({{
            count: nodes.length,
            sel: matchedSel || debugInfo.slice(0, 320),
            text,
            reasoning,
            streaming,
            href: String(location.href || '')
          }});
        }})()"""
        res = self.eval_js(script, timeout=4.0)
        if isinstance(res, dict):
            return res
        return {"count": 0, "text": "", "reasoning": "", "streaming": False, "href": ""}

    def _parse_observed_sse_chunk(self, raw_chunk: str, state: dict, *, flush: bool = False) -> list[dict]:
        """Parse OpenAI-compatible, Hunyuan PascalCase, Yuanbao/Hy SSE, and NDJSON chat payloads."""
        events: list[dict] = []
        buf = str(state.get("buf") or "") + (raw_chunk or "")
        if flush and buf.strip():
            buf += "\n"
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            line = line.strip()
            if not line:
                continue
            if line.startswith("data:"):
                payload = line[5:].strip()
            elif line.startswith("{") and line.endswith("}"):
                payload = line
            else:
                continue
            if not payload:
                continue
            if payload == "[DONE]":
                events.append({"type": "done"})
                continue
            try:
                pkt = json.loads(payload)
            except ValueError:
                continue
            if not isinstance(pkt, dict):
                continue
            # Ignore standard JSON API status envelopes (e.g. {"code": 0, "msg": "success", "data": null})
            if ("code" in pkt or "ret" in pkt) and not isinstance(pkt.get("data"), dict) and not pkt.get("choices") and not pkt.get("Choices") and not pkt.get("type"):
                continue

            # Format A: OpenAI-style lowercase or Hunyuan PascalCase choices/Choices
            choices = pkt.get("choices") or pkt.get("Choices")
            if isinstance(choices, list) and choices:
                first = choices[0] if isinstance(choices[0], dict) else {}
                delta = first.get("delta") or first.get("Delta") or {}
                if isinstance(delta, dict):
                    rc = delta.get("reasoning_content") or delta.get("ReasoningContent")
                    if isinstance(rc, str) and rc:
                        events.append({"type": "reasoning", "text": rc})
                    txt = delta.get("content") or delta.get("Content")
                    if isinstance(txt, str) and txt:
                        events.append({"type": "text", "text": txt})
                    if rc or txt:
                        continue

            # Format B: Yuanbao / Hy typed SSE chunks (`{"type": "think", "content": "..."}` / `{"type": "text", "msg": "..."}`)
            pkt_type = str(pkt.get("type") or "").lower()
            if pkt_type in ("think", "thought", "reasoning"):
                rtxt = pkt.get("content") or pkt.get("msg") or pkt.get("text") or ""
                if isinstance(rtxt, str) and rtxt:
                    events.append({"type": "reasoning", "text": rtxt})
                    continue
            if pkt_type in ("text", "answer", "markdown", "msg"):
                ttxt = pkt.get("msg") or pkt.get("content") or pkt.get("text") or ""
                if isinstance(ttxt, str) and ttxt:
                    events.append({"type": "text", "text": ttxt})
                    continue

            # Format C: Nested data object (Hunyuan / Tencent portal custom SSE envelope)
            has_envelope = "code" in pkt or "ret" in pkt
            data = pkt.get("data") if isinstance(pkt.get("data"), dict) else pkt
            if has_envelope and data is pkt:
                continue
            text_keys = ("delta", "text", "content", "answer", "output", "reply") if has_envelope else ("delta", "msg", "text", "content", "answer", "output", "reply")
            for rkey in ("reasoning_content", "reasoningContent", "thought", "think"):
                rv = data.get(rkey)
                if isinstance(rv, str) and rv:
                    events.append({"type": "reasoning", "text": rv})
                    break
            for tkey in text_keys:
                tv = data.get(tkey)
                if isinstance(tv, str) and tv:
                    if tkey == "reply":
                        prev = str(state.get("last_full") or "")
                        if tv.startswith(prev):
                            diff = tv[len(prev):]
                            state["last_full"] = tv
                            if diff:
                                events.append({"type": "text", "text": diff})
                        elif tv != prev:
                            state["last_full"] = tv
                            events.append({"type": "text_replace", "text": tv})
                    else:
                        events.append({"type": "text", "text": tv})
                    break
        state["buf"] = buf
        return events
