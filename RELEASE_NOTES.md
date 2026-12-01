## Arena Desktop v7.9.0 (Native Linux)

Introduces a unified **Appearance & Multi-Theme System** (7 curated dark & light themes + System auto, 7 independent accent presets, typography/reading-width/density controls, live `xterm.js` terminal sync, and zero-FOUC native window & server-side boot), reorganizes Settings into grouped sections, and ships a comprehensive **full-project security, stability, code-graph, and provider hardening pass**.

### Highlights in 7.9.0

- **Appearance Tab & Multi-Theme Engine (`arena/themes.py`, `arena/web/static/{style.css,app.js,index.html}`)**:
  - Unified over 1,200 hardcoded CSS color rules onto a canonical semantic token layer with full light-mode contrast parity across chat, code blocks, workspace panels, modals, toasts, provider badges, and scrollbars.
  - Added **7 built-in themes** (`Graphite` default, `Paper`, `Midnight`, `Deep Moss`, `Arctic Slate`, `Warm Dusk`, `Cool Mist`) plus **System** (`prefers-color-scheme` auto-follow) and **7 independent accent color presets** (`Default`, `Emerald`, `Blue`, `Violet`, `Amber`, `Rose`, `Teal`).
  - Added **Settings → Appearance** (with grouped Settings navigation: *Personal*, *Workspace & AI*, *System*), featuring a live miniature chat preview, 8-card theme gallery, accent swatches, segmented controls for text size (`13px–16px`), message font (*System Sans*, *Editorial Serif*, *Monospace*), reading width, and interface density, plus toggles for ambient glow, code line wrapping, reduced motion, terminal palette sync, and Google AI mode OLED black canvas.
  - Added `Ctrl+K` Command Palette quick-switch actions (`Appearance & Themes` and `Theme: ...`), zero-FOUC server-side `<html data-*>` injection in `arena/web/app.py`, native window `background_color` + Quick Ask theming in `arena/desktop.py`, and live `xterm.js` palette & PTY font-size sync.
- **Backend, Security & Code-Graph Hardening**:
  - Fixed PTY terminal `os.killpg` self-kill race on rapid close (`arena/terminal.py`) and added generation-guarded shutdown handling in `TerminalManager` & `ConnectorManager`.
  - Fixed `CodeGraph` `ON DELETE CASCADE` silently dropping incoming caller/importer edges when editing function bodies without changing symbol signatures, plus automatic recovery from corrupted `codegraph.db` files (`arena/code_graph.py`).
  - Closed dual-model symlink workspace escape in `LocalTools.resolve()`, symlink overwrite protection & `0o600` atomic backups in `api_settings_import`, JSON object enforcement (HTTP 400 vs 500) on API POST routes, FD double-close in `atomic_write_text`, non-dict `config.json` resilience, bounded `run_shell_command` output buffering, `$APPIMAGE` portable mode detection, standalone `run_server()` `_BOOT_NONCE`, GTK shutdown flush threading, Gateway tunnel fallback/deque/zombie/eviction races, and `models.py` `rank: None` sorting.
  - Registered `arena.themes` in `arena-cli.spec`.
- **Provider & Streaming Reliability**:
  - Hardened `"*stream*"` observation to `POST` requests, prevented secondary requests from overwriting active streams, guarded binary XHR `responseText` reads + `finally` completion in Tencent, filtered JSON status/user-echo envelopes in Tencent & Freebuff, handled `data: [DONE]` cleanly, and fixed Tencent `getuserinfo` auth fallthrough & unscoped `.t-chat__content` user echoes.
  - Added guest-composer auth checks (`_shows_signed_out_page`) on `stream_turn()` & `ChatGPTProvider`, fixed dead submit retry attempts 2–3 in `_submit_prompt_dom()`, re-enabled hidden-window rAF after navigation, switched `opencode.py` / `antigravity.py` from `select.select` to `selectors.DefaultSelector` (FD >= 1024 safe) with sanitized timeout errors and Antigravity SDK fallback, fixed DeepSeek fragment indexing, fixed Turbopack action-rotation `PID` reuse in `engine.py`, and fixed Google sign-in watcher leaks & blocking `_eval_on_page` calls.

### Verification

- Full test suite: **709 passed, 0 failed, 29 skipped** (including new `tests/test_appearance.py` and `tests/test_audit_v79_fixes.py`).
- Static & live verification: `node --check`, `ruff`, `py_compile`, zero Cyrillic bytes in static UI assets, live browser verification across dark and light themes (`Graphite`, `Paper`, `Arctic Slate`, `Warm Dusk`), and `qwen.py` untouched.

---

## Arena Desktop v7.8.0 (Native Linux)

Adds **Tencent AI Studio (`https://aistudio.tencent.ai/` / Hy AI Studio)** as a native WebKitGTK provider tab (`tencent`) with live Hy4 model discovery, cookie-verified sign-in detection, `XMLHttpRequest` + `fetch` SSE streaming, and full shared workspace tools/skills/memory support.

### Highlights in 7.8.0

- **Tencent AI Studio Provider (`arena/providers/tencent.py`)**:
  - Added `TencentProvider` (`WebChatEngine` subclass) targeting `https://aistudio.tencent.ai/` with live model discovery & exact model switching (`Hy4 flash`, `Hy4`) via `.home4-model-ctrl` and `modelTabInfo` API fallback.
  - Verified sign-in accurately via `GET https://api.hy.tencent.ai/api/new-portal/getuserinfo` (avoiding false positives on the guest composer), added `XMLHttpRequest` + `fetch` stream observation, OpenAI/Hunyuan PascalCase/Yuanbao typed SSE & NDJSON parsing, and user-prompt-safe TDesign/Hy DOM snapshot reading.
- **Reusable Opt-In Stream Wildcard (`arena/providers/web_engine.py`)**:
  - Added an opt-in `"*stream*"` content-type wildcard in `_install_fetch_observer` plus non-sensitive `obs_urls` timeout diagnostics without altering any existing provider.
- **UI, Registry & Packaging**:
  - Registered `tencent` across `arena/providers/__init__.py`, `arena/models.py` (`#2B82EE`), `arena/web/app.py`, `arena/web/static/{index.html,app.js,style.css}`, and `arena-cli.spec`.
- **CI Reliability (`packaging/build-packages.sh`, `tests/test_gateway_lifecycle.py`)**:
  - Added `--retry 5 --retry-all-errors` to `curl` downloads in `build-packages.sh` and eliminated a counter-file redirect race in `test_tunnel_dying_after_address_falls_back_to_http2`.

### Verification

- Live end-to-end verified in Arena Desktop against `https://aistudio.tencent.ai/` (`Hy4` / `Hy4 flash` model refresh, switch, submit, and 3.1 s streamed reply).
- Full test suite: **687 passed, 0 failed, 29 skipped** (including `tests/test_tencent_provider.py`).
- Static checks (`ruff`, `node --check`, `bash -n`, zero Cyrillic UI bytes, `qwen.py` untouched) pass cleanly.

---

## Arena Desktop v7.7.0 (Native Linux)

Adds a **Native Local Code-Graph Engine (`arena/code_graph.py`)** with **5 read-only agent graph tools**, the **`code-graph` built-in skill**, an optional **`ix-memory` (`ix mcp`) STDIO connector preset**, and a workspace graph stats endpoint — with **zero new external dependencies** (no Docker, ArangoDB, or Node.js required).

### Highlights in 7.7.0

- **Native SQLite Code-Graph Engine (`arena/code_graph.py`)**:
  - Clean-room Python + SQLite (`WAL`) implementation inspired by Ix's 5-tool architecture, token-minimal `llm` wire format, file role classification, and lexical-first BM25 + graph issue localization.
  - Exact Python `ast` extraction plus structural extractors for JS/TS/JSX/TSX, Go, Rust, Java/Kotlin/C#/Scala, C/C++, Ruby, PHP, and Bash, persisted per-workspace at `.arena-artifacts/codegraph.db` with full Battle/Side-by-Side lane isolation (`option-a` / `option-b`).
  - Automatic incremental updates and dependent re-resolution hooked directly into `LocalTools` (`write_file`, `edit_file`, `delete`), external stdlib alias filtering (zero false `subprocess.run()` bindings), zero dangling edges (`unresolved_calls` tracked on callers), and strict workspace path-traversal confinement.
- **5 Read-Only Code-Graph Tools & Built-in Skill (`arena/agent.py`, `arena/permissions.py`, `arena/builtin_skills/code-graph.md`)**:
  - Exposed `graph_context` (target, `path:line` around mode, or `issue` BM25+graph localization), `graph_search` (definitions-first, tests hidden by default), `graph_neighbors` (`callers | callees | imports | imported_by | overrides` with exact `site=` lines and snippets), `graph_impact` (multi-hop blast radius, subsystem buckets, affected tests, risk level), and `graph_read` (read by symbol name or `path:start-end`, 400-line pages with `next=` cursor).
  - Registered all 5 tools as read-only (`permissions.KIND`, `agent.READ_ONLY_TOOLS`, `skills.KNOWN_TOOLS`, `_INLINE_ALWAYS_TOOLS`) so Plan mode, research subagents, and web provider tabs can use them without interruption or premature artifact offloading.
  - Added the `code-graph` built-in skill (and updated `choose-a-skill`) and `GET /api/workspace/graph/stats`.
- **External `ix-memory` MCP Connector Preset (`arena/connectors.py`)**:
  - Added a one-click `ix-memory` (`ix mcp`) STDIO connector preset in Connectors settings (with workspace `cwd`, optional `IX_ENDPOINT`, and `--tools=all` toggle) for users who already run the external Ix CLI + Docker stack.
- **Packaging**:
  - Registered `arena.code_graph` in `arena-cli.spec`.

### Verification

- Full test suite: **682 passed, 0 failed, 29 skipped** (including 15 new unit and integration tests in `tests/test_code_graph.py`).
- Static checks (`ruff`, `node --check`, Cyrillic UI hygiene, `qwen.py` untouched) pass with 0 warnings.

---

## Arena Desktop v7.6.0 (Native Linux)

Adds **Agent Browser Tools** (private Chrome over `--remote-debugging-pipe`), **HTML-to-MP4 Video Rendering (`render_video` + `motion-video` skill)**, the **`reverse-engineer` skill**, **lazy MCP tool schemas (`mcp_describe`)**, and fixes **36 audited bugs** across security, concurrency, streaming providers, CLI, frontend UI, and Linux packaging.

### Highlights in 7.6.0

- **Agent Browser Tools & Video Rendering (`arena/browser_agent.py`, `arena/video_render.py`)**:
  - Local Agent and web provider tabs can open pages, read accessibility snapshots (`@eN` refs), click/fill/press/select, wait, screenshot, and render frame-exact HTML compositions to MP4 via local `ffmpeg`.
  - Fixed Settings → Permissions persistence for `browser_tools_enabled` and `browser_headless` (added to `_SETTINGS_ALLOWLIST`), portrait 9:16 video sizing (`720x1280` / `1080x1920`), `window.__seek(t)` error detection, `ffmpeg` stderr pipe draining, Battle-mode overlay serving & lane isolation, `close_idle()` thread-safe locking, and local-network/SSRF redirect & non-canonical IP protections.
- **Lazy MCP Schemas & Built-in Skills (`arena/connectors.py`, `arena/builtin_skills/`)**:
  - Added `reverse-engineer` and `motion-video` built-in skills and on-demand `mcp_describe` schema fetching.
  - Kept `use_skill`, `mcp_describe`, `browser_snapshot`, and `browser_read` inline instead of truncating to 600 chars in `.arena-artifacts/`, and updated anti-loop `target_key` tracking and `skills.KNOWN_TOOLS`.
- **Security, Backend & Gateway Hardening**:
  - Blocked symlink exfiltration/overwrites in `_checkpoint_capture()`, `AGENTS.md`/`MEMORY.md` helpers, `_native_file_bridge()`, and `api_skills_create()` (checked prior to `mkdir`, plus frontmatter sanitization); added `--no-textconv` to Git diff, bounded `api_uploads()` reads, IPv4-mapped IPv6 CGNAT filtering in `_is_public_https_url()`, and `"servers"`/header/CLI-flag scrubbing in `_strip_mcp_secrets()`.
  - Fixed Gateway worker DoS on non-dict `arguments` / `_approve()` exceptions and `_verify_registered()` URL race; fixed same-chat generation reservation (`already_reserved=True`), released `_chat_setup_lock` across slow auto-modality/gateway startup, added `try...finally` persistence to main `/api/chat` streaming, and synchronized `google_accounts.json` and `_PACER_LANES`.
- **Providers, Engine, CLI & Frontend UI**:
  - Fixed `FreebuffProvider` tuple `conversation_url_hint` `TypeError`, `KimiProvider` split Connect JSON frames, `ChatGPTProvider` `thoughts/*/summary` reasoning wipe, `AntigravityProvider` SDK wait loop, `EngineResponse` timeout abort & strict `_is_arena_host()`, `GoogleEngine` sign-in & follow-up polling, and `arena/cli.py` direct-mode/cookie/CDP-retry/arg-parsing bugs.
  - Fixed Workspace panel close button (`#workspacePanelClose`), `Escape` dismissal, drag/resize bounds, restored the **MCP** management tab (`#workspaceConnectorsTab` / `#connectorsPane`), fixed Settings Memory/Skills hydration invalidation, Google "Sign in with another account", Arena modality leaks on extra providers, account badge leaks, rate-limit timer DOM thrashing, Find bar placement/cleanup, Gateway poll state, and Demo Mode fixes.
- **Linux Packaging & Hygiene**:
  - Added `arena.browser_agent` and `arena.video_render` to `arena-cli.spec`, fixed CI tarball root directory layout, added `LICENSE` to `build-linux.sh`, added `arm64` detection to `install-linux.sh`, and resolved all 41 `ruff` warnings across `arena/` and `scripts/`.

### Verification

- Static checks (`ruff`, `compileall`, `node --check`, `bash -n`, Cyrillic UI hygiene, `qwen.py` untouched) pass with 0 warnings.
- Full test suite: **667 passed, 0 failed** (including 12 new regression tests in `tests/test_post_v750_audit_fixes.py`).

---

## Arena Desktop v7.5.0 (Native Linux)

Introduces **Skills** for the Local Agent and web provider tabs, upgrades **Freebuff Web (`/app`)** model discovery, and resolves **68 audited bugs** across security, backend concurrency, providers/streaming, frontend UI, and Linux packaging.

### Highlights in 7.5.0

- **Skills for Local Agent & Web Provider Tabs (`arena/skills.py`, `arena/builtin_skills`)**:
  - Added built-in and per-project skills (`.arena/skills` and `.codify/skills`), `use_skill` tool support, and the Settings → Skills management panel.
- **Freebuff Web (`/app`) & Provider Picker Reliability**:
  - Upgraded Freebuff to open `freebuff.com/app`, read its live model dialog without reloading the workspace, recognize `/app/<id>` and `/chat/<id>` thread URLs, and accurately detect signed-out guests across provider pickers.
- **Security Hardening**:
  - Added shared `_download_public_https()` SSRF validation (per-hop public-HTTPS checks, `allow_redirects=False`, capped redirects, streaming byte caps) across `_save_media`, `_sandbox_call`, `_native_file_bridge`, and `/api/media/save`.
  - Hardened `/api/settings/import` and `/api/settings` (`import_mcp` defaults `False`, validates MCP entries and forces `disabled: True`, rejects `/` and `$HOME` for `workspace_dir`).
  - Hardened `auto`-mode shell filtering against quoted paths, `./..` traversal, `/tmp`, and `git diff --no-index`; confined `LocalTools._t_delete` symlink checks; blocked symlink traversal and added a 200 MB cap in `workspace.zip_dir()`; enforced atomic `0600` creation for credential/config files; protected keyring master-key lookups with `_KEY_LOCK` and preserved unreadable Google cookies across transient keyring lockouts; fixed per-track Google `_perm_mode()` and external MCP `_gateway_approve()` `inside=False` checks.
- **Provider, Streaming & Backend Stability**:
  - Fixed malformed reCAPTCHA v3 CSS selector in `_VOTE_JS`, `GoogleEngine.ask()` 240s hang on ≤ 12-char final growth, `.NET` cookie collection conversion, `_edge_host()` transient caching, and `jar_signed_in()` order.
  - Fixed `WebChatEngine` reasoning-turn premature termination and `before_api_count` fallback; fixed ChatGPT `"replace"` patch duplication & guest detection, Kimi `0x7b` binary-frame wedge, DeepSeek `SEARCH` fragment routing, Claude dated-slug & DOM-active selection, OpenCode/Antigravity stdout drain on exit, and `ArenaClient.parse_stream()` / `send_chat_via_cdp()` streaming bugs.
  - Fixed GTK main-thread wrapping for provider windows, MCP process-group teardown/locking, gateway job/status locking, PTY `setsid -c` & `master_fd` close race, broken-symlink handling in `ls`, `pytest -c` inline-eval false positives, Stop cancellation for web-provider commands/automations/sub-agents, and atomic `config.json` updates.
- **Frontend UI & Linux Packaging**:
  - Fixed Settings → Usage panel `DOMException` crash, Escape permanently hiding History search, stuck `+` connector toggles, 3-second `/native-subagents` 404 polling spam, Google expired-session UI, SVG `data:image/svg+xml` XSS filtering, cross-tab parallel streaming corruption, empty-workspace composer lock, `.topbar` stacking-context trap over History/New Tab menus, Command Palette model popover positioning, Git commit textarea persistence, Automation edit button corruption, and absolute `BINARY` / `sed` / `arena.skills` / smoke-test pipe edge cases.

### Verification

- Static checks (`node --check`, `bash -n`, Cyrillic UI hygiene, `qwen.py` untouched) pass.
- Full test suite: **583 passed, 29 skipped** (including 24 new audit regression tests in `tests/test_full_audit_fixes.py`).

---

## Arena Desktop v7.4.2 (Native Linux)

Adds the **OpenCode CLI** local agent provider with provider-grouped model selection, and fixes critical model-picker popover rendering and anchoring across all multi-provider tabs.

### Highlights in 7.4.2

- **OpenCode CLI Provider (`arena/providers/opencode.py`)**:
  - Auto-detects the local `opencode` CLI, retrieves live models from `opencode models` merged with `~/.config/opencode/opencode.json` metadata (display names, context windows, capabilities), and supports streaming JSON output (`--format json --thinking`), tool progress reporting, permission modes (`--auto` / plan), and native multi-turn `--session` resume.
  - Added provider filter tabs (`All`, `beatai`, `ollama`, `opencode`, etc.) and group headers inside the searchable model picker popover.
- **Multi-Provider Model Picker Fixes (`arena/web/static/app.js`, `style.css`)**:
  - Fixed `openProviderModelPicker()` calling `openPopover()` with the wrong argument shape (which previously rendered an empty popover box on all extra-provider tabs).
  - Fixed `positionPopover()` and outside-click detection via `resolveLiveTrigger()` so async `renderModelChips()` re-renders never detach the trigger and teleport the popover to the top-left `(0, 0)` corner on Freebuff, DeepSeek, Antigravity, Claude, ChatGPT, or other provider tabs.
  - Wired the sidebar **Models** button (`#modelsNavBtn`) and Command Palette (`Choose model`) to display live counts and open the active provider's model picker.
- **Code Hygiene**:
  - Modernized Python type annotations (`X | None`, `list`, `dict`) and cleaned unused imports across `arena/models.py`, `arena/web/app.py`, and provider tests.

### Verification

- Static checks (`ruff`, `node --check`, `bash -n`, `python -m compileall`, Cyrillic UI hygiene, `qwen.py` untouched) pass.
- Full non-browser test suite: **518 passed**.

---

## Arena Desktop v7.4.1 (Native Linux)

Comprehensive security, reliability, streaming, and UI bug-fix release covering all Critical, Medium, and Low findings from the full codebase audit.

### Highlights in 7.4.1

- **Freebuff Web Provider (`freebuff.com/chat`)**:
  - Added **Freebuff (`F`)** as a signed-in WebKitGTK provider tab (`arena/providers/freebuff.py`) with `/api/auth/session` + NextAuth sign-in verification, live model discovery, multi-format SSE observation, and shared workspace `MEMORY.md`, skills, and read/write tools.
- **Security & Permission Hardening**:
  - Added per-launch desktop `?boot=<nonce>` cookie gate on `GET /` so unauthenticated local processes cannot scrape `<meta name="api-token">`.
  - Closed Auto-mode safe-command bypasses (newline/NUL injection, `git diff --output`/`--ext-diff`/`--textconv`, `git branch -[dDmMcCf]`, and sensitive path arguments), expanded catastrophic `rm` detection, scoped `PermissionBroker._always` per chat (excluding Agent Gateway), and defaulted Agent Gateway to off (`gateway_enabled is True`).
  - Protected `.git/config`, `.git/hooks/*`, and `.arena-artifacts/checkpoints/*` from agent writes, prevented symlink deletion from `rmtree`-ing external targets, validated checkpoint restore paths and blob names, hardened `_git_run` flags and symlink staging, locked/encrypted Google cookies at rest, stripped MCP `env` secrets on settings export, scoped local preview server routes by unguessable project tokens with directory listing disabled, and tightened `/api/media/save` SSRF redirect/IPv6/CGNAT checks.
  - Hardened CLI tools with workspace boundary enforcement, gated `browser_exec_js` behind explicit opt-in, stopped auto-loading Brave MCP from untrusted `cwd` (passing `BRAVE_API_KEY` via `env`), stripped fenced code blocks from XML tool parsers, and escaped Rich markup in tool output.
- **Engine, Providers & Backend Streaming**:
  - Aborted in-flight streams cleanly on page navigation/stop and tagged `_drive_queue` probes with `probeId`.
  - Added non-destructive cursor-based stream draining, inactivity deadline resets, `text_replace` forwarding, observed-SSE vs DOM deduplication, OAuth popup host titles, and WAF cookie filtering in `WebChatEngine`.
  - Fixed Claude model slug resolution and mid-stream/empty error handling, DeepSeek `response/fragments` routing, Kimi incremental Connect JSON parsing, ChatGPT duplicate stub removal, explicit `bool` returns from `_apply_model_selection`, and Antigravity SDK `permission_mode`/cancellation + CLI timeouts/non-zero exit reporting.
  - Fixed chat refresh race conditions, full-catalog sub-agent/fan-out model resolution beyond the first 14 models, duplicate preservation and ISO timestamp sorting in `history_sync`, empty-catalog cache clobbering, `RateLimit-Reset` parsing, lock-free MCP startup with failure backoff, Battle/Side-by-Side per-lane caches, strict UTF-8 SSE line splitting, and `shutdown_runtime()` shell cleanup.
- **Frontend Fixes**:
  - Defined missing frontend helpers (`esc`, `isUuidText`, `closeModal`), fixed `saveDraft()` and `showToast()` call sites, bound `sendMessage`, `submitVote`, and `addArtifactRecord` to their originating chat, preserved Arena mode across track switches, bounded Google sign-in polling, prevented relative markdown links from navigating away from the SPA, fixed single-lane Battle error handling, fixed emoji-safe retry trimming, added sequence guards to `loadChats`, and removed dead `#bootGate` code.

### Verification

- Static checks (`ruff check --select F821,F811,F823,B006,B023`, `node --check`, `bash -n`, `python -m compileall`, Cyrillic UI hygiene, `qwen.py` untouched) pass.
- Full non-browser test suite: **513 passed** (including 26 audit regression tests and 6 Freebuff provider tests).

---

## Arena Desktop v7.3.0 (Native Linux)

Adds pluggable **Multi-Provider Tabs** (**DeepSeek**, **Claude**, **ChatGPT**, and **Google Antigravity**), live per-provider AI model retrieval & selection, and shared-workspace read/write tools with full `PermissionBroker` controls across every provider.

### Highlights in 7.3.0

- **Multi-Provider Tabs (`arena/providers/`)**:
  - **DeepSeek (`◇`)**, **Claude (`◈`)**, and **ChatGPT (`◎`)** run inside persistent, signed-in Linux WebKitGTK windows (zero CLI tools, zero API keys, manual sign-in and manual human verification only).
  - **Google Antigravity (`▲`)** connects to your local `agy` CLI or `google-antigravity` Python SDK inside the active workspace.
  - Added **Settings → Providers** panel (`GET /api/providers`, `/api/providers/<id>/sign-in`, `/open`, `/verify`, `/models`) and expanded **`+ New tab ▾`** with all six tab providers.
- **Silent Background Streaming & Live Model Discovery**:
  - Native WebKit2GTK `evaluate_javascript` calls with exact UTF-8 byte lengths (fixing both strict-CSP `EvalError` on ChatGPT/Claude and `pywebview`'s UTF-8 script truncation bug).
  - **Claude** streams directly through `claude.ai`'s signed-in same-origin SSE API (`/api/organizations` → `/chat_conversations` → `/completion`) silently in the background, and retrieves real account models from `/api/bootstrap`, `/api/account`, and the live selector.
  - **ChatGPT** retrieves real account models from `/backend-api/models` and captures live SSE deltas via an observation-only `fetch()` clone hook + `/backend-api/conversation/<id>` hidden-window fallback.
  - **DeepSeek** discovers live `chat.deepseek.com` modes (Default, DeepThink, Search), uses composer-scoped submission, and captures live SSE reasoning/answer streams + `/api/v0/chat/history_messages` fallback.
  - **Antigravity** retrieves the full live local model catalog from `agy models` and forwards `--model` and permission-mode flags (`--mode plan`, `--mode accept-edits`, `--mode auto`, `--dangerously-skip-permissions`).
  - Added an interactive **per-provider model selector chip** in the bottom composer with search, org icons, live indicator, and on-demand refresh.
- **Shared Workspace Read/Write & Permissions Across All Providers**:
  - All providers inside a workspace folder share `MEMORY.md`, `AGENTS.md`, and live cross-tab sibling summaries (`[DeepSeek]`, `[Claude]`, `[ChatGPT]`, `[Antigravity]`, `[Arena]`, `[Google]`).
  - DeepSeek, Claude, and ChatGPT tabs inside a workspace folder now run Arena Desktop's multi-round `agent.LocalTools` loop (`ls`, `read_file`, `read_files`, `search`, `write_file`, `edit_file`, `mkdir`, `delete`, `run_cmd`, `set_todos`, plus local MCP connectors) governed by **`PermissionBroker`** (`Plan`, `Ask`, `Accept edits`, `Auto`, `Bypass`) with live tool cards, diffs, and checkpoints.

### Verification

- Static checks (`bash -n`, `node --check`, `python -m compileall`, static UI hygiene) pass.
- Non-browser test suite: **474 passed** on Linux with isolated test storage.

---

## Arena Desktop v7.2.0 (Native Linux)

Introduces the new Workspace-First UI (left Workspaces sidebar + IDE-style top tab bar with per-tab Arena/Google mode selection) and fixes Linux WebKitGTK Google AI mode sign-in & cookie export end-to-end.

### Highlights in 7.2.0

- **Workspace-First UI & Per-Tab Mode Selection**:
  - **Left Workspaces sidebar**: Manage multiple open project folders alongside the built-in **General** workspace (`GET/POST /api/workspaces`, `/api/workspaces/switch`, `/api/workspaces/<id>/remove`), with live tab counts and native folder picker support.
  - **IDE/Browser-style top tab bar**: One workspace holds multiple open tabs side-by-side — each tab carries its own **Arena (`✦`)** or **Google AI (`G`)** mode badge, close button, and live streaming indicator.
  - **Per-tab mode picker**: Clicking **`+ New tab ▾`** lets you choose **Arena mode** or **Google AI mode** for each new tab; switching tabs automatically adapts the composer without hiding sibling tabs.
  - **Shared cross-tab memory across modes**: Arena and Google tabs inside the same workspace share `MEMORY.md`, `AGENTS.md`, and live `[Arena]` / `[Google]` sibling-tab summaries.
  - **UI polish**: Removed the legacy top-bar chat bubble & global mode switcher in favor of a dedicated **History** button in the Workspaces sidebar footer, and kept the chat composer pinned cleanly at the bottom at a consistent width across both welcome and active chat views.
- **Linux WebKitGTK Google AI Mode Fixes**:
  - Fixed `GoogleEngine.show()` and `open_sign_in()` on Linux GTK (where `pywebview` sets `events.shown` during hidden startup), ensuring the Google sign-in window reliably pops up and raises to the front.
  - Fixed Linux WebKitGTK cookie export (`http.cookies.Morsel` value extraction + direct `WebKit2.CookieManager.get_cookies()` queries across `www.google.com` and `accounts.google.com`, plus automatic cookie export on `/api/google/status` and `/api/google/verify`).
  - Fixed `ReferenceError: Can't find variable: googleDone` in Google-mode account rendering (which previously caused false *"Local server is unavailable"* banners), kept the top-right Google profile pill visible, pinned `gi.require_version("Gtk", "3.0")` in `arena/diag.py`, and eliminated Windows `System.Windows.Forms` log spam on Linux.

### Verification

- Static checks (`bash -n`, `node --check`, `python -m compileall`, static UI hygiene) pass.
- Non-browser test suite: **465 passed** on Linux with fully isolated test storage.

---

## Arena Desktop v7.1.0 (Native Linux)

Adds live cross-tab project memory and completes a full Linux runtime hardening pass.

### Highlights in 7.1.0

- **Live cross-tab project memory**:
  - Chats now record their canonical project `workspace` path and automatically share compact live summaries (goal, latest ask, edited files, latest outcome — capped at 5 tabs / 2,500 chars) across sibling tabs in the same project folder, account, and track.
  - Whenever Tab A finishes a turn, already-open Tab B detects the changed `memory_hash` and picks up the updated context on its next message (with zero duplicate injection when unchanged).
  - Added per-track **Share recent tabs in this project** toggle, a read-only **Live cross-tab context** preview, and a one-click **Snapshot tabs to MEMORY.md** button (`POST /api/memory/sync-tabs`) in **Settings → Memory**.
  - Fixed `_memory_block()` to read track-scoped `_global_memory_file()` (`memory.md` vs `memory-google.md`), wired memory injection into Google Supervisor runs, and included `memory_global_google` in settings export/import.
- **Linux runtime hardening**:
  - **Clean lifecycle shutdown**: Added idempotent `shutdown_runtime()` and `_shutdown_and_exit()` wired to `SIGINT`/`SIGTERM`, tray **Quit**, window close, and process exit — cleanly cancelling active chats/sub-agents, stopping Agent Gateway tunnels, shutting down MCP servers, closing preview servers, and removing `instance.json`/PID files.
  - **Native GTK main-thread marshaling**: Replaced legacy WinForms `BeginInvoke`/`CoreWebView2` wrappers in `arena/diag.py` with `GLib.idle_add` so off-main-thread `show`/`hide`/`resize`/`move`/`restore` calls execute safely on GTK instead of silently no-oping, and wrapped `engine_win` identically.
  - **WebKitGTK App Cache tracking**: Added `~/.arena-personal/webview` (`"webview"`) to `BROWSER_PROFILES` and live in-use cache protection.
  - **Security & hygiene**: Removed legacy un-permissioned `/api/terminal` and `/api/files/*` routes, moved automation scheduler startup out of module import time, and bounded `_SUBAGENT_CONTEXTS` and `_NATIVE_OUT_OVERRIDE` caches.

### Verification

- Static checks (`bash -n`, `node --check`, `python -m compileall`, static UI hygiene) pass.
- Non-browser test suite: **461 passed** on Linux with fully isolated test storage.

---

## Arena Desktop v7.0.0 (Native Linux)

Major milestone transforming Arena Desktop into a pure, first-class **native Linux** desktop application (WebKitGTK 4.1 + GTK 3).

### Highlights in 7.0.0

- **Pure Linux codebase**: Dropped all Windows-only launchers, CI jobs, Win32/DPAPI/COM/WebView2/winget code paths, and removed the stale 25.5 MB archive from the repository.
- **Linux Secret Service encryption at rest**: Session cookies (`cookies.txt` and `accounts.json`) are encrypted with AES-256-GCM (`ARENA-SECRET-v1:`) using a master key stored in GNOME Keyring / KDE KWallet via `secret-tool`, with opportunistic migration from plaintext and `0600` fallback on headless systems.
- **Chromium `v11` & Chromium 130+ cookie import**: Fixed Linux Chromium AES-128-CBC decryption (16-byte space IV + 32-byte host-hash prefix) and added Secret Service Safe Storage password lookup via `secret-tool`.
- **One-click Linux `cloudflared` installer**: Settings → Components downloads the pinned official Cloudflare Linux static binary (`x86_64` / `arm64`), verifies its SHA-256 checksum, installs to `~/.arena-personal/bin/cloudflared` (`0755`), and detects system `WebKitGTK 4.1` and `python3`.
- **Native desktop notifications & clipboard**: Added `notify-send` notifications (works even when the system tray is off) and Wayland/X11 clipboard detection (`wl-paste`, `xclip`, `xsel`).
- **Bug fixes & CI**:
  - Fixed frozen Linux startup readiness check attempting to import Windows `pythonnet` (`clr`).
  - Fixed single-account sub-agent child chats disappearing from `/api/chats` (and bypassing the browser engine) due to the `"current"` scheduler sentinel leaking as `account_id`.
  - Added push/PR CI workflow (`.github/workflows/ci.yml`), isolated all pytest config paths from `~/.arena-personal`, added SHA-256 verification for `nfpm` in `packaging/build-packages.sh`, and fixed `SKIP_APPIMAGE=1` checksum exit behavior.

### Release Formats

Every Linux release ships five formats with `SHA256SUMS`:
- `.deb` (Debian / Ubuntu)
- `.rpm` (Fedora / openSUSE)
- `.pkg.tar.zst` (Arch / CachyOS / Manjaro)
- `.AppImage` (portable)
- `.tar.gz` (manual archive + `install-linux.sh`)

### Verification

- Static checks (`bash -n`, `node --check`, `python -m compileall`, static UI hygiene) pass.
- Non-browser test suite: **454 passed** on Linux with fully isolated test storage.
- Single-file ELF binary and `.deb` / `.rpm` / `.pkg.tar.zst` / `.tar.gz` packages verified free of host GTK icon themes.

Released under the [MIT License](LICENSE). Not affiliated with Arena AI Inc.
