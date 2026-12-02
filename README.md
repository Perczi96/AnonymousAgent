# Anonymous Agent — Nemo

<!-- Demo GIF/video can be added here later. -->

**Release: v1.1.0**

**Nemo is a local-first, tool-using AI agent that can work through a Chromium browser and a lightweight web UI.** You choose the model, provider, tools, and how much autonomy to grant. It is an indie project built to stay practical on modest machines—not a cloud service and not a bundled LLM.

[Polski README](README_PL.md) · **GPL-3.0-or-later**

> Nemo's lightweight footprint refers to the agent runtime and UI. Browser memory and model/provider requirements vary; local inference can require substantially more resources.

## What makes Nemo different?

| Feature | What it does |
|---|---|
| **Unrestricted runtime** | The app does not add its own content moderation layer or hidden prompt blocklist. Choose hosted, paid, free, local, or uncensored models. The selected model/provider may still enforce its own policies. |
| **Your prompt, your role** | Set a custom system prompt, enable/disable it, and reinject it every configurable number of user turns to reduce role drift in longer sessions. |
| **Browser CDP Pro** | Browser automation through Chrome DevTools Protocol—no Playwright dependency. DOM-aware actions, forms, dynamic pages, iframe/Shadow DOM support, and browser verification tools. |
| **Browser picker** | On startup, select from detected Chromium-family browsers; one detected browser is selected automatically. Nemo uses an isolated `data/chrome-agent-profile` profile. |
| **Plan First** | Ask Nemo to draft a plan, review/edit/approve it, then follow a live checklist as work progresses. |
| **Vision & attachments** | Attach files and images, preview supported image attachments, and inspect Vision analysis in a collapsible view. |
| **Workspace downloads** | Download generated files from the local workspace through the UI. |
| **Branch conversations** | Explore an alternate conversation path without losing the original thread. |
| **Lazy MCP & context controls** | Load MCP tools on demand and reduce tool/context overhead; token-aware context compression helps longer sessions. |
| **Human-in-the-Loop** | Use **Take Control** to pause for manual login, MFA, or browser actions; **Return Control** resumes the agent. |
| **Live split-screen preview** | See the browser viewport beside the chat while the agent works. |
| **Mobile PWA** | Responsive UI from a phone over intentionally enabled LAN access. HTTPS and optional PIN protection are available through network settings. |
| **Provider fallback** | Configure backup provider profiles/models and an automatic fallback chain for eligible errors. |
| **Self-healing** | Bounded retry/repair behavior for common tool errors, with feedback and loop detection. |
| **Context compression & memory** | Compress conversation context when needed while retaining archived session history; local session/memory features and reusable presets/skills. |
| **One-click launch & updater** | Windows/Linux launch scripts set up the Python environment. Opt-in GitHub Releases updater uses a file whitelist and leaves private user directories out of scope. |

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

## Browser automation

Nemo communicates with a Chromium-family browser using CDP on its local debugging interface. It starts the browser with a dedicated user-data directory under `data/`; this separates agent automation from your everyday browser profile. Do not expose the CDP port to untrusted networks. Browser automation is powerful: review actions and tool results, especially when using full-access mode.

## Privacy and security

- Runtime settings and API keys, session histories, memory, skills, browser profile, TLS certificates, and workspaces are local and are not part of the source release.
- Keep `data/`, `workspace/`, `narzedzia/`, `.env`, logs, backups, and browser profiles out of GitHub.
- LAN access is off by default. Enable it only when needed; use the PIN option and understand that other devices on that network can reach the app.
- The updater is opt-in for installation: it can check and show release notes, but applies files only after a user click. Its update whitelist does not include user-data directories.
- The app's unrestricted mode does not override provider/model restrictions or grant permission to perform unsafe or unauthorized actions.

## Development checks

From the project directory:

```bash
python -m compileall -q app scripts tests
node --check app/static/nemo_addons.js
python tests/run_feature_pack_audit.py
python tests/repair_regression.py
```

These are project checks—not a complete security audit or cross-platform GUI test. Windows launcher/UI behavior has not been certified on physical Windows hardware.

## License and attribution

Anonymous Agent is licensed **GNU GPL-3.0-or-later**. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE) for license and attribution details. Nemo directly depends on **nanoMuse** (`nanomuse==1.0.9`) for its agent runtime, message/schema types, tools, LLM integration, Sentinel policy and related components. The installed nanoMuse package metadata identifies its license as **GPL-3.0-or-later**. `app/unrestricted.py` is an active compatibility/runtime patch imported by the server; it is included as source code and is not a private configuration file. This project is independent and is not endorsed by nanoMuse.
