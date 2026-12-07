# Changelog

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
