# Changelog

## v1.4.1 (2026-12-22)

- **Installation (`requirements.txt`):** replaced the unavailable PyPI pin `nanomuse==1.0.9` with the PEP 508 direct GitHub tag archive reference `nanomuse @ https://github.com/nano-muse/nanoMuse/archive/refs/tags/v1.0.9.tar.gz`. Clean installation works without Git being installed, including from the ZIP source package.
- **Browser accessibility (`browser_read_light.py`, `browser_cdp.py`):** safely skip internal User-Agent Shadow DOM nodes, preventing CDP `-32000` crashes, and support date/time accessibility roles including `inputtime`.
- **Annotated screenshots, tabs and documents (`browser_cdp.py`, `browser_bidi.py`, `self_healing.py`):** deduplicate annotation badges, apply viewport filtering with `full_page=False`, keep typed text unobscured, use an explicit stable `tab_index` in `browser_open_tab` without prematurely opening `about:blank`, and persist the `unsupported_file_type` category in `document_read`.
- **Nuclei (`app/tools/nuclei_tool.py`):** filter `list_templates(tags=...)` against actual template tags and explicitly report execution failures (`exit_code != 0` → `execution_error: true`), preserving the beginning of `stderr` instead of misleadingly reporting zero findings.

## [1.4.0] - 2026-12-22

- **Local automations:** added a local automation store, REST-only scheduler/runner endpoints, and a dedicated UI panel. Automations are managed through the application API rather than exposed as direct LLM tools.
- **Browser Recipes:** added declarative, reusable browser procedures for the CDP and native WebDriver BiDi engines, using the active browser context rather than a separate HTTP page fetch.
- **Virtual Desktop (X11/Xvfb):** added an isolated virtual display with screen capture, OCR inspection, pointer/keyboard control, idle timeout cleanup, and LAN PIN protection for remote access.
- **Nuclei security scanner:** added opt-in integration with argument-based process execution (no shell), binary discovery, template/path validation, report handling, and persisted settings.
- **Live Preview and Remote Takeover:** added CDP/BiDi WebSocket preview streaming, preview-tab isolation, X11 window placement beneath Nemo without stealing focus, and mobile remote browser control protected by the LAN PIN.
- **Browser CDP/BiDi security and reliability:** hardened accessibility-node IDs (including `eN` identifiers), safe element re-identification after SPA re-renders, stale-ID rejection, and `browser_eval_js` restrictions for cookies, `localStorage`, and `sessionStorage`; added secret redaction for JavaScript results, persistent error categories, navigation-loop protection in Self-Healing, and bounded page-reading budgets.
- **Reasoning and context:** added the Reasoning Loop Guard for repeated generated blocks, semantic context compaction, preservation of tool-call/result pairs, and lower-overhead session persistence.
- **Execution security and Unicode:** improved process-group termination, closed child-process stdin, bounded process output, symlink-escape protection for Subagent staging, removed `shell=True` from the Windows command execution path, and repaired malformed UTF-16 surrogate sequences.
- **UI/UX and Linux launch:** added the command palette, spatial layout support, the Thoughts panel, the Nemo mask logo, composer and preview refinements, and the `start_nemo_desktop.sh` Linux desktop launcher.
- **Learning, session search, and NVIDIA NIM:** hardened learning analysis and enforcement, improved session-search regressions, and strengthened NVIDIA NIM request/error handling.

## v1.3.0 (2026-12-08)

- **Redesigned local UI:** unified graphite/navy dark palette using local CSS/SVG only; grouped `Środowisko` topbar popover; collapsible, grouped thinking/tool timeline; simplified Composer Dock with dynamic `Wyślij ↔ Zatrzymaj` action; and full-size browser Split-Screen preview, including mobile layouts.
- **Isolated Subagents and staging Diff Gate (`subagent_run`, 35 tools):** three explicit permission profiles (`readonly`, `research`, `staging_files`), recursion depth limited to 1, configurable concurrency `1–4` (default `2`) and step budget `3–20`, optional separate subagent model, and a `burned → returned tokens` context-savings metric. File-writing work happens in an isolated copy with SHA-256 snapshots, unified diffs, conflict detection (`HTTP 409`), and one-click review/apply/reject actions (`Podgląd różnic`, `Zastosuj zmiany`, `Odrzuć`). Added `Przeglądarka | Subagenci` tabs in the right panel and Settings configuration.
- **Network Tap (`mode="network"` in `browser_read_page`, CDP and BiDi):** two-stage, bounded JSON XHR/Fetch response inspection backed by a lightweight ring buffer (maximum 25 entries per tab), automatic token/Cookie/Authorization/JWT redaction, and explicit `[UNTRUSTED WEB CONTENT]` boundaries. No additional tool was added.
- **Local analytics and agent performance (`app/analytics.py`):** privacy-bounded metadata telemetry in `data/analytics.jsonl` (no prompts or tool outputs), `Czat | Analityka` switch, KPI summaries, CSS/SVG charts and tables for `24h`, `7d`, and `30d`; the browser preview remains available in Analytics, protected by the LAN PIN.
- **Auditable learning — `Wnioski i zasady` (`app/learning.py`):** user-triggered analysis of recent sessions, an evidence-backed proposal queue with `Zatwierdź` / `Edytuj` / `Odrzuć`, safeguards against changing the system prompt or security foundations, reversible active rules with `Wł/Wył`, and preserved KV-Cache prefix stability. Descriptive proposal fields are required to be Polish.
- **Manual context compression and summary preview:** separated automatic compression from deliberate `Skompresuj teraz` (`manual=True`), fixed the `HTTP 422` and `_recent_cut()` indexing failures, clarified history-reduction versus fixed context cost, and added a preview of the latest compression summary in the context popover.

## v1.2.0 (2026-12-07)

- **Natywny WebDriver BiDi dla Tor Browsera i Firefoksa:** obok domyślnego CDP dostępny jest bezpośredni transport W3C WebDriver BiDi — bez Playwrighta, Selenium i `geckodriver`. Quickstart opisuje klonowanie `profile.default` do `data/tor-agent-profile/`; BiDi nie wymusza viewportu (`setViewport`), obsługuje nawigację `.onion` i utrzymuje osobny kontekst przeglądarki roboczej względem okna UI `--app=`. `browser_type` odzyskuje jednoznaczne elementy po re-renderze SPA na podstawie historii do pięciu fingerprintów i nie używa globalnego `Backspace`.
- **Tryb okna aplikacji i PWA:** domyślny `ui_window_mode="app"` uruchamia interfejs w oknie `--app=`; w Ustawieniach można wybrać zwykłą kartę (`tab`), a launchery przyjmują `--app-mode` i `--tab-mode`. Baner `🖐 Przejmij kontrolę` pozwala otworzyć kartę przeglądarki roboczej (`🪟 Otwórz kartę przeglądarki`). Poprawiono rozpoznawanie portów `8765`/`8766` w `runtime.json`; PWA ma manifest, ikony PNG 192/512/180 i obsługę `beforeinstallprompt`.
- **Lekki odczyt Browser CDP Pro:** istniejące `browser_read_page` obsługuje tryby `outline`, `ax`, `scope` i `diff` bez dodawania narzędzi do rejestru; na badanych stronach zmniejsza zużycie tokenów o 56–98%. Treść strony jest wyraźnie oznaczana jako `[UNTRUSTED WEB CONTENT]`; dodano odzyskiwanie po `Target crashed` i błędach WebSocket.
- **Wielowarstwowy `web_search`:** opcjonalne API Tavily, Brave Search i SearXNG; następnie pojedyncze silniki DDGS (bez `auto` i bez `wt.wikipedia.org`); niezależny HTTP fallback przez Bing RSS i Seznam HTML z rozpakowaniem przekierowań oraz filtrem reklam.
- **Streaming i długie pliki:** usunięto sztywną „ścianę 120 s” przez `asyncio.wait(FIRST_COMPLETED)`, obserwatora SSE i równoległe `web_search`/`web_fetch`; limit ciszy streamu wynosi do 240 s. `max_tokens` może być dynamicznie zwiększany po `finish_reason="length"`. `NemoFiles` zapewnia bezpieczne `append`, licznik linii i instrukcję dzielenia dużych plików na części. Dodano Auto-Continue Guard oraz precyzyjne kategorie Self-Healing (`search_backends_unavailable`, `stale_element`, `truncated_tool_call`, brak narzędzi schowka). Rejestr zachowuje stały prefiks KV-Cache — 34 narzędzia.
- **Workspace, załączniki, Plan i UI:** nowe foldery sesji mają format `YYYY-MM-DD_HH-MM-SS`, przy zachowaniu wstecznej kompatybilności ze starszymi sesjami i `Branch`. Oryginalne załączniki są kopiowane do `uploads/`; `workspaceFileRefs()` rozszerza wykrywanie przycisków `⬇ Pobierz`. Naprawiono trwałość dolnego przełącznika `🧠 Myślenie`, automatyczne domykanie planów ad-hoc i usunięto zdublowane `Plan: Plan`.

## v1.1.0 (2026-12-02)

- **Vision i załączniki:** obsługa załączników i miniaturek, zwijana analiza Vision oraz wygodniejsze przekazywanie plików do rozmowy.
- **Pliki workspace:** możliwość pobierania plików roboczych z poziomu interfejsu.
- **Branch:** rozgałęzianie rozmów, aby bezpiecznie eksplorować alternatywne kierunki pracy.
- **Lazy MCP i kontekst:** ładowanie narzędzi MCP na żądanie, ograniczenie zbędnych opisów narzędzi oraz usprawniona kompresja tokenowa kontekstu.
- **Interfejs:** kompaktowy dolny pasek z `Plan`, `Tryb dokładny` i `Myślenie`, uporządkowany topbar oraz szybki przełącznik modeli z cache list modeli.
- **Stabilność:** LRU sesji w RAM, globalny budżet narzędzi, kontrola pętli oraz rozdzielenie 60-sekundowego timeoutu ciszy streamu od całkowitego Timeout LLM.
- **Bezpieczeństwo:** maskowanie sekretów API/MCP, ochrona dostępu LAN kodem PIN opartym na PBKDF2 i rate-limicie oraz dodatkowe poprawki bezpieczeństwa.
- **Uruchamianie:** poprawki launcherów i obsługi środowiska lokalnego.
