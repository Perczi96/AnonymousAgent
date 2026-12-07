[English README](README.md) · [Licencja](LICENSE) · [Atrybucja](NOTICE)

<p align="center">
  <img src="assets/banner.png" alt="Anonymous Agent — Nemo" width="100%">
</p>

# Anonymous Agent — Nemo

**Wersja: 1.1.0**

Nemo to lokalny agent AI korzystający z narzędzi i przeglądarki Chromium oraz lekkiego interfejsu webowego. Sam wybierasz model, dostawcę, narzędzia i poziom autonomii. Aplikacja działa na Twoim komputerze; sam model może być lokalny albo zdalny — zależnie od konfiguracji.

Nazwa **„Anonymous” oznacza tutaj lokalne działanie aplikacji, brak wbudowanej telemetrii oraz kontrolę użytkownika nad kluczami i danymi** — nie anonimowość sieciową. Nemo nie zastępuje VPN ani sieci Tor i nie ukrywa ruchu sieciowego przed zewnętrznym dostawcą modelu.

Nemo jest niezależnym projektem, a nie usługą chmurową ani paczką z dołączonym LLM. „Lekki” oznacza niewielki narzut samego agenta i interfejsu. Zużycie RAM przez przeglądarkę i model zależy od zadania; lokalne uruchamianie LLM może wymagać znacznie mocniejszego sprzętu.

## Co wyróżnia Nemo?

| Funkcja | Co robi |
|---|---|
| **Brak wbudowanej cenzury po stronie agenta (własny model)** | Nemo nie dokłada własnej warstwy moderacji treści ani ogólnej blocklisty narzędzi. Nadal obowiązują jawne wpisy `deny_tools`/reguły polityki i skonfigurowane uprawnienia. Wybrany model/provider może stosować własne zasady treści i użycia narzędzi. |
| **Twój prompt i rola** | Własny system prompt, możliwość jego wyłączenia oraz ponowne wstrzykiwanie co określoną liczbę tur użytkownika, aby ograniczać odpływanie od roli w długich zadaniach. |
| **Silnik przeglądarki CDP** | Automatyzacja przez Chrome DevTools Protocol: operacje DOM, formularze, strony dynamiczne oraz obsługa iframe/Shadow DOM. |
| **Split-Screen i Take Control** | Podgląd viewportu obok czatu. Możesz zatrzymać agenta, ręcznie zalogować się, przejść MFA lub wykonać czynność w przeglądarce, a potem oddać mu kontrolę. |
| **Vision i załączniki** | Załączanie plików i obrazów, podgląd obsługiwanych załączników oraz zwijana analiza obrazu. |
| **Pobieranie plików z workspace** | Pobieranie wygenerowanych plików roboczych bezpośrednio z interfejsu. |
| **Branch — rozgałęzianie rozmów** | Tworzenie alternatywnej ścieżki rozmowy bez utraty oryginalnego wątku. |
| **Lazy MCP** | Odkrywanie i ładowanie narzędzi MCP na żądanie przez lekki manifest; pola przypominające dane uwierzytelniające są maskowane w przepływach ustawień/interfejsu. |
| **Kompresja kontekstu sterowana tokenami** | Uruchamianie kompresji na podstawie budżetów tokenów, aby ograniczać niepotrzebny wzrost promptu w długich sesjach. |
| **Self-Healing** | Ograniczone ponawianie i naprawa z detekcją cykli oraz budżetem wywołań narzędzi na zadanie. |
| **Sesje LRU w RAM** | Ograniczony cache aktywnych obiektów sesji w pamięci; historia sesji jest przechowywana osobno. |
| **Mobile PWA i LAN HTTPS** | Responsywny interfejs na telefonie przez świadomie włączony dostęp LAN. Obsługiwany jest HTTPS i opcjonalny PIN oparty na PBKDF2-HMAC-SHA256 z limitem prób logowania. |
| **Fallback providerów i updater** | Profile zapasowych dostawców oraz opcjonalny updater GitHub Releases z whitelistą plików. |

## Architektura i granica atrybucji

Nemo wykorzystuje **nanoMuse** (`nanomuse==1.0.9`) jako zależność runtime — m.in. dla podstawowych komponentów agenta, typów wiadomości i schematów, integracji narzędzi, połączeń z LLM oraz interfejsów polityki Sentinel. Nemo nie jest tylko przemalowanym interfejsem nanoMuse: projekt rozwija własną warstwę aplikacyjną, przeglądarkową, orkiestracyjną, kontekstową, załączników, bezpieczeństwa i UI, w tym:

- lekki silnik przeglądarki CDP w `app/tools/browser_cdp.py`, z obsługą iframe;
- podgląd Split-Screen oraz przepływ Take Control / Return Control;
- Lazy MCP, kompaktowy manifest narzędzi i maskowanie sekretów;
- kompresję kontekstu sterowaną budżetem tokenów i orkiestrację sesji;
- pipeline Vision/załączników i pobieranie plików z workspace;
- rozgałęzianie rozmów (`Branch`);
- Self-Healing z detekcją cykli i budżetem narzędzi na zadanie;
- cache sesji LRU w pamięci RAM;
- LAN HTTPS, opcjonalne uwierzytelnianie PIN-em PBKDF2-HMAC-SHA256 z rate-limitem oraz mobilny interfejs/PWA.

`app/unrestricted.py` to niewielki, przejrzysty moduł (około 30 linii), który zmienia domyślne działanie oceny Sentinel w nanoMuse: zamiast automatycznych blokad wynikających z ostrzeżeń/taint domyślnie dopuszcza wywołania. Nadal respektuje jawne wpisy `deny_tools` i pasujące reguły polityki, w tym reguły jawnie odmawiające dostępu. Plik można przeaudytować w kilkanaście sekund; sprawdź go przed przyznaniem agentowi szerokich uprawnień.

## Szybki start

### Windows 10/11
1. Pobierz ZIP repozytorium i rozpakuj.
2. Zainstaluj Python **3.11+** (np. `winget install Python.Python.3.12`).
3. Uruchom `Start_Nemo_Windows.bat` dwuklikiem.

### Linux (w tym Linux Mint)
1. Rozpakuj repozytorium.
2. Zainstaluj Python 3.11+ i venv. Na Debian/Ubuntu/Mint: `sudo apt install python3 python3-venv`; starsze wydania mogą potrzebować nowszego Pythona.
3. Uruchom `./start_nemo_linux.sh`.

Launchery utworzą `.venv`, zainstalują wymagania i uruchomią aplikację. Jeśli wykryto kilka przeglądarek Chromium, start pokaże selektor. Przy pierwszym uruchomieniu skonfiguruj dostawcę/model w Ustawieniach.

## Modele i providerzy

Nemo korzysta z interfejsów zgodnych z OpenAI. W Ustawieniach podajesz kompatybilny endpoint, klucz (jeśli wymagany) i model. Możesz korzystać z usług zewnętrznych lub lokalnych serwerów, np. Ollama/LM Studio. Dostępność, możliwości, ceny i polityki bezpieczeństwa zależą od wybranego dostawcy/modelu.

## Automatyzacja przeglądarki i bezpieczeństwo

Nemo komunikuje się z Chromium przez lokalny interfejs debugowania CDP. Przeglądarka uruchamiana jest z osobnym profilem w `data/`, oddzielonym od Twojego codziennego profilu. **Nie wystawiaj portu CDP do niezaufanych sieci.** Strony zewnętrzne mogą zawierać prompt injection próbujący manipulować agentem mającym dostęp do przeglądarki lub narzędzi. Kontroluj działania i wyniki, szczególnie w trybie `full-access`, który może czytać i modyfikować pliki oraz uruchamiać polecenia w granicach uprawnień procesu.

Dostęp LAN jest domyślnie wyłączony. Włączaj go tylko wtedy, gdy jest potrzebny, preferuj HTTPS i rozważ ustawienie PIN-u. HTTPS i PIN ograniczają ryzyko, ale nie czynią niezaufanej sieci bezpieczną. „Anonymous” nie oznacza VPN/Tor ani anonimizacji żądań wysyłanych do hostowanych providerów modeli.

## Prywatność

- Aplikacja nie zawiera wbudowanej telemetrii ani analityki. Ustawienia runtime, klucze API, historie sesji, pamięć, skille, profil przeglądarki, certyfikaty TLS i workspace są przechowywane lokalnie i nie wchodzą w skład publicznego eksportu źródeł.
- Nie publikuj `data/`, `workspace/`, `narzedzia/`, `.env`, logów, backupów ani profili przeglądarki.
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

To testy projektu, a nie pełny audyt bezpieczeństwa czy certyfikacja GUI na wszystkich systemach. Launcher i GUI Windows **nie były testowane na fizycznym sprzęcie Windows**.

## Licencja i podziękowania

Anonymous Agent jest udostępniany na licencji **GNU GPL-3.0-or-later**. Nemo bezpośrednio zależy od **nanoMuse** (`nanomuse==1.0.9`), którego zainstalowane metadane paczki wskazują licencję **GNU GPL-3.0-or-later**. Szczegóły licencji projektu i atrybucji upstream znajdują się w plikach [`LICENSE`](LICENSE) i [`NOTICE`](NOTICE). Nemo jest niezależnym projektem i nie jest sponsorowany ani rekomendowany przez nanoMuse.
