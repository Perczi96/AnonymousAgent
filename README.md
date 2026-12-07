[Polski README](README_PL.md) · [License](LICENSE) · [Attribution](NOTICE)

<p align="center">
  <img src="assets/banner.png" alt="Anonymous Agent — Nemo" width="100%">
</p>

# Anonymous Agent — Nemo

**Version: 1.1.0**

Nemo is a local-first, tool-using AI agent that works through a Chromium-family browser and a lightweight web UI. You choose the model, provider, tools, and level of autonomy. The application runs on your machine; the selected model may be remote or local, depending on your configuration.

Here, **“Anonymous” means local operation, no built-in telemetry, and user control over credentials and data**—not network anonymity. Nemo does not replace a VPN or Tor and does not hide your network traffic from an external model provider.

Nemo is an independent project, not a cloud service and not a bundled LLM. Its lightweight footprint refers to the agent runtime and UI; browser memory and model/provider requirements vary, and local inference can require substantially more resources.

## What makes Nemo different?

| Feature | What it does |
|---|---|
| **Zero built-in agent censorship (BYO model)** | Nemo adds no content-moderation layer or blanket tool blocklist of its own. Explicit `deny_tools`/policy rules and configured access controls still apply. Your chosen model/provider may enforce its own content and tool-use policies. |
| **Your prompt, your role** | Set a custom system prompt, enable/disable it, and reinject it every configurable number of user turns to reduce role drift in longer sessions. |
| **Browser CDP engine** | Browser automation through Chrome DevTools Protocol, with DOM-aware actions, forms, dynamic pages, iframe/Shadow DOM support, and browser verification tools. |
| **Split-Screen & Take Control** | Inspect the live browser viewport beside chat. Pause the agent for manual login, MFA, or browser actions, then return control to Nemo. |
| **Vision & attachments** | Attach files and images, preview supported attachments, and inspect image analysis in a collapsible view. |
| **Workspace downloads** | Download generated files from the local workspace through the UI. |
| **Branch conversations** | Create an alternate conversation path without losing the original thread. |
| **Lazy MCP** | Discover and load MCP tools on demand through a compact manifest; credential-like fields are masked in settings/UI flows. |
| **Token-aware context compression** | Trigger context compression against token budgets to reduce unnecessary prompt growth in longer sessions. |
| **Self-Healing** | Bounded retry/repair behavior with cycle detection and a per-task tool-call budget. |
| **RAM session cache** | Keep a bounded LRU cache of active session objects in memory while session history is persisted separately. |
| **Mobile PWA & LAN HTTPS** | Use the responsive interface from a phone over explicitly enabled LAN access. HTTPS is supported; an optional PIN uses PBKDF2-HMAC-SHA256 and rate-limited login attempts. |
| **Provider fallback & updater** | Configure backup provider profiles and an opt-in GitHub Releases updater with a file whitelist. |

## Architecture and attribution boundary

Nemo uses **nanoMuse** (`nanomuse==1.0.9`) as an upstream runtime dependency for core agent/runtime components, message and schema types, tool integration, LLM connectivity, and Sentinel policy interfaces. Nemo is not just a reskinned nanoMuse UI: the project adds and maintains its own application, browser, orchestration, context, attachment, security, and user-interface layers, including:

- the lightweight CDP browser engine in `app/tools/browser_cdp.py`, including iframe-aware operations;
- the Split-Screen browser preview and Take Control / Return Control workflow;
- Lazy MCP discovery, its compact manifest, and secret masking;
- token-budget-driven context compression and session orchestration;
- the Vision/attachment pipeline and workspace file downloads;
- conversation branching (`Branch`);
- Self-Healing cycle detection and task-wide tool budgets;
- the in-memory LRU session cache;
- LAN HTTPS, optional PBKDF2-HMAC-SHA256 PIN authentication with rate limiting, and the mobile/PWA interface.

`app/unrestricted.py` is a small, auditable (~30-line) runtime patch that replaces nanoMuse Sentinel's automatic evaluation behavior: it allows calls by default instead of applying automatic warning/taint-based blocks, while still honoring explicit `deny_tools` entries and matching policy rules (including explicit deny rules). Review this file before enabling broad tool access.

## Quick start

### Windows 10/11
1. Download the repository ZIP and extract it.
2. Install Python **3.11+** (for example, `winget install Python.Python.3.12`).
3. Double-click `Start_Nemo_Windows.bat`.

### Linux (including Linux Mint)
1. Extract the repository.
2. Install Python 3.11+ and venv support. On Debian/Ubuntu/Mint, start with `sudo apt install python3 python3-venv`; some older releases need a newer Python package.
3. Run `./start_nemo_linux.sh`.

The launchers create a local `.venv`, install requirements, and start the app. Startup may offer a browser choice if more than one supported Chromium browser is detected. The first run requires you to configure a provider/model in Settings.

## Models and providers

Nemo uses OpenAI-compatible provider interfaces. Configure a compatible API endpoint, API key (if required), and model in **Settings**. Providers can be hosted services or local servers such as Ollama/LM Studio. Availability, model capabilities, pricing, and safety behavior are determined by the provider/model you select.

## Browser automation and security considerations

Nemo communicates with Chromium through its local CDP debugging interface and starts the browser with a dedicated profile under `data/`, separate from your everyday browser profile. **Do not expose the CDP port to untrusted networks.** A third-party page can contain prompt-injection content intended to manipulate an agent with browser or tool access. Review actions and tool results, especially when using `full-access`; that mode can read or modify files and run commands within the permissions granted to the process.

LAN access is off by default. Enable it only when needed, prefer HTTPS, and consider enabling the optional PIN. A PIN and HTTPS reduce exposure but do not make an untrusted network safe. “Anonymous” is not a VPN/Tor feature and does not anonymize requests sent to hosted model providers.

## Privacy

- The application has no built-in telemetry/analytics. Runtime settings, API keys, session histories, memory, skills, browser profile, TLS certificates, and workspaces are stored locally and are not part of the source release.
- Keep `data/`, `workspace/`, `narzedzia/`, `.env`, logs, backups, and browser profiles out of Git.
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

These are project checks—not a complete security audit or cross-platform GUI test. The Windows launcher and GUI have **not** been tested on physical Windows hardware.

## License and credits

Anonymous Agent is licensed under **GNU GPL-3.0-or-later**. Nemo directly depends on **nanoMuse** (`nanomuse==1.0.9`), whose installed package metadata identifies its license as **GNU GPL-3.0-or-later**. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE) for the project license and upstream attribution. Nemo is an independent project and is not endorsed by nanoMuse.
