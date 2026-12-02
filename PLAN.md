# Anonymous Agent (Nemo) - plan i status

Ostatnia aktualizacja: 2026-11-21 (uzupełniony status)

## Cel
Lekka aplikacja na Windows (dla starego laptopa), oparta o nanoMuse, z agentem **Nemo**:
- uruchamianie jedną ikoną / prostym skrótem,
- proste i czytelne GUI (interfejs w przeglądarce),
- język: polski + angielski (do wyboru),
- możliwość podpinania różnych dostawców AI przez API (OpenAI-compatible, np. NVIDIA NIM, Pollinations),
- brak blokad/filtrów nanoMuse po stronie aplikacji (zgodnie z ustaleniem użytkownika),
- stała instrukcja użytkownika (system prompt): na start sesji i powtarzana co N wiadomości (domyślnie 5),
- tryb dostępu na start sesji i w trakcie: **workspace** / **pełny dostęp**,
- własny folder roboczy Nemo + możliwość pracy na pełnym dostępie po włączeniu.

## Co jest zrobione (działająca wersja)
### Podstawa aplikacji i Nemo
- [x] Folder projektu: `C:\Users\DELL\nanoMuse\AnonymousAgent`
- [x] Środowisko `.venv` + instalacja nanoMuse (z lokalnego repo) i zależności
- [x] Backend lokalny (FastAPI + uvicorn) i UI czatu/ustawień (`app/ui.html`)
- [x] Uruchamianie: `Uruchom Anonymous Agent.cmd`, `Uruchom (diagnostyka).cmd`, skrót na pulpicie "Anonymous Agent"
- [x] Ikona aplikacji (Nemo/NOBODY) i skrót pulpitu z ikoną
- [x] Nemo: nazwa/identyfikacja, język PL/EN, stała instrukcja, powtarzanie co N wiadomości (konfigurowalne)
- [x] Tryb dostępu workspace/full przełączany w sesji (z ograniczeniem narzędzia plików w workspace i rozszerzeniem w pełnym dostępie)
- [x] Tryb nieograniczony po stronie aplikacji (modyfikacje Sentinel/Policy/taint zgodnie z ustaleniami)
- [x] Podstawowe narzędzia: pliki, shell, python, web_fetch, web_search, terminate (oraz browser gdy dostępny)

### Dostawcy, model i myślenie
- [x] Konfiguracja dostawcy API (base URL, klucz, model, temperatura, max tokens) + szablony (NVIDIA NIM, Pollinations, custom)
- [x] Odświeżanie i cache listy modeli z dostawcy (`/models`)
- [x] Poziom myślenia per sesja: `wyłączone / niskie / średnie / wysokie / maksymalne` (best-effort mapowanie, m.in. `reasoning_effort`)

### Sesje i historia
- [x] Zapisywanie i wczytywanie sesji na dysk (`data/sessions/*.json`)
- [x] Historia sesji w UI: otwieranie, usuwanie, przywracanie ostatniej sesji
- [x] Wyszukiwarka sesji (frazy w tytule/treści)
- [x] Domyślna nazwa „Nowa sesja” + zmiana nazwy na podstawie pierwszego promptu
- [x] Podgląd/otwarcie sesji nie przesuwa jej na górę (bez zmiany „ostatnio używane” przy samym podglądzie)
- [x] Brak tworzenia nowej pustej sesji przy każdym uruchomieniu (otwierana ostatnia/najświeższa istniejąca)

### UI i wygoda
- [x] Motyw jasny/ciemny z zapamiętaniem ustawienia
- [x] Osobne bloki odpowiedzi, myślenia i narzędzi; myślenie i narzędzia zwijane
- [x] Podgląd argumentów/wyników narzędzi
- [x] Renderowanie markdown (w tym tabele) i przycisk kopiowania bloków kodu

### Stabilność uruchamiania i zamykania
- [x] Naprawy uruchamiania `pythonw`/uvicorn (m.in. `log_config=None`)
- [x] Wykrywanie działającej instancji, blokada startu, sprzątanie starych runtime
- [x] Zapis `data/runtime.json` i `ready_url.txt`
- [x] Automatyczne otwieranie interfejsu w Chrome przy starcie ze skrótu (otwieranie z poziomu `.cmd`/shella po sygnale gotowości)
- [x] Przycisk „Zamknij aplikację” w UI
- [x] Automatyczne zamykanie serwera po zamknięciu karty agenta w przeglądarce (heartbeat/sygnał zamknięcia)

### Naprawy techniczne
- [x] `ToolCollection.definitions()` -> `ToolCollection.to_params()`, `sentinel.guard(...)`
- [x] `web_search`: poprawny provider `duckduckgo` + poprawka parsowania regionu w `ddgs` (venv)

## Znane ograniczenia / uwagi
- Osobne natywne okno (pywebview/pythonnet) nie działa stabilnie na tym komputerze — domyślnie używany jest interfejs w Chrome; próba webview jest pominięta.
- „Własna mała przeglądarka Nemo” z podglądem/ukrywaniem (jak w nanoMuse na iPhonie) nie jest zaimplementowana.
- Tryb pełnego dostępu to przełącznik; brak osobnego, wyraźnego potwierdzenia przy włączaniu.
- Działanie „bez ograniczeń” dotyczy logiki aplikacji/nanoMuse; model/dostawca API może mieć własne ograniczenia.
- Wydajność zależy od sprzętu (4 GB RAM, 1,3 GHz), przeglądarki i wybranego modelu/API.

## Do zrobienia (backlog)
### Usprawnienia funkcji
- [ ] **Profile dostawców/modeli** (zapisywanie i szybkie przełączanie kilku konfiguracji API)
- [ ] **Wyraźne potwierdzenie** przy przełączaniu na pełny dostęp w trakcie sesji
- [ ] **Małe okno/podgląd Nemo** (np. aktywność w sieci) z możliwością pokazania/ukrycia — jeśli wykonalne na tym systemie
- [ ] Dopracowanie wykrywania możliwości „myślenia” per model/dostawca (obecnie best-effort)

### Usprawnienia UX i utrzymania
- [ ] Ewentualne porządki w starych/pustych sesjach (jeśli użytkownik chce)
- [ ] Dalsza optymalizacja zużycia RAM/CPU przy dłuższym działaniu
- [ ] Drobne dopracowania komunikatów i zachowania przy zamykaniu/ponownym otwieraniu karty

## Notatki techniczne
- Główne pliki: `app/main.py`, `app/server.py`, `app/nemo_session.py`, `app/settings_store.py`, `app/unrestricted.py`, `app/session_persist.py`, `app/provider_models.py`, `app/ui.html`
- Dane: `data/app_settings.json`, `data/app.log`, `data/runtime.json`, `data/ready_url.txt`, `data/sessions/*.json`, `data/chrome_debug.log` (diagnostycznie)
- Uruchamianie: `.cmd` zapisuje/odczytuje sygnał gotowości i otwiera URL przez shell; serwer działa lokalnie na `127.0.0.1:<losowy_port>`.
