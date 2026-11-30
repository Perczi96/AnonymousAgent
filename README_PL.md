# Anonymous Agent — Nemo

<!-- Miejsce na demo GIF/wideo do dodania w przyszłości. -->

**Nemo to lokalny agent AI, który korzysta z narzędzi i potrafi pracować przez przeglądarkę Chromium.** Ty wybierasz model, dostawcę, narzędzia i poziom autonomii. To niezależny projekt — nie usługa chmurowa i nie zawiera własnego modelu językowego.

[English README](README.md) · **GPL-3.0-or-later**

> „Lekki” oznacza niewielki narzut samego agenta i interfejsu. Zużycie RAM przez przeglądarkę i model zależy od zadania; lokalne uruchamianie LLM może wymagać znacznie mocniejszego sprzętu.

## Co wyróżnia Nemo?

| Funkcja | Co robi |
|---|---|
| **Unrestricted runtime** | Aplikacja nie dokłada własnej warstwy moderacji treści ani ukrytej blocklisty promptów. Możesz wybrać model hosted, płatny, darmowy, lokalny lub uncensored. Dostawca/model nadal może mieć własne ograniczenia. |
| **Twój prompt i rola** | Własny system prompt, możliwość jego wyłączenia oraz ponowne wstrzykiwanie co określoną liczbę tur użytkownika, aby ograniczać odpływanie od roli w długich zadaniach. |
| **Browser CDP Pro** | Automatyzacja przez Chrome DevTools Protocol — bez zależności od Playwrighta. Operacje DOM, formularze, strony dynamiczne, iframe/Shadow DOM i narzędzia weryfikacji. |
| **Wybór przeglądarki** | Przy starcie wybór wykrytej przeglądarki Chromium; jeśli jest tylko jedna, wybierana automatycznie. Agent używa izolowanego profilu `data/chrome-agent-profile`. |
| **Najpierw plan (Plan First)** | Agent najpierw przygotowuje plan, który możesz poprawić i zatwierdzić, a następnie prowadzi żywą checklistę wykonania. |
| **Human-in-the-Loop** | **Przejmij kontrolę** pozwala zatrzymać agenta na ręczne logowanie, MFA lub czynność w przeglądarce. **Oddaj kontrolę** wznawia pracę. |
| **Podgląd Split-Screen** | Podgląd viewportu przeglądarki obok czatu podczas wykonywania zadania. |
| **Mobile PWA** | Responsywny interfejs na telefonie przez świadomie włączony dostęp LAN. Ustawienia sieci oferują HTTPS i opcjonalny PIN. |
| **Fallback providerów** | Profile zapasowych dostawców/modeli i automatyczny łańcuch fallbacków dla obsługiwanych błędów. |
| **Self-Healing** | Ograniczone ponawianie i naprawa typowych błędów narzędzi, feedback i wykrywanie pętli. |
| **Kompresja kontekstu i pamięć** | Kompresja kontekstu, gdy jest potrzebna, z zachowaniem archiwum historii; lokalne sesje/pamięć, presety i skille. |
| **Launchery i updater** | Skrypty startowe Windows/Linux przygotowują środowisko Pythona. Updater GitHub Releases sprawdza i pokazuje zmiany, ale instaluje dopiero po kliknięciu; używa whitelisty plików. |

## Szybki start

### Windows 10/11
1. Pobierz ZIP repozytorium i rozpakuj.
2. Zainstaluj Python **3.11+** (np. `winget install Python.Python.3.12`).
3. Dwuklik `Start_Nemo_Windows.bat`.

### Linux (w tym Linux Mint)
1. Rozpakuj repozytorium.
2. Zainstaluj Python 3.11+ i venv. Na Debian/Ubuntu/Mint: `sudo apt install python3 python3-venv`; starsze wydania mogą potrzebować nowszego Pythona.
3. Uruchom `./start_nemo_linux.sh`.

Launchery utworzą `.venv`, zainstalują wymagania i uruchomią aplikację. Jeśli wykryto kilka przeglądarek Chromium, start pokaże selektor. Przy pierwszym uruchomieniu skonfiguruj dostawcę/model w Ustawieniach.

## Modele i providerzy

Nemo korzysta z interfejsów zgodnych z OpenAI. W Ustawieniach podajesz kompatybilny endpoint, klucz (jeśli wymagany) i model. Możesz korzystać z usług zewnętrznych lub lokalnych serwerów, np. Ollama/LM Studio. Dostępność, możliwości, ceny i polityki bezpieczeństwa zależą od wybranego dostawcy/modelu.

## Automatyzacja przeglądarki

Nemo komunikuje się z Chromium przez lokalny CDP. Przeglądarka uruchamiana jest z osobnym katalogiem profilu w `data/`, dzięki czemu agent nie używa codziennego profilu przeglądarki. Nie wystawiaj portu debugowania CDP do niezaufanej sieci. Automatyzacja daje agentowi dużą kontrolę — sprawdzaj działania i wyniki, szczególnie w trybie pełnego dostępu.

## Bezpieczeństwo i prywatność

- Ustawienia runtime i klucze API, sesje, pamięć, skille, profil przeglądarki, certyfikaty TLS i workspace pozostają lokalne i nie są częścią release źródłowego.
- Nie publikuj `data/`, `workspace/`, `narzedzia/`, `.env`, logów, backupów ani profili przeglądarki.
- Dostęp LAN jest domyślnie wyłączony. Włącz go tylko gdy potrzebujesz; ustaw PIN i pamiętaj, że urządzenia w sieci będą mogły dotrzeć do aplikacji.
- Updater może sprawdzać aktualizacje i pokazywać changelog, ale instalacja wymaga kliknięcia. Whitelist aktualizacji nie obejmuje katalogów prywatnych danych.
- Unrestricted mode nie zmienia ograniczeń dostawcy/modelu i nie daje uprawnień do niebezpiecznych ani nieautoryzowanych działań.

## Kontrole developerskie

W katalogu projektu:

```bash
python -m compileall -q app scripts tests
node --check app/static/nemo_addons.js
python tests/run_feature_pack_audit.py
python tests/repair_regression.py
```

To testy projektu, a nie pełny audyt bezpieczeństwa czy certyfikacja GUI na wszystkich systemach. Launcher i GUI Windows nie były certyfikowane na fizycznym sprzęcie Windows.

## Licencja i atrybucja

Anonymous Agent jest udostępniany na **GNU GPL-3.0-or-later**. Licencja i atrybucja nanoMuse są w plikach [`LICENSE`](LICENSE) i [`NOTICE`](NOTICE). Projekt korzysta z runtime nanoMuse, jest niezależny i nie jest przez nanoMuse sponsorowany ani rekomendowany.
