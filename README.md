[Polski README](README_PL.md) · [License](LICENSE) · [Attribution](NOTICE)

![Anonymous Agent banner](assets/banner.png)

# Anonymous Agent — Nemo

**Version: 1.5.2**

Nemo is a local-first, tool-using AI agent with a lightweight web UI and browser automation through Chromium CDP or native W3C WebDriver BiDi for Firefox/Tor Browser. You choose the model, provider, tools, and level of autonomy. The application runs on your machine; the selected model may be remote or local, depending on your configuration.

Here, **“Anonymous” by default means local operation, no remote telemetry, and user control over credentials and data**—not network anonymity. The optional **Tor Browser (BiDi)** mode routes browser traffic only (including `.onion`) through the Tor network. Requests to external AI model APIs still leave directly over your normal connection; for end-to-end network privacy, use a local model such as Ollama.

Nemo is an independent project, not a cloud service and not a bundled LLM. Its lightweight footprint refers to the agent runtime and UI; browser memory and model/provider requirements vary, and local inference can require substantially more resources.

## What makes Nemo different?

Version 1.5.2 builds on the iPhone-focused responsive UI with safer local JSON recovery, verified profile backup/restore, consistent provenance for untrusted content, a first-run PL/EN wizard, hardened provider connectivity/tool-call tests, and Linux + Windows CI with 12 offline Golden Tasks. Release UI polish ships as r53. A profile backup can still contain private session content despite secret redaction. Earlier browser, execution, and low-resource performance improvements remain part of the release. Highlights include the `Dostęp do stron` domain policy, opt-in browser cookies/storage without disk or SSE leakage, `bubblewrap` sandboxing with `--info-fd`, centralized `redaction.py`, hardened updater/Nuclei/Virtual Desktop/ZIP-bomb handling and `MAX_LOG_BYTES`; `GZipSSEBypassMiddleware`, `sessions_index.json`, RAM-backed `/context`, incremental Thoughts and deferred UI scripts; real `Cache Hit Rate (%)` reporting; smarter Subagents; and complete PL/EN localization (1039/1039 keys). The registry remains **36 base tools + 3 opt-in tools** (including clipboard). Windows ZIP + Python 3.12 + `Start_Nemo_Windows.bat`, the no-bwrap fallback and Chrome CDP were verified in a clean start on physical Windows hardware.

| Feature | What it does |
|---|---|
| **Zero built-in agent censorship (BYO model)** | Nemo adds no content-moderation layer or blanket tool blocklist of its own. Explicit `deny_tools`/policy rules and configured access controls still apply. Your chosen model/provider may enforce its own content and tool-use policies. |
| **Your prompt, your role** | Set a custom system prompt, enable/disable it, and reinject it every configurable number of user turns to reduce role drift in longer sessions. |
| **Browser CDP + native WebDriver BiDi** | CDP remains the default Chromium engine. Firefox and Tor Browser can use native W3C WebDriver BiDi without Playwright, Selenium, or `geckodriver`; the Tor browser profile is cloned from `profile.default` into `data/tor-agent-profile/` by the Quickstart. BiDi avoids forced viewport changes and supports `.onion` browsing. |
| **Network Tap (`browser_read_page`, `mode="network"`)** | Inspect bounded JSON XHR/Fetch responses through CDP or BiDi, with a 25-entry-per-tab buffer, secret redaction, and untrusted-content boundaries. No extra tool is registered. |
| **Isolated Subagents + Diff Gate** | Delegate through `subagent_run` with `readonly`, `research`, or `staging_files` permissions. File changes are staged separately, reviewed as SHA-256-backed unified diffs, conflict-checked, and applied only after approval. |
| **Local Analytics** | Review metadata-only performance summaries, KPIs, charts, and tables for 24 hours, 7 days, or 30 days. Prompts and tool outputs are not recorded. |
| **Auditable Learning** | Analyze recent sessions on request, inspect evidence-backed proposals, and explicitly approve, edit, or reject reversible rules. No rule becomes active automatically. |
| **Persistent Skills v2** | Keep active skills in session state with SHA-256 verification and backward migration; combine skills, use `/skill off`, validate YAML frontmatter, and edit descriptions/YAML in Settings. Active skills appear as removable chips, with `/` autocomplete above the composer. |
| **Reliable `/deep-research`** | Track research work in a backend Task Ledger, enforce cumulative source-quality gates, deduplicate Subagent URLs, preserve research state through compression and Branch, and show a backend research audit in the chat trace. |
| **Instructions** | Use a dedicated Instructions tab and a clear hierarchy of system/security, current user instruction, active Skill, and approved rules. Existing sessions/settings remain backward-compatible. |
| **HTTP, WebSocket & LAN security** | Validate Host on all API routes, check Origin/Referer and Fetch Metadata against CSRF/CSWSH, reject remote API access without a PIN, and restrict remote PIN changes. |
| **Lightweight Browser CDP Pro reading** | Existing `browser_read_page` supports `outline`, `ax`, `scope`, and `diff` modes; measured pages use 56–98% fewer tokens, with untrusted web content explicitly marked. |
| **Layered web search** | Optional Tavily, Brave Search, or SearXNG APIs, individual DDGS engines, then independent Bing RSS and Seznam HTML fallbacks. |
| **App window + full PWA** | Default `--app=` UI window with a Settings switch to a normal tab, installable PWA assets, and a way to reopen the working browser tab while taking control. |
| **Split-Screen & Take Control** | Inspect the live browser viewport beside chat. Pause the agent for manual login, MFA, or browser actions, then return control to Nemo. |
| **Vision & attachments** | Attach files and images, preview supported attachments, and inspect image analysis in a collapsible view. |
| **Workspace downloads** | Download generated files from the local workspace through the UI. |
| **Branch conversations** | Create an alternate conversation path without losing the original thread. |
| **Lazy MCP** | Discover and load MCP tools on demand through a compact manifest; credential-like fields are masked in settings/UI flows. |
| **Token-aware context compression** | Trigger context compression against token budgets to reduce unnecessary prompt growth in longer sessions. |
| **Self-Healing** | Bounded retry/repair behavior with cycle detection and a per-task tool-call budget. |
| **RAM session cache** | Keep a bounded LRU cache of active session objects in memory while session history is persisted separately. |
| **Mobile PWA & LAN HTTPS** | Use the responsive interface from a phone over explicitly enabled LAN access. HTTPS is supported; an optional PIN uses PBKDF2-HMAC-SHA256 and rate-limited login attempts. |
| **Reliable long-running tasks** | SSE-aware streaming, automatic continuation safeguards, context-aware tool recovery, and chunked file writes for large scripts. |
| **Readable session folders** | New session folders use `YYYY-MM-DD_HH-MM-SS`; older sessions and Branch histories remain compatible. |
| **Provider fallback & updater** | Configure backup provider profiles and an opt-in GitHub Releases updater with a file whitelist. |
| **Local automations** | Manage local schedules and runs through a REST-only store/scheduler/runner and the dedicated Automations panel; they are not registered as direct LLM tools. |
| **Browser Recipes (CDP/BiDi)** | Save and run declarative browser procedures in the active Chromium CDP or Firefox/Tor WebDriver BiDi context. |
| **Virtual Desktop (X11/Xvfb)** | Use an isolated virtual display with screen capture, OCR inspection, pointer/keyboard control, idle cleanup, and LAN PIN-protected remote access. |
| **Nuclei security scanner** | Opt-in scanner integration with safe argument-based execution, binary/template validation, reports, and persisted settings. |
| **Live Preview & Remote Takeover** | Stream CDP/BiDi previews over WebSocket, isolate preview tabs, avoid stealing focus on X11, and control the browser remotely from mobile with LAN PIN protection. |
| **Browser safety hardening** | Protect AX IDs and SPA re-render recovery, reject stale element IDs, restrict JavaScript access to browser storage, redact secrets, and prevent repeated navigation loops. |
| **Reasoning and execution safeguards** | Detect repeated reasoning output, compact context semantically, preserve tool-call/result pairs, bound child-process output, and protect Subagent staging from symlink escapes. |
| **Command palette & spatial UI** | Use the command palette, spatial layout, Thoughts panel, refreshed composer, and Nemo mask branding. |
| **Linux desktop launcher** | Start the local service and its dedicated Chromium app window with `start_nemo_desktop.sh`. |

## Instructions and Skills

Nemo uses a dedicated **Instructions** tab. Instruction priority is explicit: **System/Security → current user instruction → active Skill → approved rules**. Skills can be activated persistently per session, combined, edited with YAML frontmatter, and inherited by Subagents under filtered rules.

## Architecture and attribution boundary

Nemo ships its own minimal built-in core runtime in `app/core/` (schema types, settings models, OpenAI-compatible HTTP client, core tools, Sentinel policy/audit interfaces, encrypted credential vault, and web search providers). Portions of `app/core/` were adapted from nanoMuse 1.0.9 (GNU GPL-3.0-or-later); see [`NOTICE`](NOTICE) for historical attribution. Nemo no longer installs or imports nanoMuse at runtime. In addition to `app/core/`, the project maintains its own application, browser, orchestration, context, attachment, security, and user-interface layers, including:

- the lightweight CDP browser engine in `app/tools/browser_cdp.py`, including iframe-aware operations, plus native WebDriver BiDi for Firefox/Tor Browser in `app/tools/browser_bidi.py`;
- the Split-Screen browser preview and Take Control / Return Control workflow, with a separate app-window UI and working browser context;
- Lazy MCP discovery, its compact manifest, and secret masking;
- token-budget-driven context compression and session orchestration;
- the Vision/attachment pipeline and workspace file downloads;
- conversation branching (`Branch`);
- Self-Healing cycle detection and task-wide tool budgets;
- the in-memory LRU session cache;
- LAN HTTPS, optional PBKDF2-HMAC-SHA256 PIN authentication with rate limiting, and the mobile/PWA interface.

`app/unrestricted.py` is a small, auditable (~35-line) runtime patch that replaces the built-in Sentinel policy's automatic evaluation behavior: it allows calls by default instead of applying automatic warning/taint-based blocks, while still honoring explicit `deny_tools` entries and matching policy rules (including explicit deny rules). Review this file before enabling broad tool access.

## Quick start

### Windows 10/11
1. Download the repository ZIP and extract it.
2. Install Python **3.11+** (for example, `winget install Python.Python.3.12`).
3. Double-click `Start_Nemo_Windows.bat`.

A clean Windows start from the repository ZIP with Python 3.12, the batch launcher, the fallback when bwrap is unavailable, and Chrome CDP was verified on physical Windows hardware.

### Linux (including Linux Mint)
1. Extract the repository.
2. Install Python 3.11+ and venv support. On Debian/Ubuntu/Mint, start with `sudo apt install python3 python3-venv`; some older releases need a newer Python package.
3. Run `./start_nemo_linux.sh` (or `./start_nemo_desktop.sh` to launch the dedicated Linux desktop window).

The launchers create local .venv environments, install requirements, and start the app. The UI opens in a dedicated --app= window by default; choose a normal browser tab in Settings or pass --tab-mode (use --app-mode to force the app window). The first run requires you to configure a provider/model in Settings.

### Firefox / Tor Browser (optional BiDi mode)

Nemo can also automate Firefox or Tor Browser through native W3C WebDriver BiDi. Use the in-app Quickstart to locate Tor Browser and clone its `TorBrowser/Data/Browser/profile.default` into Nemo's separate `data/tor-agent-profile/` working profile. BiDi does not force the Tor browser viewport dimensions; the browser window must remain visible and active. Browser navigation (including `.onion`) uses Tor, but remote model/API requests do not.

## Models and providers

Nemo uses OpenAI-compatible provider interfaces. Configure a compatible API endpoint, API key (if required), and model in **Settings**. Providers can be hosted services or local servers such as Ollama/LM Studio. Availability, model capabilities, pricing, and safety behavior are determined by the provider/model you select.

## Browser automation and security considerations

Nemo uses local CDP for Chromium and native W3C WebDriver BiDi for Firefox/Tor Browser, each with a dedicated working profile under data/, separate from your everyday browser profile. **Do not expose the CDP or BiDi control interfaces to untrusted networks.** The **`Dostęp do stron`** (`site_filter`) domain policy controls agent navigation and browser actions, but it is **not a network firewall**: it does not filter independent subresource, XHR, WebSocket, or separate iframe requests. A third-party page can contain prompt-injection content intended to manipulate an agent with browser or tool access. Review actions and tool results, especially when using full-access; that mode can read or modify files and run commands within the permissions granted to the process.

LAN access is off by default. Enable it only when needed, prefer HTTPS, and consider enabling the optional PIN. A PIN and HTTPS reduce exposure but do not make an untrusted network safe. The optional Tor Browser (BiDi) mode routes only browser traffic through Tor. Requests sent to hosted model providers still use your regular network connection; use a local model (for example, Ollama) if you need model inference to stay on-device.

## Privacy

- There is no remote telemetry. Optional local Analytics records bounded operational metadata only in `data/analytics.jsonl`; it does not store prompts or tool outputs. Runtime settings, API keys, session histories, learned rules, memory, skills, browser profiles, TLS certificates, and workspaces remain local and are excluded from the source release.
- Keep `data/`, `workspace/`, `narzedzia/`, `.env`, logs, backups, and browser profiles out of Git. Profile backup archives exclude secrets and browser profiles, but may still contain private session content despite automatic redaction.
- The selected hosted provider receives the prompts/files you send to it, subject to that provider's terms and privacy policy.
- The updater is opt-in for installation: it can check and show release notes, but applies files only after a user click. Its update whitelist does not include private user-data directories.

## Development checks

From the project directory:

```bash
python -m compileall -q app scripts tests
node --check app/static/nemo_addons.js
python tests/run_feature_pack_audit.py
python tests/repair_regression.py
```

These are project checks—not a complete security audit or cross-platform GUI test. The clean Windows ZIP installation and launcher path described above **were verified on physical Windows hardware**.

## License and credits

Anonymous Agent is licensed under **GNU GPL-3.0-or-later**. Portions of Nemo's built-in `app/core/` runtime are adapted from **nanoMuse 1.0.9** (**GNU GPL-3.0-or-later**); nanoMuse is no longer an active dependency. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE) for the project license and historical attribution. Nemo is an independent project and is not endorsed by nanoMuse.

## Support the Project

[![Ko-fi — International / Cards / Apple Pay](https://img.shields.io/badge/Ko--fi-International%20%2F%20Cards%20%2F%20Apple%20Pay-ff5e5b?logo=ko-fi&logoColor=white)](https://ko-fi.com/perczi96)
[![BuyCoffee.to — Poland / BLIK](https://img.shields.io/badge/BuyCoffee.to-Poland%20%2F%20BLIK-ff813f)](https://buycoffee.to/perczi96)

The code is, and always will be, free and open source under **GPL-3.0**. If you need custom skills, workflows, or a configuration tailored to your needs, feel free to reach out via GitHub.
