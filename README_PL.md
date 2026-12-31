[English README](README.md) · [Licencja](LICENSE) · [Atrybucja](NOTICE)

![Baner Anonymous Agent](assets/banner.png)

# Anonymous Agent — Nemo

**Wersja: 1.5.2**

Nemo to lokalny agent AI z lekkim interfejsem webowym i automatyzacją przeglądarki przez Chromium CDP lub natywny W3C WebDriver BiDi dla Firefoksa/Tor Browsera. Sam wybierasz model, dostawcę, narzędzia i poziom autonomii. Aplikacja działa na Twoim komputerze; sam model może być lokalny albo zdalny — zależnie od konfiguracji.

Nazwa **„Anonymous” domyślnie oznacza lokalne działanie aplikacji, brak zdalnej telemetrii oraz kontrolę użytkownika nad kluczami i danymi** — nie anonimowość sieciową. Opcjonalny tryb **Tor Browser (BiDi)** kieruje przez sieć Tor wyłącznie ruch przeglądarki (w tym `.onion`). Zapytania do zewnętrznych API modeli AI nadal wychodzą bezpośrednio przez zwykłe łącze użytkownika; dla prywatności także na poziomie inferencji użyj modelu lokalnego, np. Ollama.

Nemo jest niezależnym projektem, a nie usługą chmurową ani paczką z dołączonym LLM. „Lekki” oznacza niewielki narzut samego agenta i interfejsu. Zużycie RAM przez przeglądarkę i model zależy od zadania; lokalne uruchamianie LLM może wymagać znacznie mocniejszego sprzętu.

## Co wyróżnia Nemo?

Wersja 1.5.2 rozwija mobilny interfejs o bezpieczniejszy zapis i odzyskiwanie lokalnych plików JSON, weryfikowany backup/podgląd/przywracanie profilu, spójne oznaczanie niezaufanych treści, kreator pierwszego uruchomienia PL/EN, utwardzony test połączenia i tool-callingu providerów oraz CI Linux + Windows z 12 offline’owymi Golden Tasks. Drobne poprawki UI/i18n wydano jako r53. Backup profilu może nadal zawierać prywatne treści sesji mimo redakcji sekretów. Najważniejsze zmiany: filtr domen `Dostęp do stron` (`site_filter`), opt-in cookies/storage bez zapisu na dysk i wycieku przez SSE, sandbox `bubblewrap` z `--info-fd`, centralna redakcja w `redaction.py`, utwardzony updater/Nuclei/Virtual Desktop/obsługa ZIP bomb i limity `MAX_LOG_BYTES`; `GZipSSEBypassMiddleware`, `sessions_index.json`, RAM-owy `/context`, inkrementalne Myśli i skrypty UI z defer; rzeczywisty `Cache Hit Rate (%)`, mądrzejsi Subagenci oraz pełne PL/EN (1039/1039 kluczy). Rejestr zachowuje **36 bazowych narzędzi + 3 narzędzia opt-in** (w tym clipboard). Czysty start Windows z ZIP + Python 3.12 + `Start_Nemo_Windows.bat`, fallbackiem bez bwrap i Chrome CDP zweryfikowano na fizycznym sprzęcie.

| Funkcja | Co robi |
|---|---|
| **Zero built-in agent censorship (BYO model)** | Nemo nie dokłada własnej warstwy moderacji treści ani ogólnej blocklisty narzędzi. Nadal obowiązują jawne wpisy `deny_tools`/reguły polityki i skonfigurowane uprawnienia. Wybrany model/provider może stosować własne zasady treści i użycia narzędzi. |
| **Twój prompt i rola** | Własny system prompt, możliwość jego wyłączenia oraz ponowne wstrzykiwanie co określoną liczbę tur użytkownika, aby ograniczać odpływanie od roli w długich zadaniach. |
| **CDP + natywny WebDriver BiDi** | CDP pozostaje domyślnym silnikiem Chromium. Firefox i Tor Browser obsługują natywny W3C WebDriver BiDi bez Playwrighta, Selenium i `geckodriver`; Quickstart klonuje profil Tor `profile.default` do `data/tor-agent-profile/`. BiDi nie wymusza zmiany viewportu i obsługuje `.onion`. |
| **Network Tap (`browser_read_page`, `mode="network"`)** | Odczyt ograniczonych odpowiedzi JSON XHR/Fetch przez CDP lub BiDi, z buforem do 25 wpisów na kartę, redakcją sekretów i oznaczeniem niezaufanej treści. Bez dodawania nowego narzędzia. |
| **Izolowani Subagenci + Diff Gate** | Delegowanie przez `subagent_run` z profilami `readonly`, `research` i `staging_files`. Zmiany plików powstają w odizolowanej kopii, są pokazywane jako diff z migawką SHA-256 i trafiają do workspace dopiero po zatwierdzeniu. |
| **Lokalna Analityka** | Podsumowania wydajności, KPI, wykresy i tabele dla 24 godzin, 7 lub 30 dni. Zapisywane są wyłącznie metadane — bez promptów i wyników narzędzi. |
| **Audytowalne Wnioski i zasady** | Analiza sesji na żądanie, dowody przy każdej propozycji oraz jawne zatwierdzanie, edycja lub odrzucanie odwracalnych zasad. Nic nie aktywuje się samodzielnie. |
| **Persistent Skills v2 — trwałe Skille** | Aktywne skille są zapisane w sesji i weryfikowane SHA-256; można łączyć wiele skilli, używać `/skill off`, walidować YAML frontmatter i edytować opis oraz pełny YAML w Ustawieniach. Aktywne skille są widoczne jako usuwalne chipy, a autocomplete `/` otwiera się nad kompozytorem. |
| **Rzetelny research `/deep-research`** | Backendowy Task Ledger, kumulatywna bramka jakości źródeł, deduplikacja URL-i Subagentów, trwałość stanu przez kompresję i Branch oraz stopka audytu researchu w Śladzie. |
| **Instrukcja** | Osobna zakładka Instrukcja i jawna hierarchia: system/bezpieczeństwo, bieżąca instrukcja użytkownika, aktywny Skill, zatwierdzone zasady. Starsze sesje i ustawienia pozostają kompatybilne. |
| **Bezpieczeństwo HTTP, WebSocket i LAN** | Walidacja Host dla wszystkich tras API, kontrola Origin/Referer i Fetch Metadata przeciw CSRF/CSWSH, blokada zdalnego API bez PIN-u i ograniczenie zdalnej zmiany PIN-u. |
| **Lekki odczyt Browser CDP Pro** | Istniejące `browser_read_page` obsługuje tryby `outline`, `ax`, `scope` i `diff`; na badanych stronach zużywa 56–98% mniej tokenów i oznacza treść WWW jako niezaufaną. |
| **Wielowarstwowy web_search** | Opcjonalne API Tavily, Brave Search lub SearXNG, pojedyncze silniki DDGS, a następnie niezależne fallbacki Bing RSS i Seznam HTML. |
| **Okno aplikacji + pełne PWA** | Domyślne okno UI `--app=`, przełącznik zwykłej karty w Ustawieniach, instalowalne zasoby PWA i przywoływanie karty przeglądarki roboczej podczas przejęcia kontroli. |
| **Split-Screen i Take Control** | Podgląd viewportu obok czatu. Możesz zatrzymać agenta, ręcznie zalogować się, przejść MFA lub wykonać czynność w przeglądarce, a potem oddać mu kontrolę. |
| **Vision i załączniki** | Załączanie plików i obrazów, podgląd obsługiwanych załączników oraz zwijana analiza obrazu. |
| **Pobieranie plików z workspace** | Pobieranie wygenerowanych plików roboczych bezpośrednio z interfejsu. |
| **Branch — rozgałęzianie rozmów** | Tworzenie alternatywnej ścieżki rozmowy bez utraty oryginalnego wątku. |
| **Lazy MCP** | Odkrywanie i ładowanie narzędzi MCP na żądanie przez lekki manifest; pola przypominające dane uwierzytelniające są maskowane w przepływach ustawień/interfejsu. |
| **Kompresja kontekstu sterowana tokenami** | Uruchamianie kompresji na podstawie budżetów tokenów, aby ograniczać niepotrzebny wzrost promptu w długich sesjach. |
| **Self-Healing** | Ograniczone ponawianie i naprawa z detekcją cykli oraz budżetem wywołań narzędzi na zadanie. |
| **Sesje LRU w RAM** | Ograniczony cache aktywnych obiektów sesji w pamięci; historia sesji jest przechowywana osobno. |
| **Mobile PWA i LAN HTTPS** | Responsywny interfejs na telefonie przez świadomie włączony dostęp LAN. Obsługiwany jest HTTPS i opcjonalny PIN oparty na PBKDF2-HMAC-SHA256 z limitem prób logowania. |
| **Długie zadania i pliki** | Streaming z obserwatorem SSE, zabezpieczenie automatycznej kontynuacji, kontekstowe naprawianie błędów i dzielenie dużych plików na części. |
| **Czytelne foldery sesji** | Nowe foldery sesji używają formatu `YYYY-MM-DD_HH-MM-SS`; starsze sesje i historia Branch pozostają kompatybilne. |
| **Fallback providerów i updater** | Profile zapasowych dostawców oraz opcjonalny updater GitHub Releases z whitelistą plików. |
| **Lokalne automatyzacje** | Zarządzanie lokalnymi harmonogramami i uruchomieniami przez REST-only store/scheduler/runner oraz osobny panel Automatyzacje; nie są rejestrowane jako bezpośrednie narzędzia LLM. |
| **Browser Recipes (CDP/BiDi)** | Zapisywanie i uruchamianie deklaratywnych procedur w aktywnym kontekście Chromium CDP lub Firefox/Tor WebDriver BiDi. |
| **Virtual Desktop (X11/Xvfb)** | Izolowany pulpit wirtualny z przechwytywaniem ekranu, OCR, sterowaniem myszą/klawiaturą, timeoutem bezczynności i ochroną zdalnego dostępu PIN-em LAN. |
| **Skaner bezpieczeństwa Nuclei** | Opcjonalna integracja z bezpiecznym uruchamianiem argumentowym, walidacją binarki i szablonów, raportami oraz trwałymi ustawieniami. |
| **Live Preview i Remote Takeover** | Streaming podglądu CDP/BiDi przez WebSocket, izolacja kart, brak kradzieży fokusu na X11 i zdalne sterowanie przeglądarką z telefonu chronione PIN-em LAN. |
| **Wzmocnione bezpieczeństwo przeglądarki** | Ochrona identyfikatorów AX i odzyskiwania elementów po re-renderze SPA, odrzucanie nieaktualnych ID, ograniczenie dostępu JS do magazynów przeglądarki, redakcja sekretów i ochrona przed pętlami nawigacji. |
| **Zabezpieczenia rozumowania i wykonania** | Wykrywanie powtarzanego tekstu rozumowania, semantyczna kompresja kontekstu, zachowanie par tool call/result, limity wyjścia procesów potomnych i ochrona stagingu Subagentów przed symlink escape. |
| **Paleta poleceń i układ przestrzenny** | Paleta poleceń, układ przestrzenny, panel Myśli, dopracowany kompozytor i logo maski Nemo. |
| **Launcher Linux Desktop** | Uruchamianie lokalnego serwera i dedykowanego okna Chromium przez `start_nemo_desktop.sh`. |

## Instrukcje i Skille

Nemo ma niezależną zakładkę **Instrukcja**. Hierarchia instrukcji jest jawna: **System/Bezpieczeństwo → bieżąca instrukcja użytkownika → aktywny Skill → zatwierdzone zasady**. Skille można trwale aktywować dla sesji, łączyć, edytować wraz z YAML frontmatter i przekazywać Subagentom z filtrowanymi zasadami.

## Architektura i granica atrybucji

Nemo zawiera własny, minimalny rdzeń runtime w `app/core/` (typy wiadomości i schematów, modele ustawień, klient LLM OpenAI-compatible, podstawowe narzędzia, politykę/audyt Sentinel, szyfrowany vault oraz dostawców wyszukiwania). Część `app/core/` została zaadaptowana z nanoMuse 1.0.9 (GNU GPL-3.0-or-later) — historyczną atrybucję znajdziesz w [`NOTICE`](NOTICE). Nemo nie pobiera ani nie importuje nanoMuse przy instalacji ani w runtime. Poza `app/core/` projekt rozwija własną warstwę aplikacyjną, przeglądarkową, orkiestracyjną, kontekstową, załączników, bezpieczeństwa i UI, w tym:

- lekki silnik przeglądarki CDP w `app/tools/browser_cdp.py`, z obsługą iframe, oraz natywny WebDriver BiDi dla Firefoksa/Tor Browsera w `app/tools/browser_bidi.py`;
- podgląd Split-Screen oraz przepływ Take Control / Return Control;
- Lazy MCP, kompaktowy manifest narzędzi i maskowanie sekretów;
- kompresję kontekstu sterowaną budżetem tokenów i orkiestrację sesji;
- pipeline Vision/załączników i pobieranie plików z workspace;
- rozgałęzianie rozmów (`Branch`);
- Self-Healing z detekcją cykli i budżetem narzędzi na zadanie;
- cache sesji LRU w pamięci RAM;
- LAN HTTPS, opcjonalne uwierzytelnianie PIN-em PBKDF2-HMAC-SHA256 z rate-limitem oraz mobilny interfejs/PWA.

`app/unrestricted.py` to niewielki, przejrzysty moduł (około 35 linii), który zmienia domyślne działanie wbudowanej polityki Sentinel: zamiast automatycznych blokad wynikających z ostrzeżeń/taint domyślnie dopuszcza wywołania. Nadal respektuje jawne wpisy `deny_tools` i pasujące reguły polityki, w tym reguły jawnie odmawiające dostępu. Plik można przeaudytować w kilkanaście sekund; sprawdź go przed przyznaniem agentowi szerokich uprawnień.

## Szybki start

### Windows 10/11
1. Pobierz ZIP repozytorium i rozpakuj.
2. Zainstaluj Python **3.11+** (np. `winget install Python.Python.3.12`).
3. Uruchom `Start_Nemo_Windows.bat` dwuklikiem.

Czysty start Windows z ZIP, Pythonem 3.12, launcherem BAT, fallbackiem bez bwrap i Chrome CDP został zweryfikowany na fizycznym sprzęcie Windows.

### Linux (w tym Linux Mint)
1. Rozpakuj repozytorium.
2. Zainstaluj Python 3.11+ i venv. Na Debian/Ubuntu/Mint: `sudo apt install python3 python3-venv`; starsze wydania mogą potrzebować nowszego Pythona.
3. Uruchom `./start_nemo_linux.sh` (lub `./start_nemo_desktop.sh`, aby otworzyć dedykowane okno Nemo na Linuksie).

Launchery utworzą `.venv`, zainstalują wymagania i uruchomią aplikację. Domyślnie UI otwiera się w osobnym oknie `--app=`; zwykłą kartę wybierzesz w Ustawieniach lub flagą `--tab-mode` (`--app-mode` wymusza okno aplikacji). Przy pierwszym uruchomieniu skonfiguruj dostawcę/model w Ustawieniach.

### Firefox / Tor Browser (opcjonalny tryb BiDi)

Nemo może automatyzować Firefoksa lub Tor Browser przez natywny W3C WebDriver BiDi. W Quickstart wskaż instalację Tor Browsera i sklonuj `TorBrowser/Data/Browser/profile.default` do osobnego profilu roboczego Nemo: `data/tor-agent-profile/`. BiDi nie wymusza wymiarów viewportu Tor Browsera; okno przeglądarki musi pozostać widoczne i aktywne. Ruch przeglądarki (również `.onion`) przechodzi przez Tor, ale żądania do zewnętrznych API modeli — nie.

## Modele i providerzy

Nemo korzysta z interfejsów zgodnych z OpenAI. W Ustawieniach podajesz kompatybilny endpoint, klucz (jeśli wymagany) i model. Możesz korzystać z usług zewnętrznych lub lokalnych serwerów, np. Ollama/LM Studio. Dostępność, możliwości, ceny i polityki bezpieczeństwa zależą od wybranego dostawcy/modelu.

## Automatyzacja przeglądarki i bezpieczeństwo

Nemo używa lokalnego CDP dla Chromium oraz natywnego W3C WebDriver BiDi dla Firefoksa/Tor Browsera; każda przeglądarka ma osobny profil roboczy w data/, oddzielony od codziennego profilu. **Nie wystawiaj interfejsów sterowania CDP ani BiDi do niezaufanych sieci.** Filtr domen `Dostęp do stron` (`site_filter`) kontroluje nawigację i akcje agenta, ale **nie jest firewallem sieciowym**: nie filtruje niezależnych żądań subresource, XHR, WebSocket ani osobnych ramek iframe. Strony zewnętrzne mogą zawierać prompt injection próbujący manipulować agentem mającym dostęp do przeglądarki lub narzędzi. Kontroluj działania i wyniki, szczególnie w trybie full-access, który może czytać i modyfikować pliki oraz uruchamiać polecenia w granicach uprawnień procesu.

Dostęp LAN jest domyślnie wyłączony. Włączaj go tylko wtedy, gdy jest potrzebny, preferuj HTTPS i rozważ ustawienie PIN-u. HTTPS i PIN ograniczają ryzyko, ale nie czynią niezaufanej sieci bezpieczną. Opcjonalny tryb Tor Browser (BiDi) kieruje przez Tor wyłącznie ruch przeglądarki. Żądania do hostowanych providerów modeli nadal korzystają ze zwykłego łącza; jeśli inferencja również ma pozostać lokalna, użyj np. Ollama.

## Prywatność

- Aplikacja nie wysyła zdalnej telemetrii. Opcjonalna lokalna Analityka zapisuje w `data/analytics.jsonl` wyłącznie ograniczone metadane działania — bez promptów i wyników narzędzi. Ustawienia runtime, klucze API, historie sesji, zatwierdzone zasady, pamięć, skille, profile przeglądarek, certyfikaty TLS i workspace pozostają lokalne i nie wchodzą w skład publicznego eksportu źródeł.
- Nie publikuj `data/`, `workspace/`, `narzedzia/`, `.env`, logów, backupów ani profili przeglądarki. Archiwum backupu profilu wyklucza sekrety i profile przeglądarek, ale mimo automatycznej redakcji może nadal zawierać prywatne treści sesji.
- Wybrany zewnętrzny provider otrzymuje prompty i pliki, które do niego wysyłasz; obowiązują jego warunki i polityka prywatności.
- Updater może sprawdzać aktualizacje i pokazywać changelog, ale instalacja wymaga kliknięcia. Whitelist aktualizacji nie obejmuje katalogów prywatnych danych.

## Kontrole developerskie

W katalogu projektu:

```bash
python -m compileall -q app scripts tests
node --check app/static/nemo_addons.js
python tests/run_feature_pack_audit.py
python tests/repair_regression.py
```

To testy projektu, a nie pełny audyt bezpieczeństwa czy certyfikacja GUI na wszystkich systemach. Czysta instalacja ZIP i ścieżka launchera Windows opisana wyżej **zostały zweryfikowane na fizycznym sprzęcie Windows**.

## Licencja i podziękowania

Anonymous Agent jest udostępniany na licencji **GNU GPL-3.0-or-later**. Część wbudowanego rdzenia `app/core/` została zaadaptowana z **nanoMuse 1.0.9** (**GNU GPL-3.0-or-later**); nanoMuse nie jest już aktywną zależnością. Szczegóły licencji projektu i historycznej atrybucji znajdują się w plikach [`LICENSE`](LICENSE) i [`NOTICE`](NOTICE). Nemo jest niezależnym projektem i nie jest sponsorowany ani rekomendowany przez nanoMuse.

## Wsparcie projektu

[![BuyCoffee.to — Polska / BLIK](https://img.shields.io/badge/BuyCoffee.to-Polska%20%2F%20BLIK-ff813f)](https://buycoffee.to/perczi96)
[![Ko-fi — płatności międzynarodowe / karty / Apple Pay](https://img.shields.io/badge/Ko--fi-Mi%C4%99dzynarodowo%20%2F%20karty%20%2F%20Apple%20Pay-ff5e5b?logo=ko-fi&logoColor=white)](https://ko-fi.com/perczi96)

Kod jest i zawsze będzie darmowy oraz otwarty na licencji **GPL-3.0**. Jeśli potrzebujesz dedykowanych skilli, workflow lub pomocy we wdrożeniu i konfiguracji, skontaktuj się ze mną przez GitHub.
