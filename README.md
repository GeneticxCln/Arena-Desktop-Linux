<p align="center">
  <img src="assets/logo.png" alt="Arena Desktop logo" width="96" />
</p>

<h1 align="center">Arena Desktop</h1>

<p align="center">
  <b>A native Linux multi-provider AI workspace for <a href="https://arena.ai">arena.ai</a> and 11+ AI providers —
  battles, side-by-side chat, local code graph, MCP tools, browser automation, built-in Linux terminal,
  and multi-theme UI in one WebKitGTK window.</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/version-7.9.0-8b5cf6?style=flat-square" alt="Version 7.9.0" />
  <img src="https://img.shields.io/badge/platform-Linux-blue?style=flat-square" alt="Linux" />
  <img src="https://img.shields.io/badge/python-3.11%2B-3776ab?style=flat-square" alt="Python 3.11+" />
  <img src="https://img.shields.io/badge/providers-13%20tracks-f59e0b?style=flat-square" alt="13 AI tracks" />
  <img src="https://img.shields.io/badge/models-400%2B%20via%20arena.ai-10b981?style=flat-square" alt="400+ models via arena.ai" />
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-green?style=flat-square" alt="MIT license" /></a>
</p>

<p align="center">
  <img src="docs/screenshots/home.png" alt="Arena Desktop v7.9.0 home screen (Graphite theme, demo data)" width="900" />
</p>

> [!IMPORTANT]
> Arena Desktop is an **unofficial community client** and is not affiliated with or endorsed by Arena AI Inc.
> or any third-party AI provider. All model requests run through your own accounts and manual sign-in sessions.
> Human verification challenges are always completed manually by you.

---

## Overview

Arena Desktop is a zero-bundler, zero-CDN native Linux desktop workspace (`pywebview` + `WebKitGTK 4.1` + local Flask API) that brings `arena.ai` and major web/local AI providers together with local developer tooling:

- **13 AI Tracks in One Workspace**: Open tabs per project folder across **Arena (`✦`)**, **Google AI Mode (`G`)**, **DeepSeek (`◇`)**, **Claude (`◈`)**, **ChatGPT (`◎`)**, **Qwen (`Q`)**, **Kimi (`K`)**, **Z.AI / GLM (`Z`)**, **MiniMax (`M`)**, **Freebuff (`F`)**, **Tencent AI Studio / Hy4 (`T`)**, **OpenCode (`OC`)**, and **Google Antigravity (`▲`)** — sharing workspace files, `MEMORY.md` / `AGENTS.md`, skills, and live cross-tab summaries.
- **Appearance & Multi-Theme System**: 7 curated dark & light themes (**Graphite**, **Paper**, **Midnight**, **Deep Moss**, **Arctic Slate**, **Warm Dusk**, **Cool Mist**) plus **System** auto-follow, 7 independent accent color presets, typography/reading-width/density controls, live `xterm.js` palette sync, and zero-FOUC server + native window boot.
- **Native SQLite Code-Graph Engine**: Zero-dependency local AST & symbol index (`arena/code_graph.py`) giving every agent 5 read-only graph tools (`graph_context`, `graph_search`, `graph_neighbors`, `graph_impact`, `graph_read`) across Python, JS/TS, Go, Rust, Java/Kotlin/C#/Scala, C/C++, Ruby, PHP, and Bash — plus an optional external `ix-memory` (`ix mcp`) STDIO connector preset.
- **Workspace Sync, Local Tools & Built-in Skills**: Grant models controlled folder access (`ls`, `read_file`, `read_files`, `search`, `write_file`, `edit_file`, `mkdir`, `delete`, `run_cmd`), browser automation (`browser_*`), and HTML-to-MP4 rendering (`render_video`) under 5 permission modes (`Plan`, `Ask`, `Accept edits`, `Auto`, `Bypass`), with automatic file checkpoints, one-click Undo, and **15 built-in engineering skills**.
- **Built-in Native Linux Terminal Emulator**: Resizable bottom PTY drawer (`` Ctrl+` ``) powered by vendored offline `xterm.js` and real Linux pseudo-terminals (`pty`/`termios`), supporting multiple shell tabs, full-screen TUIs (`vim`, `htop`, `btop`), live theme/font sync, and one-click **Send to chat**.
- **MCP Servers & Agent Gateway**: Connect local STDIO MCP servers (presets, JSON, or CLI commands), toggle Arena account connectors, and expose selected local MCP tools or your workspace to native Arena Agent via a pairing-protected Cloudflare Quick Tunnel (`cloudflared`).

---

## Appearance & Multi-Theme UI

Customize every surface live with zero reload via **Settings → Appearance** (or press `Ctrl+K` and type `Theme:`):

- **7 Built-in Themes + System Auto**: `Graphite` (warm charcoal default), `Paper` (warm alabaster light), `Midnight` (OLED blue-black), `Deep Moss` (classic sage-emerald), `Arctic Slate` (Nord-inspired), `Warm Dusk` (twilight plum), `Cool Mist` (daylight slate light), and `System` (`prefers-color-scheme`).
- **7 Independent Accent Presets**: `Default`, `Emerald`, `Blue`, `Violet`, `Amber`, `Rose`, and `Teal` — contrast-tuned separately for dark and light themes.
- **Typography, Width & Density**: Text size (`13px`–`16px`), message font (*System Sans*, *Editorial Serif*, *Monospace*), reading width (*Focused*, *Standard*, *Wide*, *Full*), interface density (*Compact*, *Comfortable*, *Spacious*), ambient glow, code line wrapping, reduced motion, and automatic `xterm.js` terminal palette sync.

<p align="center">
  <img src="docs/screenshots/appearance.png" alt="Settings — Appearance tab in Paper Light theme with Blue accent (demo data)" width="900" />
</p>

---

## Multi-Provider Workspace (13 Tracks, No API Keys Required)

Organize chats by project folder in the left **Workspaces** sidebar and mix providers freely in the tab bar:

| Track | Badge | Engine / Runtime | Highlights |
| --- | :---: | --- | --- |
| **Arena** | `✦` | Embedded `arena.ai` WebKitGTK | 400+ models, Battle / Side by Side / Direct / Native Agent, Search, Image, Video |
| **Google AI Mode** | `G` | Embedded Google WebKitGTK | Dedicated Google AI track with Superviser integration & optional OLED canvas |
| **DeepSeek** | `◇` | Persistent WebKitGTK window | Live model switching (DeepSeek / R1 reasoning), SSE capture, shared tools |
| **Claude** | `◈` | Persistent WebKitGTK window | Manual sign-in, live model discovery, SSE streaming, shared workspace tools |
| **ChatGPT** | `◎` | Persistent WebKitGTK window | Manual sign-in, session verification, live model catalog, shared tools |
| **Qwen** | `Q` | Persistent WebKitGTK window | Manual sign-in, live Qwen model switching, shared workspace tools |
| **Kimi** | `K` | Persistent WebKitGTK window | Manual sign-in, live model selection, SSE observation, shared tools |
| **Z.AI / GLM** | `Z` | Persistent WebKitGTK window | Manual sign-in, live GLM models, SSE observation, shared tools |
| **MiniMax** | `M` | Persistent WebKitGTK window | Manual sign-in, live MiniMax models, shared workspace tools |
| **Freebuff** | `F` | Persistent WebKitGTK window | Codebuff/Freebuff web chat with Vercel AI stream parsing & workspace tools |
| **Tencent AI Studio** | `T` | Persistent WebKitGTK window | `aistudio.tencent.ai` (Hy4 / Hy4 flash), `getuserinfo` auth, XHR+fetch SSE |
| **OpenCode** | `OC` | Local `opencode` CLI | Auto-detects local OpenCode runtime, live models, session resume |
| **Google Antigravity** | `▲` | Local SDK / `agy` CLI | Connects to local Antigravity Python SDK or `agy` CLI runtime |

<p align="center">
  <img src="docs/screenshots/providers.png" alt="Settings — Multi-Provider tab showing persistent WebKitGTK & local CLI providers (demo data)" width="900" />
</p>

---

## Key Features

### Chat, Models & Multi-Account Workflow
- **All Arena Modes & Modalities**: Battle (anonymous A/B + real voting & model reveal), Side by Side, Direct, Native Agent Mode, and Local Agent across Text, Code, Web Search, Image, Video, and Auto.
- **Multi-Model Fan-Out & Parallel Chats**: Ask 2–4 models in parallel with an automated comparison summary; run multiple chats concurrently with independent Stop controls, per-chat drafts, message queueing, full-text search (`Ctrl+F`), fork from any message, **Compact** context rollover, and Markdown / standalone HTML export.
- **Multi-Account Management**: Isolated per-account chat lists, one-click switching, cloud history sync (`Refresh from Arena`), Chromium-family cookie import (`Chrome`, `Chromium`, `Brave`, `Edge`, `Vivaldi`, Flatpak), and optional account pacing.
- **Command Palette (`Ctrl+K`) & Workspace Panel**: Instant fuzzy jump to chats, actions, and themes; right-side floating **Workspace** panel with file tree, sandboxed HTML/Markdown/PDF/media previews, **Git** tab (status, diff, stage/unstage, local commit), and **MCP** controls.

<p align="center">
  <img src="docs/screenshots/agent-mode.png" alt="Side-by-Side dual-model dialogue with Workspace Files, Git & MCP panel (demo data)" width="900" />
</p>

### Local Code Graph, Agent Tools, Browser & Video
- **Native SQLite Code Graph (`arena/code_graph.py`)**: Per-workspace `.arena-artifacts/codegraph.db` (`WAL`, automatic incremental updates on file edits, Battle/Side-by-Side lane isolation) exposing 5 read-only tools:
  - `graph_context` — symbol/file neighborhood or BM25+graph issue localization
  - `graph_search` — definitions-first symbol search
  - `graph_neighbors` — exact `callers`, `callees`, `imports`, `imported_by`, `overrides`
  - `graph_impact` — transitive blast radius, risk level, and affected tests
  - `graph_read` — read definition source by symbol name or line range
- **15 Built-in Engineering Skills (`arena/builtin_skills/`)**: `choose-a-skill`, `code-graph`, `engineering-principles`, `explain-code`, `motion-video`, `plain-prose`, `plan-loop`, `prove`, `reverse-engineer`, `review-loop`, `scoped-fix`, `security-review`, `test-first`, `unstick`, and `wide-audit` — plus custom workspace/user skills in **Settings → Skills**.
- **Built-in Browser Automation & Video Rendering**: Private Chrome CDP tools (`browser_open`, `browser_snapshot`, `browser_click`, `browser_fill`, `browser_press`, `browser_select`, `browser_wait`, `browser_read`, `browser_screenshot`, `browser_back`, `browser_close`) and frame-exact animated HTML-to-MP4 export (`render_video`).
- **Built-in Linux PTY Terminal (`` Ctrl+` ``)**: Real interactive shells with multi-tab support, live theme & font-size synchronization, and **Send to chat**.

<p align="center">
  <img src="docs/screenshots/terminal.png" alt="Midnight theme with built-in Linux PTY terminal drawer (demo data)" width="900" />
</p>

### Native Linux Security & Desktop Integration
- **Secret Service Encryption**: `ARENA-SECRET-v1:` AES-256-GCM via GNOME Keyring / KDE KWallet (`secret-tool`), falling back cleanly to `0600` files in headless setups.
- **Local API & Workspace Hardening**: Per-instance `X-Arena-Token` + boot nonce authentication, loopback-only host/origin checks, symlink & path-traversal confinement across workspace tools and settings imports, and constant-time pairing auth on the Agent Gateway.
- **Linux Desktop Polish**: XDG `arenadesktop://` deep links, native `notify-send` notifications, optional system tray with themed Quick Ask popup, one-click SHA-256-verified `cloudflared` installer, Wayland/X11 clipboard support, and portable mode (`portable.txt` next to the binary or AppImage).

---

## Installation (Linux)

Download the latest release from [GitHub Releases](https://github.com/GeneticxCln/Arena-Desktop-Linux/releases):

| Format | Package | Install Command |
| --- | --- | --- |
| Debian / Ubuntu | `arena-desktop_<version>_amd64.deb` | `sudo apt install ./arena-desktop_<version>_amd64.deb` |
| Fedora / openSUSE | `arena-desktop-<version>-1.x86_64.rpm` | `sudo dnf install ./arena-desktop-<version>-1.x86_64.rpm` |
| Arch / CachyOS / Manjaro | `arena-desktop-<version>-1-x86_64.pkg.tar.zst` | `sudo pacman -U arena-desktop-<version>-1-x86_64.pkg.tar.zst` |
| Portable (any distro) | `Arena-Desktop-<version>-linux-x86_64.AppImage` | `chmod +x Arena-Desktop-*.AppImage && ./Arena-Desktop-*.AppImage` |
| Manual tarball | `Arena-Desktop-linux-x86_64.tar.gz` | Extract and run `./install-linux.sh` or `./Arena-Desktop` |

### System Runtime Requirements

WebKitGTK 4.1 and GTK 3 are required system packages:

| Distribution | Packages |
| --- | --- |
| Arch / CachyOS / Manjaro | `sudo pacman -S --needed webkit2gtk-4.1 python-gobject` |
| Debian / Ubuntu | `sudo apt install python3-gi gir1.2-webkit2-4.1 gir1.2-gtk-3.0` |
| Fedora | `sudo dnf install python3-gobject gtk3 webkit2gtk4.1` |
| openSUSE | `sudo zypper install python3-gobject WebKit2GTK-4.1` |

See [`README_LINUX.md`](README_LINUX.md) for detailed packaging, troubleshooting, and optional tool notes (`secret-tool`, `notify-send`, `wl-paste`/`xclip`, `ffmpeg`).

---

## Run or Build from Source

```bash
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/python arena-cli.py          # Desktop GUI
.venv/bin/python arena-cli.py --cli    # Terminal CLI
```

Build the single-file ELF binary and all Linux distribution packages:

```bash
./build-linux.sh                # checks + pytest + PyInstaller ELF + .tar.gz
./packaging/build-packages.sh   # .deb, .rpm, Arch .pkg.tar.zst, AppImage, SHA256SUMS
```

App data (settings, chats, accounts, logs) lives in `~/.arena-personal/` (or `./data` next to the binary/AppImage when `portable.txt` is present).

---

## Testing

```bash
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m pytest -q
node --check arena/web/static/app.js
xvfb-run -a .venv/bin/python scripts/smoke_linux.py dist/Arena-Desktop
```

A built-in demo mode (`?demo=1`) simulates chats, models, themes, workspace files, git diffs, and terminal output locally without needing an account.

---

## Architecture

```
┌─────────────────────────── Arena Desktop (pywebview / WebKitGTK) ───────────────────────────┐
│  Vanilla SPA + Themes (arena/web/static/) ──► local Flask API + SSE (arena/web/app.py)      │
│                                                    │                                        │
│       ┌──────────────────────┬─────────────────────┼───────────────────────┐                │
│       ▼                      ▼                     ▼                       ▼                │
│  arena.ai & Google     11 Extra Providers     Local Tools + Graph     PTY Terminal + MCP    │
│  (engine.py /          (arena/providers/      (agent.py, code_graph,  (terminal.py,         │
│   google_ai.py /        WebKitGTK & CLI)       browser_agent,          connectors.py,       │
│   native_agent.py)                             video_render, skills)   gateway.py)          │
└─────────────────────────────────────────────────────────────────────────────────────────────┘
```

| Module | Role |
| --- | --- |
| `arena/desktop.py` | Native Linux window shell (`pywebview` + WebKitGTK 4.1 / Qt fallback), tray, Quick Ask, `notify-send` |
| `arena/themes.py` | Shared theme & accent registry, settings normalization, zero-FOUC boot attrs & native window palette |
| `arena/web/app.py` | Local Flask API, SSE streaming, chat/account orchestration, Workspace Git & previews |
| `arena/web/static/` | Pure vanilla HTML/CSS/JS SPA (no npm/bundler/CDN) + vendored offline `xterm.js` |
| `arena/providers/` | Pluggable WebKitGTK & local CLI/SDK providers (`deepseek`, `claude`, `chatgpt`, `qwen`, `kimi`, `zai`, `minimax`, `freebuff`, `tencent`, `opencode`, `antigravity`) |
| `arena/engine.py` | Hidden `arena.ai` WebKitGTK window executing signed-in requests & Server Actions |
| `arena/google_ai.py` | Dedicated Google AI Mode WebKitGTK engine & Superviser integration |
| `arena/contracts.py` | `arena.ai` wire formats, stream parsing, upload validation |
| `arena/native_agent.py` | Native Arena Agent Mode protocol + `arena/native_subagents.py` |
| `arena/agent.py` | Local folder-tools loop (`/bin/sh -lc`, checkpoints, undo, plan/todo cards, tool dispatch) |
| `arena/code_graph.py` | Native pure-Python SQLite (`WAL`) multi-language AST/symbol code-graph engine |
| `arena/skills.py` | Built-in & workspace/user skill loader (`arena/builtin_skills/*.md`) |
| `arena/browser_agent.py` | Private Chrome CDP browser automation tools |
| `arena/video_render.py` | Frame-exact animated HTML-to-MP4 video renderer |
| `arena/terminal.py` | Native Linux PTY (`pty`/`termios`) interactive terminal session manager |
| `arena/gateway.py` | Loopback Agent Gateway + Cloudflare Quick Tunnel manager |
| `arena/connectors.py` | Local STDIO MCP server manager & presets (including `ix-memory`) |
| `arena/components.py` | Linux component detection (`WebKitGTK 4.1`, `Python`, `Node.js`, SHA-256 `cloudflared` installer) |
| `arena/crypto.py` | Linux Secret Service (`ARENA-SECRET-v1:` AES-256-GCM) credential protection |
| `arena/deep_links.py` | XDG `arenadesktop://` protocol registration and single-instance handoff |
| `arena/permissions.py` | Permission modes (`Plan`, `Ask`, `Accept edits`, `Auto`, `Bypass`) and per-chat approval broker |
| `arena/models.py` | Dynamic `arena.ai` & per-provider model catalog |
| `arena/history_sync.py` | Cloud-to-local chat history conversion & merge |

---

## Limitations

- **Linux-only**: Targets Linux desktops with WebKitGTK 4.1 (or QtWebEngine fallback).
- **Provider limits apply**: Daily spend caps, modality/model rate limits, and account gates are enforced server-side by `arena.ai` and each connected provider.
- **Manual human checks**: Verification challenges open in the embedded window for you to complete manually.
- **Code mode sandbox**: Arena's remote Code sandbox only sees files it created/edited there (see [`KNOWN_ISSUES.md`](KNOWN_ISSUES.md)).

---

## License

Released under the [MIT License](LICENSE). Not affiliated with Arena AI Inc.
For bugs and feature requests, use [GitHub Issues](../../issues).
