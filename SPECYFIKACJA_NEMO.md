# Specyfikacja Techniczna: Agent Nemo (Anonymous Agent)

**Wersja:** 1.0 (stan po wdrożeniu Feature Pack — 8 ulepszeń)
**Data:** 2026-11-24
**Lokalizacja projektu:** `C:\AnonymousAgent`

---

## 1. Przegląd Architektury

**Nemo** to lokalny agent AI z interfejsem web, uruchamiany na Windows jako aplikacja desktopowa. Działa w modelu **klient-serwer w jednym procesie**: FastAPI/Uvicorn serwer w wątku daemon + jednoplikowy frontend `ui.html` serwowany statycznie. Komunikacja: **Server-Sent Events (SSE)** dla strumieniowania odpowiedzi agenta.

```
┌─────────────────────────────────────────────────────────────┐
│  Launcher: Uruchom Anonymous Agent.cmd                      │
│    → Sprawdza runtime.json + health check                   │
│    → Start-Process .venv\Scripts\python.exe -m app.main     │
│    → Otwiera Chrome z --remote-debugging-port=9222         │
└─────────────────────────────────────────────────────────────┘
                            │
                            ▼
┌─────────────────────────────────────────────────────────────┐
│  FastAPI Server (port dynamiczny, np. 2681, 0.0.0.0)       │
│  ├── Static: /static/* (nemo_addons.js, nemo_addons.css)   │
│  ├── SSE:    /api/chat (strumień odpowiedzi agenta)         │
│  ├── REST: /api/* (settings, sessions, presets, skills...)  │
│  └── CDP:  Łączy się z Chrome na 127.0.0.1:9222            │
└─────────────────────────────────────────────────────────────┘
                            │
                            ▼
┌─────────────────────────────────────────────────────────────┐
│  Frontend: app/ui.html (single-page, vanilla JS)           │
│  ├── Chat history, message queue, thinking display         │
│  ├── Settings panel (LLM, MCP, presets, skills, access)    │
│  └── nemo_addons.js — feature pack UI overlay              │
└─────────────────────────────────────────────────────────────┘
```

---

## 2. Stos Technologiczny

| Warstwa | Technologia | Wersja / Uwagi |
|---------|-------------|----------------|
| Python | CPython | 3.12, venv w `.venv/` |
| Backend | FastAPI + Uvicorn | daemon thread, single-process |
| Frontend | Vanilla HTML/CSS/JS | `app/ui.html` (~860 lin), brak bundlera |
| LLM Client | `nanomuse` SDK | `nanomuse.tools.base.BaseTool`, `nanomuse.tools.browser_cdp` |
| Browser Automation | Chrome CDP | Port 9222, profil `data/chrome-agent-profile` |
| Persistence | JSON files | `data/sessions/`, `data/presets.json`, `data/skills/*.md` |
| Config | `data/app_settings.json` | runtime settings + defaults |
| Lock | `app.lock` w `%LOCALAPPDATA%\AnonymousAgent\` | zapobiega podwójnemu startowi |

**Bez zależności**: tiktoken, Playwright, Docker, Node server, schwere biblioteki. RAM target: 4 GB.

---

## 3. Kluczowe Moduły Backendu (`app/`)

| Plik | Rola | Kluczowe Eksporty |
|------|------|-------------------|
| `main.py` | Entry point, FastAPI app, routing, lifespan, lock | `app`, `get_or_create_session()` |
| `nemo_session.py` | **Core logic**: `NemoSession.chat()`, tool loop, approvals, fallback, skill injection, plan updates, context compression | `NemoSession` |
| `server.py` | REST endpoints, static mounts, SSE `/api/chat` | Wszystkie `/api/*` routes |
| `reasoning_config.py` | Mapowanie modeli → parametry myślenia | `resolve_thinking()`, `capabilities()`, `normalize_level()` |
| `fallback.py` | Router awaryjny modeli | `fallback_models_from_config()`, `_build_fallback_llms()` |
| `approvals.py` | Human-in-the-Loop | `ApprovalManager`, `is_risky_shell()`, `is_risky_browser_text()` |
| `context_compress.py` | Liczenie tokenów + kompresja historii | `estimate_tokens()`, `compress_history()`, `should_compress()` |
| `presets.py` | CRUD profili 1-klik | `load_presets()`, `upsert_preset()`, `delete_preset()`, `preset_to_settings()` |
| `skills.py` | CRUD skilli `/komenda` | `list_skills()`, `save_skill()`, `delete_skill()`, `parse_skill_command()` |
| `plan.py` | Narzędzie `plan_update` + normalizacja | `PlanUpdateTool`, `normalize_plan()` |
| `session_persist.py` | Zapyt/odczyt stanu sesji (plan, usage) | `save_session_state()`, `load_session_state()` |
| `settings_store.py` | Defaulty + merge ustawień | `SettingsStore`, `get()`, `data` |
| `mcp_manager.py` | Obsługa MCP (narzędzia zewnętrzne) | `MCPManager` |

---

## 4. Frontend: `app/ui.html` + `nemo_addons.js`

### 4.1 Główne zmienne globalne (inline script w `ui.html`)

```javascript
// Stan sesji i UI
let sessionId = null;           // aktualna sesja
let settings = {};              // połączone defaulty + user settings
let pendingMsgs = [];           // kolejka wiadomości wysłanych w trakcie pracy agenta
let busy = false;               // czy agent pracuje
let currentChatAbort = null;    // AbortController dla /api/chat
let currentChatReader = null;   // ReadableStream reader
let currentToolFold = null;     // aktualnie otwarty panel narzędzia
let currentThinkFold = null;    // aktualnie otwarty panel myślenia

// Funkcje kluczowe
function openSession(id) { ... }        // ładuje sesję, historię, ustawienia
function sendMessage() { ... }          // wysyła wiadomość przez _sendNow
function appendMessage(role, text, idx) // renderuje dymek w czacie
function setBusy(v) { ... }             // aktualizuje stan "pracuje/czeka"
function setActivity(txt) { ... }       // pasek aktywności (tool name)
function renderQueue() { ... }          // pasek kolejki nad inputem
```

### 4.2 Hooki SSE (obsługiwane przez `nemo_addons.js`)

```javascript
window.NemoAddons = {
  onEvent: (ev, payload) => { ... },    // plan_update, approval_request, skill_used, status(fallback/compressing)
  onUserMsg: (text, umsgEl) => { ... }, // wywoływane w _sendNow PRZED wysłaniem
  refreshContext: () => { ... },        // odświeża pasek kontekstu
  renderPlan: () => { ... },            // renderuje checklistę planu
  loadPresets: () => { ... },
  loadSkills: () => { ... },
  showApproval: () => { ... }
};
```

**SSE Event Types** (z `nemo_session.py`):

| Event | Payload |
|-------|---------|
| `plan_update` | `{title, steps[]}` |
| `approval_request` | `{approval_id, kind, description, detail}` |
| `skill_used` | `{name}` |
| `status` | `{state: 'fallback'\|'compressing', text}` |

### 4.3 `nemo_addons.js` — Feature Pack UI (całkowicie odseparowany)

Dodaje do `ui.html` **bez modyfikacji oryginału** (tylko `<link>` + `<script>` tags):

- **Pasek kontekstu** (`#nemo-ctx-bar`) — postęp tokenów, przycisk kompresji
- **Checklista planu** (`#nemo-plan`) — zwijana, z ikonami statusu
- **Karty aprobat** (Human-in-the-Loop) — `[Zezwól] / [Odrzuć]` w czacie
- **Selektor presetów** (`#nemo-preset-select`) — dropdown + Zapisz/Usuń
- **Menu skilli** (`#nemo-skills-menu`) — autocomplete po `/` (strzałki, Enter, Tab)
- **Plakietka Skill** — `Skill: /nazwa` w dymku użytkownika
- **Sekcja Skilli w ustawieniach** — CRUD w sidebarze
- **Dynamiczne poziomy myślenia** — fetch `/api/model/capabilities` po zmianie modelu
- **Toasts** — powiadomienia (sukces/błąd/info)

---

## 5. API Endpointy (kluczowe)

| Metoda | Ścieżka | Opis |
|--------|---------|------|
| `POST` | `/api/chat` | SSE strumień odpowiedzi agenta (body: `{session_id, text, access_mode}`) |
| `GET` | `/api/health` | `{ok, app, agent}` |
| `POST` | `/api/session/new` | Nowa sesja (`{access_mode, title?}`) |
| `GET` | `/api/session/{id}` | Pełny stan sesji (messages, settings, plan, usage) |
| `POST` | `/api/session/message/edit` | Edycja wiadomości (`{session_id, index, content}`) |
| `POST` | `/api/session/message/delete` | Usunięcie wiadomości (`{session_id, index}`) |
| `POST` | `/api/session/{id}/context` | Zużycie kontekstu (`{estimated_tokens, context_window, percent, model}`) |
| `POST` | `/api/session/{id}/compress` | Kompresja historii |
| `GET` | `/api/session/{id}/plan` | Pobranie planu |
| `GET` | `/api/model/capabilities?provider=&model=` | Możliwości myślenia modelu |
| `GET/POST/DELETE` | `/api/presets` | CRUD presetów |
| `POST` | `/api/presets/apply` | Zastosuj preset do bieżących ustawień |
| `GET/POST/DELETE` | `/api/skills` | CRUD skilli |
| `GET` | `/api/skills/{name}` | Pobranie treści skilla |
| `POST` | `/api/approval/{id}` | `[Zezwól]/[Odrzuć]` (`{decision}`) |
| `GET` | `/api/approvals/pending` | Lista oczekujących aprobat |
| `GET` | `/api/settings` | Pełne ustawienia (merged) |
| `POST` | `/api/settings` | Zapisz ustawienia |
| `GET` | `/api/mcp/*` | MCP management |

---

## 6. Przepływ Danych: Od Kliknięcia Do Odpowiedzi

```
1. Użytkownik wpisuje wiadomość → Enter
   ↓
2. _sendNow(text):
   - appendMessage('user', text) → dymek w czacie
   - window.NemoAddons.onUserMsg(text, umsgEl) → plakietka Skill jeśli /komenda
   - setBusy(true), setActivity('working')
   - fetch('/api/chat', {session_id, text, access_mode}, stream=true)
   ↓
3. Serwer: chat(req) → get_or_create_session() → NemoSession(sid).chat(text)
   ↓
4. NemoSession.chat():
   - Buduje messages[] (system prompt + history + user msg)
   - Wstrzykuje skill jeśli /komenda (parse_skill_command → temp system msg)
   - Pętla LLM + narzędzia:
     a) llm.achat(messages, tools) → response
     b) Jeśli tool_calls:
        - Dla ryzykownych: ApprovalManager.begin() → emituje SSE approval_request
        - Czeka na approval (timeout 5 min) lub deny_all (Stop)
        - Wykonuje narzędzie (browser_cdp, python_execute, shell, files...)
        - Wynik → messages.append(tool_result)
        - Kontynuuje pętlę
     c) Jeśli brak tool_calls → yield final, break
   - Plan updates → emituje SSE plan_update
   - Fallback na błąd 429/5xx → _build_fallback_llms() → retry z nowym modelem
   - Kontekst compression check → should_compress() → compress_history()
   ↓
5. SSE strumień do UI:
   - data: {type: 'token', content: '...'} → streamowanie
   - data: {type: 'tool', name, args, status} → panele narzędzi
   - data: {type: 'think', content, level} → panel myślenia
   - data: {type: 'plan_update', title, steps} → checklist
   - data: {type: 'approval_request', ...} → karta [Zezwól]/[Odrzuć]
   - data: {type: 'done', session_id, ...} → koniec
   ↓
6. UI: reader.read() loop → aktualizuje DOM w czasie rzeczywistym
   - appendMessage('assistant', ...) dla finalnej odpowiedzi
   - setBusy(false), setActivity('')
```

---

## 7. Kluczowe Funkcje (Feature Pack — 8 punktów)

| # | Funkcja | Pliki | Mechanizm |
|---|---------|-------|-----------|
| 1 | **Kolejka wiadomości** | `ui.html` (pendingMsgs), `nemo_addons.js` | `pendingMsgs` + `renderQueue()` + `_sendNow` hook |
| 2 | **Inteligentne myślenie** | `reasoning_config.py`, `server.py`, `nemo_addons.js` | `resolve_thinking()` per model, `/api/model/capabilities`, dynamiczny select |
| 3 | **Fallback router** | `fallback.py`, `nemo_session.py` | `fallback_models` w settings, retry z remapem reasoning |
| 4 | **Kontekst + kompresja** | `context_compress.py`, `server.py`, `nemo_addons.js` | Heurystyka 4 znaki/token, pasek postępu, endpoint `/compress` |
| 5 | **Approval/HITL** | `approvals.py`, `nemo_session.py`, `nemo_addons.js` | `ApprovalManager` (asyncio.Event per id), SSE `approval_request`, karta w czacie |
| 6 | **Checklista planu** | `plan.py`, `session_persist.py`, `nemo_addons.js` | Narzędzie `plan_update`, zapis w sesji, zwijany panel |
| 7 | **Presety 1-klik** | `presets.py`, `server.py`, `nemo_addons.js` | `data/presets.json` CRUD, `preset_to_settings()` mapuje 11 pól |
| 8 | **Skille `/komenda`** | `skills.py`, `server.py`, `nemo_addons.js` | `data/skills/*.md`, `parse_skill_command()`, wstrzyknięcie temp system msg |

---

## 8. Persystencja Danych

```
C:\AnonymousAgent\data\
├── sessions\                    # JSON per sesja
│   └── {session_id}.json        # {messages[], plan, last_usage, settings, ...}
├── presets.json                 # Lista presetów (name + 11 pól)
├── skills\                      # Pliki .md per skill
│   ├── research.md
│   ├── audyt.md
│   └── streszczenie.md
├── app_settings.json            # Defaulty + user overrides
├── app.log                      # Logi startu/operacyjne
├── runtime.json                 # {url, port, pid, ts, lan_url} — dla launchera
├── ready_url.txt                # URL do otwarcia w Chrome
├── chrome-agent-profile/        # Profil Chrome (CDP) — NIE RUSZAĆ
├── backups\
│   ├── pre_feature_pack_.../    # Backup przed moimi zmianami
│   └── ui_working_after_feature_pack.html
└── feature_pack_audit.txt       # Wyniki autotestów
```

**Struktura sesji** (`data/sessions/{id}.json`):

```json
{
  "session_id": "...",
  "title": "...",
  "messages": [
    {"role":"user|assistant|tool","content":"...","tool_calls":[...],"name":"..."}
  ],
  "plan": {"title":"...", "steps":[{"id","text","status"}]},
  "last_usage": {"prompt_tokens":N,"completion_tokens":M,"total":T,"model":"..."},
  "settings": {...},
  "created_at": 1234567890.0,
  "updated_at": 1234567890.0
}
```

---

## 9. Launcher: `Uruchom Anonymous Agent.cmd`

1. Sprawdza `data/runtime.json` + health check na porcie z runtime → jeśli serwer żyje, otwiera Chrome na istniejącym URL.
2. Jeśli nie: `Start-Process .venv\Scripts\python.exe -m app.main` (daemon, detached).
3. Poll `data/ready_url.txt` do 45 s.
4. Otwiera Chrome: `--remote-debugging-port=9222 --user-data-dir=data/chrome-agent-profile --no-first-run {URL}`.
5. Zapisuje `data/lan_url.txt` (dostęp z LAN).

**Port**: dynamiczny (pierwszy wolny), default 1043 jeśli wolny. Serwer nasłuchuje na `0.0.0.0` (dostęp z LAN).

---

## 10. Ważne Zasady Operacyjne (Hard Rules)

1. **Backup przed zmianami**: `data/backups/pre_<timestamp>/` z `app/` + launcher.
2. **Nigdy nie przepisywać `ui.html` z pamięci** — tylko chirurgiczne edycje lub `nemo_addons.js` overlay.
3. **Nowy backend → osobne moduły** (`reasoning_config.py`, `presets.py` itd.), nie pchać do `server.py`/`nemo_session.py`.
4. **Sprzęt**: Win10, Intel U7300 1.3 GHz (2C), 4 GB RAM — zero ciężkich libs.
5. **Ochrona danych**: Nigdy nie ruszać `data/chrome-agent-profile`, nigdy nie zamykać głównego Chrome użytkownika.
6. **100% uczciwości**: Nie zgłaszać PASS przy teście, którego nie wykonano.

---

## 11. Testy i Weryfikacja

| Skrypt | Cel | Wynik |
|--------|-----|-------|
| `tests/run_feature_pack_audit.py` | 45 testów jednostkowych + API + statycznych | **45/45 PASS** |
| `node --check app/static/nemo_addons.js` | Składnia JS | **PASS** |
| `py_compile` na 11 modułach | Składnia Python | **PASS** |
| Zero duplikatów `id` w `ui.html` | 74 id | **PASS** |
| 19/19 tras API z UI ↔ `server.py` | Spójność | **PASS** |
| CDP UI Audit | Realny Chrome, konsola/sieć | **Nie ukończony** (profil pusty, 405 na nowy tab) |

---

## 12. Punkty Wejścia dla Innego Agenta

Jeśli bierzesz ten projekt w nowej sesji:

1. **Start**: `cmd.exe /c "C:\AnonymousAgent\Uruchom Anonymous Agent.cmd"`
2. **Health**: `GET http://127.0.0.1:{port}/api/health` (port z `data/runtime.json`)
3. **UI**: Otwórz w przeglądarce URL z `runtime.json` lub `ready_url.txt`
4. **Logi**: `data/app.log` — diagnoza problemów
5. **Backup**: `data/backups/pre_feature_pack_20261123_012813/` — stan przed moimi zmianami
6. **Kluczowe pliki do zapoznania**: `app/nemo_session.py`, `app/server.py`, `app/ui.html`, `app/static/nemo_addons.js`

---

## 13. Znane Ograniczenia / TODO

- **Edycja/usuwanie wiadomości w UI** — endpointy API działają (200), ale w UI mogły nie działać (problem z `sessionId` lub `idx` w JS) — nie naprawiane w moim zakresie.
- **CDP Audit** — nie przeprowadzono pełnego audytu konsoli w realnym Chrome (tymczasowy profil nie ładuje aplikacji, istniejący Chrome blokuje nowy tab 405).
- **Tiktoken** — nie używany, heurystyka 4 znaki/token dla kontekstu.
- **Brak tiktoken/Playwright/Docker** — celowo, per zasady sprzętowe.

---

## 14. Backup i Artefakty

| Artefakt | Lokalizacja | Opis |
|----------|-------------|------|
| Backup przed zmianami | `data/backups/pre_feature_pack_20261123_012813/` | Cały `app/` + launcher |
| UI po testach | `data/backups/ui_working_after_feature_pack.html` | Kopia robocza przetestowanego UI |
| Wyniki autotestów | `data/feature_pack_audit.txt` | 45/45 PASS |
| Wyniki CDP audit | `data/cdp_ui_audit.txt` | Nieukończony (błędy środowiska) |
| Logi aplikacji | `data/app.log` | Diagnoza startu i błędów |

---

*Wygenerowano automatycznie z kontekstu sesji wdrożeniowej Feature Pack (8 ulepszeń).*