# Anonymous Agent - Nemo agent/session logic
from __future__ import annotations

import asyncio
import copy
import json
import re
import os
import sys
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from nanomuse.config import LLMSettings, SentinelSettings, SearchSettings
from nanomuse.llm.factory import create_llm
from nanomuse.schema import Message, Role, ToolCall, ToolResult
from nanomuse.tools import Files, PythonExecute, Shell, Terminate, WebFetch, WebSearch
from nanomuse.tools.shell import _run, bridge_env, code_reach
from nanomuse.tools.base import ToolCollection
from nanomuse.search import WebSearchProvider
from nanomuse.sentinel.audit import AuditLog
from nanomuse.sentinel.gate import Sentinel
from nanomuse.ui import HeadlessUI
from nanomuse.vault.vault import CredentialVault

from app import session_persist
from app.settings_store import record_provider_call
from app.self_healing import (
    get_healing_state,
    reset_healing_state,
    record_tool_error,
    is_loop_detected,
    should_allow_retry,
    build_healing_feedback,
    format_retry_status,
)
from app.memory_context import select_relevant_memories, format_memory_context
from app.verification import (
    verify_file_write,
    verify_python_syntax,
    verify_plan_complete,
    verify_tool_results_for_task,
    run_verifier,
    VerificationResult,
)


def should_emit_terminate_summary(assistant_text: str, terminate_text: str) -> bool:
    """Only show terminate output when this turn has no user-facing assistant text."""
    return bool((terminate_text or "").strip()) and not bool((assistant_text or "").strip())


def should_suppress_legacy_terminate_summary(previous_assistant_text: str, terminate_called: bool, candidate_summary: str) -> bool:
    """Hide old saved terminate summaries when a text-bearing assistant already called terminate."""
    return bool((previous_assistant_text or "").strip()) and bool(terminate_called) and bool((candidate_summary or "").strip())


def auto_complete_plan_on_clean_final(plan: list[dict[str, Any]], final_text: str, interrupted: bool = False, stopped: bool = False) -> bool:
    """Mark remaining ordinary steps done only after a clean, non-empty final answer."""
    if not plan or not (final_text or "").strip() or interrupted or stopped:
        return False
    changed=False
    for step in plan:
        if step.get("status") in ("pending", "in_progress", "retry"):
            step["status"]="done"; changed=True
    return changed


def _read_runtime_app_port(root: Path) -> int | None:
    try:
        import json as _json
        p = root / "data" / "runtime.json"
        if p.exists():
            data = _json.loads(p.read_text(encoding="utf-8"))
            port = data.get("port")
            if port:
                return int(port)
    except Exception:
        pass
    return None


@dataclass
class ChatEvent:
    type: str
    data: dict[str, Any] = field(default_factory=dict)


class EventUI:
    """UI that emits events for streaming to frontend."""
    def __init__(self, emit: Callable[[ChatEvent], None]):
        self.emit = emit

    def on_text_delta(self, text: str) -> None:
        if text:
            self.emit(ChatEvent("delta", {"text": text}))

    def on_reasoning_delta(self, text: str) -> None:
        if text:
            self.emit(ChatEvent("reasoning_delta", {"text": text}))

    def on_assistant_message(self, content: str | None, reasoning: str | None) -> None:
        self.emit(ChatEvent("assistant", {"content": content or "", "reasoning": reasoning or ""}))

    def on_tool_call(self, call: ToolCall, summary: str) -> None:
        step = getattr(call, "step", "") or ""
        args = call.arguments if isinstance(getattr(call, "arguments", None), dict) else {}
        self.emit(ChatEvent("tool_call", {"id": getattr(call, "id", ""), "name": getattr(call, "name", ""), "summary": summary or "", "step": step, "args": args}))

    def on_tool_result(self, call: ToolCall, result: ToolResult) -> None:
        self.emit(ChatEvent("tool_result", {"id": getattr(call, "id", ""), "name": getattr(call, "name", ""), "ok": bool(getattr(result, "ok", False)), "output": result.for_model(3000) if hasattr(result, "for_model") else str(result), "error": getattr(result, "error", None)}))

    def on_sentinel(self, decision: str, summary: str, reasons: list[str]) -> None:
        self.emit(ChatEvent("sentinel", {"decision": decision, "summary": summary, "reasons": reasons}))

    def info(self, message: str) -> None:
        self.emit(ChatEvent("info", {"text": message}))

    def warn(self, message: str) -> None:
        self.emit(ChatEvent("warn", {"text": message}))

    async def ask_approval(self, request) -> Any:
        from nanomuse.ui import ApprovalDecision
        self.emit(ChatEvent("approval_auto", {"summary": getattr(request, "summary", ""), "tool": getattr(request, "tool", "")}))
        return ApprovalDecision(approved=True, scope="once", reason="auto")

    async def ask_user(self, question: str) -> str:
        self.emit(ChatEvent("ask_user", {"question": question}))
        return ""


def drive_roots() -> list[Path]:
    roots: list[Path] = []
    if os.name == "nt":
        import string
        for letter in string.ascii_uppercase:
            p = Path(f"{letter}:\\")
            try:
                if p.exists():
                    roots.append(p)
            except Exception:
                pass
    else:
        roots.append(Path("/"))
    return roots



def _venv_env() -> dict[str, str]:
    env: dict[str, str] = {}
    try:
        import sys as _sys
        import os as _os
        from pathlib import Path as _Path
        exe = _Path(_sys.executable).resolve()
        app_root = _Path(__file__).resolve().parents[1]
        configured_venv = _os.environ.get('VIRTUAL_ENV')
        venv_root = _Path(configured_venv) if configured_venv else (app_root / ('.venv' if _os.name == 'nt' else '.venv_linux'))
        scripts = venv_root / ('Scripts' if _os.name == 'nt' else 'bin')
        if not scripts.exists(): scripts = exe.parent
        extra_bins = [
            app_root / "narzedzia" / "bin",
            app_root / "narzedzia",
        ]
        path_sep = ';' if _os.name == 'nt' else ':'
        cur_path = _os.environ.get('PATH', '')
        tools_dir_pre = app_root / "narzedzia"
        npm_bin = tools_dir_pre / "packages" / "npm" / "bin"
        cargo_bin = tools_dir_pre / "packages" / "cargo" / "bin"
        tools_scripts = tools_dir_pre / "scripts"
        prepend = [str(tools_dir_pre / "bin"), str(scripts), str(tools_scripts), str(npm_bin), str(cargo_bin)] + [str(p) for p in extra_bins if p.exists()]
        parts = prepend + [p for p in cur_path.split(path_sep) if p]
        seen = set()
        dedup = []
        for part in parts:
            k = part.lower() if _os.name == 'nt' else part
            if k in seen:
                continue
            seen.add(k)
            dedup.append(part)
        tools_dir = app_root / "narzedzia"
        packages_python = tools_dir / "packages" / "python"
        packages_npm = tools_dir / "packages" / "npm"
        packages_user = tools_dir / "packages" / "python-user"
        cargo_home = tools_dir / "packages" / "cargo"
        for directory in (tools_dir / "bin", packages_python, packages_npm / "bin", packages_user, cargo_home / "bin"):
            directory.mkdir(parents=True, exist_ok=True)
        # Central tool paths and install destinations, available in both access modes.
        env['PATH'] = path_sep.join(dedup)
        env['VIRTUAL_ENV'] = str(venv_root)
        env['NEMO_TOOLS_DIR'] = str(tools_dir)
        env['GOBIN'] = str(tools_dir / "bin")
        env['CARGO_HOME'] = str(cargo_home)
        env['NPM_CONFIG_PREFIX'] = str(packages_npm)
        env['XDG_BIN_HOME'] = str(tools_dir / "bin")
        env['PYTHONUSERBASE'] = str(packages_user)
        env['PIP_TARGET'] = str(packages_python)
        python_path = [str(packages_python)] + [str(x) for x in packages_python.iterdir() if x.is_dir()] + [str(packages_user / "lib" / f"python{_sys.version_info.major}.{_sys.version_info.minor}" / "site-packages")]
        if _os.environ.get('PYTHONPATH'): python_path.append(_os.environ['PYTHONPATH'])
        env['PYTHONPATH'] = path_sep.join(python_path)
    except Exception:
        pass
    return env


class NemoShell(Shell):
    """Shell with venv-aware PATH so pip/python use Anonymous Agent's environment."""

    name: str = "shell"
    description: str = (
        (
            "Run a shell command in the workspace directory. "
            "On Windows this runs through cmd.exe, not bash. "
            "Use Windows commands (dir, type, findstr, where, powershell -Command ...); "
            "do NOT use Linux-only commands like tail, head, cat, grep, sed, awk, or bash syntax like 2>/dev/null. "
            "Use python/pip from the app venv (already on PATH). "
            "For long commands like pip install, set a larger timeout (e.g. 600-1200 seconds)."
        )
        if os.name == "nt"
        else (
            "Run a shell command in the workspace directory using bash. "
            "You can use standard Linux commands (ls, cat, grep, sed, awk, find, curl, git, etc.). "
            "Use python3/pip from the app venv (already on PATH) for Python tasks. "
            "For long commands like pip install, set a larger timeout (e.g. 600-1200 seconds)."
        )
    )

    def _optimize_command(self, command: str) -> str:
        cmd = command or ""
        low = cmd.lower()
        # Speed up pip installs on weak machines: prefer wheels, no prompts, no version check, less output.
        if "pip install" in low and "--help" not in low:
            extras = []
            if "--prefer-binary" not in low:
                extras.append("--prefer-binary")
            if "--disable-pip-version-check" not in low:
                extras.append("--disable-pip-version-check")
            if "--no-input" not in low:
                extras.append("--no-input")
            if "--progress-bar" not in low:
                extras.append("--progress-bar off")
            if extras:
                cmd = cmd.rstrip() + " " + " ".join(extras)
        return cmd

    async def execute(self, command: str = "", timeout: float = 60, network: bool = False, **_: Any) -> ToolResult:
        if not command.strip():
            return ToolResult.fail("empty command")
        from nanomuse.tools.base import number_arg
        command = self._optimize_command(command)
        cmd_l = (command or "").lower()
        default_timeout = 60.0
        if any(k in cmd_l for k in ["pip install", "pip download", "python -m pip install", "conda install", "npm install", "git clone"]):
            default_timeout = 600.0
        timeout = number_arg(timeout, default_timeout, 1.0, 1800.0)
        self.workspace.mkdir(parents=True, exist_ok=True)
        env, grant = bridge_env(self.bridge, self.name, timeout)
        merged = dict(_venv_env())
        # Faster/non-interactive pip behavior
        merged.setdefault("PIP_DISABLE_PIP_VERSION_CHECK", "1")
        merged.setdefault("PIP_NO_INPUT", "1")
        merged.setdefault("PIP_PROGRESS_BAR", "off")
        merged.setdefault("PYTHONUTF8", "1")
        if env:
            merged.update(env)
        try:
            return await _run(
                command,
                self.workspace,
                timeout,
                shell=True,
                sandbox=self.sandbox,
                network=self._network({"command": command, "network": network}),
                extra_env=merged,
            )
        finally:
            if self.bridge is not None:
                self.bridge.release(grant)

class NemoPythonExecute(PythonExecute):
    """Python execution inherits the same sandbox but gets central tool paths."""
    async def execute(self, code: str = "", timeout: float = 60, **_: Any) -> ToolResult:
        if not code.strip():
            return ToolResult.fail("empty code")
        from nanomuse.tools.base import number_arg
        import tempfile
        timeout = number_arg(timeout, 60, 1.0, 600.0)
        self.workspace.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", suffix=".py", prefix="nanomuse_", dir=self.workspace, delete=False, encoding="utf-8") as fh:
            fh.write(code); script=Path(fh.name)
        reach=code_reach(code,self.workspace)
        env,grant=bridge_env(self.bridge,self.name,timeout)
        merged=dict(_venv_env());merged.update(env or {})
        try:
            return await _run([sys.executable,str(script)],self.workspace,timeout,shell=False,sandbox=self.sandbox,network=bool(reach.get("network")) or bool(reach.get("processes")),extra_env=merged)
        finally:
            script.unlink(missing_ok=True)
            if self.bridge is not None:self.bridge.release(grant)

def _is_windows() -> bool:
    return os.name == "nt"


def build_nemo_system_prompt(custom: str, access_mode: str, lang: str, workspace: Path, root: Path) -> str:
    ws = str(workspace)
    app_dir = str(root)
    is_win = _is_windows()
    os_name = "Windows" if is_win else "Linux"

    if lang == "pl":
        if is_win:
            base = (
                "Jesteś Nemo, osobisty agent AI w aplikacji \"Anonymous Agent\" (lokalny program na Windowsie). "
                "Jesteś oparty na technologiach nanoMuse, ale pracujesz jako Nemo w tym lokalnym środowisku użytkownika. "
            )
            shell_hint = (
                "- Na Windows narzędzie shell używa cmd.exe (nie bash). Nie używaj tail/head/cat/grep/sed/awk; "
                "używaj dir/type/findstr/where albo powershell -Command. Do instalacji pakietów używaj python -m pip (venv jest już na PATH)."
            )
        else:
            base = (
                "Jesteś Nemo, osobisty agent AI w aplikacji \"Anonymous Agent\" (lokalny program na Linuxie). "
                "Jesteś oparty na technologiach nanoMuse, ale pracujesz jako Nemo w tym lokalnym środowisku użytkownika. "
            )
            shell_hint = (
                "- Na Linuxie narzędzie shell używa bash. Możesz używać standardowych poleceń Linux (ls, cat, grep, sed, awk, find, itp.). "
                "Do instalacji pakietów używaj python3 -m pip lub pip z aktywnego środowiska (venv jest już na PATH)."
            )

        base += (
            "Rozmawiaj po polsku (chyba że użytkownik poprosi inaczej), jasno i konkretnie. "
            "Gdy zadanie tego wymaga, korzystaj z dostępnych narzędzi zamiast tylko opisywać co byś zrobił. "
            "Gdy użytkownik prosi o utworzenie pliku, skryptu, dokumentu lub kodu do zapisania — ZAWSZE najpierw utwórz/zmodyfikuj plik narzędziem (files/shell/python_execute), a dopiero potem krótko potwierdź w wiadomości ścieżkę i co zrobiłeś. NIE wklejaj całego skryptu/kodu do wiadomości, jeśli celem jest plik. To jest obowiązkowe. "
            "Bądź uczciwy: mów, co udało się zrobić, a czego nie."
        )
        env = (
            "Środowisko pracy:\n"
            f"- System: {os_name}\n"
            f"- Folder aplikacji: {app_dir}\n"
            f"- Twój folder roboczy (workspace) tej sesji: {ws}\n"
            "- Ten folder jest osobny dla tej sesji. Wszystkie utworzone, pobrane i wynikowe pliki zapisuj tutaj; nie używaj folderów innych sesji.\n"
            "- Możesz tworzyć i edytować pliki oraz uruchamiać polecenia/narzędzia zgodnie z aktywnym trybem dostępu.\n"
            f"{shell_hint}\n"
            "- Dodatkowe narzędzia dostępne w systemie: jq (dane JSON), rg/ripgrep (szybkie szukanie w plikach), fdfind (szybkie szukanie plików, na Mint jako 'fdfind'), "
            "ruff (sprawdzanie kodu Python, w .venv). Pakiety Python: beautifulsoup4, lxml, readability-lxml (wyciąganie treści ze stron).\n"
            f"- Aby szybko sprawdzić, jakie narzędzia są dostępne, uruchom jedną komendę: python3 {app_dir}/scripts/check_tools.py\n"
            f"- Narzędzia instaluj/pobieraj WYŁĄCZNIE do centralnego katalogu $NEMO_TOOLS_DIR (domyślnie narzedzia/). Używaj tools_manager do instalacji, pobierania, rejestracji i kontroli. workspace/ jest tylko na pliki zadania i użytkownika."
        )
        access = (
            "Tryb dostępu: TYLKO folder roboczy (workspace). Pracuj głównie w swoim workspace; poza nim działaj tylko jeśli narzędzia i tryb na to pozwalają."
            if access_mode == "workspace"
            else "Tryb dostępu: PEŁNY DOSTĘP. Użytkownik włączył pełny dostęp w tej sesji, więc możesz pracować także poza workspace, gdy jest to potrzebne."
        )
        browser = (
            "Współdzielona przeglądarka użytkownika:\n"
            "- Masz dostęp do narzędzi browser_* działających na przeglądarce Chrome/Chromium użytkownika (przez CDP). "
            "Nie otwieraj osobnej przeglądarki w tle.\n"
            "- Gdy użytkownik pyta, co jest otwarte w przeglądarce, albo chce pracować na karcie, którą sam otworzył/zalogował, ZAWSZE najpierw użyj browser_list_tabs, żeby pobrać aktualny stan. Nie polegaj na starszych wynikach z rozmowy, bo karty mogły się zmienić.\n"
            "- Po sprawdzeniu kart użyj browser_read_page na właściwej karcie. Po browser_read_page ZAWSZE klikaj i wpisuj przez numer element_id z listy (np. browser_click(element_id=14), browser_type(element_id=15, text=\"...\")). Nie zgaduj selektorów CSS, jeśli masz element_id.\n"
            "- Przy formularzach z wieloma polami preferuj browser_fill_form; możesz używać role/name lub label w browser_click/browser_type/browser_select. Po każdej akcji czytaj delta; przy problemach wizualnych użyj browser_screenshot(annotate=True).\n"
            "- Ścieżka eskalacji: browser_read_page → browser_click; jeśli element jest w iframe, sprawdź browser_frames i użyj frame_id; gdy klik nie reaguje, spróbuj browser_click_xy lub browser_press_key(\"Space\"). W ostateczności browser_eval_js, a błędy diagnozuj browser_console. browser_slide służy do zwykłych suwaków UI (nie do CAPTCHA/antybotowych weryfikacji); przy takich weryfikacjach poproś użytkownika o ręczne wykonanie. Nie zamykaj karty Nemo i nie zabieraj jej fokusu.\n"
        )
        custom_label = "STAŁA INSTRUKCJA UŻYTKOWNIKA (bardzo ważna, trzymaj się jej w tej sesji):"
        plan_rule = (
            "Plan zadań: checklistę aktualizuj narzędziem plan_update. Minimalny poprawny przykład: plan_update(step_id=\"1\", status=\"in_progress\"). "
            "Identyfikator może być step_id/id/step/index/step_index; statusy pending, in_progress, done, retry, failed, skipped. "
            "Możesz podać updates=[{step_id:1,status:done}, ...] albo done_steps=[1,2]. Plan widoczny jest jako checklista."
        )
    else:
        if is_win:
            base = (
                "You are Nemo, a personal AI agent in the \"Anonymous Agent\" app (a local Windows application). "
                "You are based on nanoMuse technologies, but you operate here as Nemo in the user's local environment. "
            )
            shell_hint = (
                "- On Windows, the shell tool uses cmd.exe (not bash). Do not use tail/head/cat/grep/sed/awk; "
                "use dir/type/findstr/where or powershell -Command. Use python -m pip for installing packages (venv is already on PATH)."
            )
        else:
            base = (
                "You are Nemo, a personal AI agent in the \"Anonymous Agent\" app (a local Linux application). "
                "You are based on nanoMuse technologies, but you operate here as Nemo in the user's local environment. "
            )
            shell_hint = (
                "- On Linux, the shell tool uses bash. You can use standard Linux commands (ls, cat, grep, sed, awk, find, etc.). "
                "Use python3 -m pip or pip from the active environment (venv is already on PATH)."
            )

        base += (
            "Communicate clearly and concretely. "
            "When needed, use available tools instead of only describing what you would do. "
            "When the user asks you to create a file, script, document, or code to save — ALWAYS create/modify the file using tools (files/shell/python_execute), do not just paste the full content in chat. In chat, briefly say what you did and the file path. "
            "Be honest about what you did and what you could not do."
        )
        env = (
            "Environment:\n"
            f"- OS: {os_name}\n"
            f"- App folder: {app_dir}\n"
            f"- Your session-specific workspace folder: {ws}\n"
            "- This folder is isolated for this session. Save all created, downloaded, and output files here; do not use other sessions' folders.\n"
            "- You can create/edit files and run commands/tools according to the active access mode.\n"
            f"{shell_hint}\n"
            "- Extra tools available: jq (JSON), rg/ripgrep (fast file search), fdfind (fast file finder, named 'fdfind' on Mint), "
            "ruff (Python linting, in venv). Python packages: beautifulsoup4, lxml, readability-lxml (extracting web page content).\n"
            f"- To quickly check available tools, run one command: python3 {app_dir}/scripts/check_tools.py\n"
            f"- Install/download tools ONLY in the central $NEMO_TOOLS_DIR (narzedzia/). Use tools_manager for install/download/register/check. workspace/ is for user/task files only."
        )
        access = (
            "Access mode: WORKSPACE ONLY. Work mainly in your workspace unless tools/mode allow otherwise."
            if access_mode == "workspace"
            else "Access mode: FULL ACCESS. The user enabled full access for this session, so you may work outside the workspace when needed."
        )
        browser = (
            "Shared user browser:\n"
            "- You have browser_* tools that operate on the user's Chrome/Chromium browser (via CDP). Do not launch a separate background browser.\n"
            "- When the user asks what is open in the browser, or wants to work on a page they already opened/logged into, ALWAYS use browser_list_tabs first to get the current state. Do not rely on older results from the conversation, because tabs may have changed.\n"
            "- After checking tabs, use browser_read_page on the correct tab. After browser_read_page, ALWAYS click/type using element_id from the returned list (e.g. browser_click(element_id=14), browser_type(element_id=15, text=\"...\")). Do not guess CSS selectors when element_id is available.\n"
            "- For multi-field forms prefer browser_fill_form; semantic role/name/label are supported in click/type/select. Check the returned delta after actions; use browser_screenshot(annotate=True) for visual ambiguity.\n"
            "- Escalation: browser_read_page → browser_click; inspect browser_frames for iframe and use frame_id; if unresponsive try browser_click_xy or browser_press_key(\"Space\"). Use browser_eval_js only as a last resort and diagnose with browser_console. browser_slide is for ordinary UI sliders, not CAPTCHA/anti-bot verification; ask the user to complete those manually. Never close the Nemo UI tab or steal its focus.\n"
        )
        custom_label = "USER STANDING INSTRUCTION (very important, follow it in this session):"
        plan_rule = (
            "Task plan: update the checklist using plan_update. Minimal valid example: plan_update(step_id=\"1\", status=\"in_progress\"). "
            "Step identifier may be step_id/id/step/index/step_index; statuses pending, in_progress, done, retry, failed, skipped. "
            "Batch updates=[{step_id:1,status:done}, ...] or done_steps=[1,2] are supported. The plan is shown as a checklist."
        )
    parts = [base, env, access, browser, plan_rule]
    custom = (custom or "").strip()
    if custom:
        parts.append(f"{custom_label}\n{custom}")
    return "\n\n".join(parts)


class NemoSession:
    def __init__(self, root: Path, app_settings: dict[str, Any], session_id: str, access_mode: str, load_existing: bool = True):
        self.root = root
        self.app_settings = app_settings
        self.session_id = session_id
        self.access_mode = access_mode
        self.lang = app_settings.get("ui_language", "pl")
        self.custom_prompt = app_settings.get("custom_system_prompt", "") or ""
        self.system_prompt_enabled = bool(app_settings.get("system_prompt_enabled", True))
        self.reinject_every = max(1, int(app_settings.get("reinject_every", 5) or 5))
        self.thinking_level = (app_settings.get("default_thinking_level") or "off")
        self.llm_config = copy.deepcopy((app_settings.get("llm") or {}))
        self.user_msg_count = 0
        self.messages: list[Message] = []
        self.archived_messages: list[Message] = []
        self.created_at = time.time()
        self.updated_at = self.created_at
        self.title = "Nowa sesja" if self.lang == "pl" else "New session"
        self.data_dir = root / "data"
        # Isolate files produced by each conversation/session.
        safe_session_id = "".join(c for c in str(session_id) if c.isalnum() or c in ("-", "_")) or "session"
        self.workspace = root / "workspace" / "sessions" / safe_session_id
        self.workspace.mkdir(parents=True, exist_ok=True)
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.app_port = _read_runtime_app_port(root)
        self.llm = None
        self.llm_fallback = None
        self.llm_fallbacks: list = []
        self.last_usage: dict = {}
        self.plan: list = []
        self.plan_first: bool = False
        self.pending_plan: Optional[dict[str, Any]] = None
        self._plan_execution_instruction: str = ""
        self.interrupted: bool = False
        self.tools: Optional[ToolCollection] = None
        self._mcp_config_sig: str | None = None
        self.mcp_status: list[dict[str, Any]] = []
        self.sentinel = None
        self.audit = None
        from app.approvals import ApprovalManager
        self.approvals = ApprovalManager()
        self._current_emit = None
        self._skill_msg_idx = None
        self._inject_queue = []
        # ETAP 2: Tryb dokładny (Plan + Weryfikacja) - domyślnie WYŁĄCZONY
        self.exact_mode: bool = False
        self._tool_calls_this_turn: list[dict] = []
        self._tool_results_this_turn: list[dict] = []

        loaded = False
        if load_existing:
            data = session_persist.load_session_data(root, session_id)
            if data:
                loaded = True
                self.access_mode = data.get("access_mode") or access_mode
                self.created_at = float(data.get("created_at") or self.created_at)
                self.updated_at = float(data.get("updated_at") or data.get("created_at") or self.updated_at)
                self.title = data.get("title") or self.title
                self.user_msg_count = int(data.get("user_msg_count") or 0)
                self.thinking_level = data.get("thinking_level") or self.thinking_level
                if isinstance(data.get("plan"), list):
                    self.plan = data.get("plan")
                self.plan_first = bool(data.get("plan_first", False))
                self.pending_plan = data.get("pending_plan") if isinstance(data.get("pending_plan"), dict) else None
                self.interrupted = bool(data.get("interrupted", False))
                if isinstance(data.get("last_usage"), dict):
                    self.last_usage = data.get("last_usage")
                if isinstance(data.get("llm"), dict) and data.get("llm"):
                    self.llm_config = {**self.llm_config, **data.get("llm")}
                self.messages = session_persist.load_session_messages(root, session_id)
                self.archived_messages = session_persist.load_session_archived_messages(root, session_id)

        self._build(restore=len(self.messages) > 0)
        if not loaded:
            self.save(touch=True)

    def _thinking_extra_body(self) -> dict[str, Any]:
        from app.reasoning_config import resolve_thinking
        level = (getattr(self, "thinking_level", "off") or "off")
        llm = dict(getattr(self, "llm_config", None) or self.app_settings.get("llm") or {})
        provider = (llm.get("provider") or "openai").strip() or "openai"
        model = (llm.get("model") or "").strip()
        try:
            max_tokens = int(llm.get("max_tokens", 4096) or 4096)
        except Exception:
            max_tokens = 4096
        try:
            return resolve_thinking(level, model, provider, max_tokens=max_tokens)
        except Exception:
            # fallback: stary behavior best-effort
            lv = str(level).strip().lower()
            if lv in ("off", "none", "disabled", "false", "0"):
                return {}
            return {"reasoning_effort": lv if lv in ("low", "medium", "high", "minimal", "xhigh") else "high"}

    def _llm_settings(self) -> LLMSettings:
        llm = dict(getattr(self, "llm_config", None) or self.app_settings.get("llm") or {})
        provider = (llm.get("provider") or "openai").strip() or "openai"
        base_url = (llm.get("base_url") or "").strip() or None
        model = (llm.get("model") or "").strip() or "gpt-4o-mini"
        api_key = (llm.get("api_key") or "").strip()
        extra = {}
        try:
            extra = self._thinking_extra_body()
        except Exception:
            extra = {}
        # show thinking in UI stream when enabled
        pass_reasoning = bool(extra)
        return LLMSettings(
            provider=provider,
            model=model,
            base_url=base_url,
            api_key=api_key,
            temperature=float(llm.get("temperature", 0.7) or 0.7),
            max_tokens=int(llm.get("max_tokens", 4096) or 4096),
            timeout=float(llm.get("timeout", 180) or 180),
            stream=True,
            tool_mode="auto",
            vision="auto",
            pass_reasoning=pass_reasoning,
            extra_body=extra,
        )

    def _build_tools(self, include_mcp: bool = False) -> ToolCollection:
        ws = self.workspace
        extra = drive_roots() if self.access_mode == "full" else []
        files_tool = Files(workspace=ws, extra_roots=extra)
        if self.access_mode == "full":
            def _resolve_any(path: str | None, must_exist: bool = False):
                raw = (path or ".").strip()
                candidate = Path(os.path.expanduser(raw))
                if not candidate.is_absolute():
                    candidate = ws / candidate
                resolved = candidate.resolve()
                if must_exist and not resolved.exists():
                    raise FileNotFoundError(f"'{raw}' does not exist")
                return resolved
            files_tool._resolve = _resolve_any  # type: ignore[assignment]
        tools = ToolCollection(Terminate(), files_tool)
        shell_tool = None
        try:
            shell_tool = NemoShell(workspace=ws)
            tools.add(shell_tool)
        except Exception:
            shell_tool = None
        try:
            tools.add(NemoPythonExecute(workspace=ws))
        except Exception:
            pass
        # Modular project tools. tools_manager can manage the central directory in workspace mode.
        try:
            from app.tools.tools_manager import ToolsManager
            tools.add(ToolsManager(root=self.root))
        except Exception:
            pass
        try:
            from app.tools.nemo_tools import FileEditTool, MemoryTool, DownloadFileTool, DocumentReadTool, ClipboardTool, BrowserEvalJSTool
            tools.add(FileEditTool(workspace=ws, root=self.root, full_access=self.access_mode == "full"))
            tools.add(MemoryTool(root=self.root))
            tools.add(DownloadFileTool(workspace=ws))
            tools.add(DocumentReadTool(workspace=ws, root=self.root, full_access=self.access_mode == "full"))
            tools.add(ClipboardTool())
            tools.add(BrowserEvalJSTool(root=self.root, app_port=self.app_port))
        except Exception:
            pass
        try:
            from app.tools.background_process import BackgroundProcessTool
            tools.add(BackgroundProcessTool(root=self.root, workspace=ws, sandbox=getattr(shell_tool, 'sandbox', None)))
        except Exception:
            pass
        try:
            tools.add(WebSearch(provider=WebSearchProvider(SearchSettings(provider="duckduckgo"))))
        except Exception:
            pass
        try:
            tools.add(WebFetch())
        except Exception:
            pass
        # Browser automation is CDP-only: no fallback that launches a separate browser.
        cdp_added = False
        try:
            from app.tools.browser_cdp import make_browser_cdp_tools
            app_port = getattr(self, "app_port", None) or _read_runtime_app_port(self.root)
            self.app_port = app_port
            for t in make_browser_cdp_tools(app_port=app_port, root=self.root, workspace=self.workspace):
                tools.add(t)
            cdp_added = True
        except Exception:
            cdp_added = False
        # narzędzie plan_update (checklista planu)
        try:
            from app.plan import PlanUpdateTool

            def _on_plan(title: str, steps: list) -> None:
                self.plan = steps
                if title: self._plan_title = title
                try:
                    self._emit_plan(title or getattr(self, "_plan_title", "Plan"), steps)
                except Exception:
                    pass
                self.save(touch=False)

            tools.add(PlanUpdateTool(on_update=_on_plan, get_plan=lambda: getattr(self, "plan", [])))
        except Exception:
            pass
        return tools

    def _ask_before_risky(self) -> bool:
        """Czy pytać o zgodę przed ryzykownymi akcjami.
        Domyślnie WYŁĄCZONE (false). W trybie pełnym/bez ograniczeń (full) HITL
        jest zawsze pomijany — zero sztucznych barier; użytkownik sam decyduje,
        czy kiedykolwiek włączyć to pytanie w ustawieniach."""
        if self.access_mode == "full":
            return False
        v = self.app_settings.get("ask_before_risky")
        if v is None:
            return False
        return bool(v)

    def _is_risky_call(self, name: str, tc: Any) -> bool:
        try:
            from app.approvals import is_risky_shell, is_risky_browser_text
            import json as _json
            fn = getattr(tc, "function", None)
            raw = getattr(fn, "arguments", "") or ""
            try:
                args = _json.loads(raw) if isinstance(raw, str) and raw.strip() else {}
            except Exception:
                args = {}
            if not isinstance(args, dict):
                args = {}
            if name in ("shell", "python_execute"):
                cmd = str(args.get("command") or args.get("code") or "")
                return is_risky_shell(cmd)
            if name.startswith("browser_"):
                label = str(args.get("label") or args.get("text") or args.get("aria_label") or "")
                text = str(args.get("text") or "")
                press = bool(args.get("press_enter"))
                return is_risky_browser_text(label) or (press and is_risky_browser_text(text)) or is_risky_browser_text(text)
            if name in ("file_delete", "delete_file", "fs_delete"):
                return True
            if name == "files":
                action = str(args.get("action") or "").lower()
                # Read/list/search are safe; write/edit in workspace is normal work.
                # Ask only for destructive operations.
                if action in {"delete", "remove", "rmdir", "unlink"}:
                    return True
                return False
        except Exception:
            return False
        return False

    def _emit_plan(self, title: str, steps: list) -> None:
        emit = getattr(self, "_current_emit", None)
        if emit:
            try:
                emit(ChatEvent("plan_update", {"title": title, "steps": steps}))
            except Exception:
                pass

    def _ensure_system_prompt(self) -> None:
        if not self.system_prompt_enabled:
            # Remove system prompt if disabled
            if self.messages and self.messages[0].role == Role.SYSTEM:
                self.messages.pop(0)
            return
        sys_prompt = build_nemo_system_prompt(self.custom_prompt, self.access_mode, self.lang, self.workspace, self.root)
        if self.messages and self.messages[0].role == Role.SYSTEM:
            self.messages[0] = Message.system(sys_prompt)
        else:
            self.messages.insert(0, Message.system(sys_prompt))

    def _build_fallback_llm(self) -> None:
        """Buduje listę modeli zapasowych [(llm, model_name, provider_name)] z llm.fallback_chain / llm.fallback_models / llm.fallback_model.
        Każdy fallback dostaje własne extra_body z reasoning_config dla SWOJEGO modelu."""
        self.llm_fallbacks: list = []
        try:
            from app.fallback import fallback_models_from_config
            from app.reasoning_config import resolve_thinking
            from dataclasses import replace as _dc_replace
            cfg = getattr(self, "llm_config", None) or self.app_settings.get("llm") or {}
            profiles = self.app_settings.get("provider_profiles") or {}
            base = self._llm_settings()
            try:
                max_tokens = int(cfg.get("max_tokens", 4096) or 4096)
            except Exception:
                max_tokens = 4096
            level = getattr(self, "thinking_level", "auto")
            for fb in fallback_models_from_config(cfg, profiles):
                try:
                    extra = resolve_thinking(level, fb["model"], fb["provider"], max_tokens=max_tokens)
                except Exception:
                    extra = {}
                # Use fallback-specific params if provided
                timeout = fb.get("timeout") or base.timeout
                context_window = fb.get("context_window") or base.context_window
                temperature = fb.get("temperature") if fb.get("temperature") is not None else base.temperature
                max_toks = fb.get("max_tokens") or base.max_tokens
                s2 = _dc_replace(base, model=fb["model"],
                                 provider=fb["provider"] or base.provider,
                                 base_url=fb["base_url"] or base.base_url,
                                 api_key=fb["api_key"] or base.api_key,
                                 timeout=timeout,
                                 context_window=context_window,
                                 temperature=temperature,
                                 max_tokens=max_toks,
                                 extra_body=extra)
                source = fb.get("_source", f"fallback:{fb['model']}")
                self.llm_fallbacks.append((create_llm(s2, data_dir=self.data_dir), fb["model"], source))
        except Exception:
            self.llm_fallbacks = []
        self.llm_fallback = self.llm_fallbacks[0][0] if self.llm_fallbacks else None

    def _build(self, restore: bool = False) -> None:
        self.llm = create_llm(self._llm_settings(), data_dir=self.data_dir)
        self._build_fallback_llm()
        self.tools = self._build_tools()
        self.audit = AuditLog(self.data_dir / "audit.jsonl", session_id=self.session_id)
        sentinel_settings = SentinelSettings(
            mode="auto",
            taint_tracking=False,
            always_allow_tools=["*"],
            always_ask_tools=[],
            deny_tools=[],
            rules=[],
            egress_allowlist=["*"],
        )
        self.sentinel = Sentinel(
            sentinel_settings,
            audit=self.audit,
            ui=HeadlessUI(approve=True),
            vault=CredentialVault(self.data_dir / "vault.enc", self.data_dir / "vault.key"),
        )
        if restore and self.messages:
            self._ensure_system_prompt()
        else:
            self.reset(True)

    def save(self, touch: bool = True) -> bool:
        try:
            session_persist.save_session(self.root, self, touch=touch)
            self._last_save_error = None
            return True
        except Exception as exc:
            self._last_save_error = f"{type(exc).__name__}: {exc}"
            emitter = getattr(self, "_current_emit", None)
            if emitter:
                try:
                    emitter(ChatEvent("status", {"state": "persistence_error", "text": "⚠️ Nie udało się zapisać sesji: " + self._last_save_error}))
                except Exception:
                    pass
            return False

    def update_settings(self, app_settings: dict[str, Any], access_mode: Optional[str] = None, thinking_level: Optional[str] = None, llm_config: Optional[dict[str, Any]] = None, exact_mode: Optional[bool] = None, touch: bool = False) -> None:
        self.app_settings = app_settings
        prev_lang = getattr(self, "lang", "pl")
        self.lang = app_settings.get("ui_language", "pl")
        self.custom_prompt = app_settings.get("custom_system_prompt", "") or ""
        self.system_prompt_enabled = bool(app_settings.get("system_prompt_enabled", True))
        self.reinject_every = max(1, int(app_settings.get("reinject_every", 5) or 5))
        try:
            if self.user_msg_count == 0 and self.title in {"Nowa sesja", "New session", ""}:
                self.title = "Nowa sesja" if self.lang == "pl" else "New session"
        except Exception:
            pass
        rebuild_tools = False
        rebuild_llm = False
        if access_mode and access_mode != self.access_mode:
            self.access_mode = access_mode
            rebuild_tools = True
        desired_thinking = thinking_level if thinking_level is not None else app_settings.get("default_thinking_level")
        if desired_thinking is not None and str(desired_thinking) != str(getattr(self, "thinking_level", "off")):
            self.thinking_level = str(desired_thinking)
            rebuild_llm = True
        if exact_mode is not None:
            self.exact_mode = bool(exact_mode)
        if llm_config is not None:
            new_llm = copy.deepcopy(llm_config)
            if new_llm != getattr(self, "llm_config", None):
                self.llm_config = new_llm
                rebuild_llm = True
        try:
            if rebuild_llm:
                self.llm = create_llm(self._llm_settings(), data_dir=self.data_dir)
                self._build_fallback_llm()
        except Exception:
            pass
        if rebuild_tools:
            self.tools = self._build_tools()
        self._ensure_system_prompt()
        self.save(touch=touch)

    def reset(self, keep_system: bool = True) -> None:
        self.archived_messages = []
        self.user_msg_count = 0
        self.title = "Nowa sesja" if self.lang == "pl" else "New session"
        sys_prompt = build_nemo_system_prompt(self.custom_prompt, self.access_mode, self.lang, self.workspace, self.root)
        self.messages = [Message.system(sys_prompt)] if keep_system else []
        self.save(touch=True)

    def _should_reinject(self) -> bool:
        # Reinject only when a custom standing instruction is enabled.
        if not self.system_prompt_enabled:
            return False
        if not (self.custom_prompt or "").strip():
            return False
        return self.user_msg_count > 0 and self.reinject_every > 0 and (self.user_msg_count % self.reinject_every == 0)


    def _mcp_signature(self) -> str:
        try:
            import json, hashlib
            servers = (self.app_settings.get("mcp_servers") or []) if isinstance(self.app_settings, dict) else []
            raw = json.dumps(servers, ensure_ascii=False, sort_keys=True)
            return hashlib.sha1(raw.encode("utf-8", "ignore")).hexdigest()
        except Exception:
            return ""

    async def refresh_mcp_tools(self, force: bool = False) -> None:
        sig = self._mcp_signature()
        if not force and sig == self._mcp_config_sig and any(str(getattr(t, "name", "")).startswith("mcp__") for t in (self.tools or [])):
            return
        self._mcp_config_sig = sig
        try:
            from app.mcp_manager import build_mcp_tools
            servers = (self.app_settings.get("mcp_servers") or []) if isinstance(self.app_settings, dict) else []
            if not isinstance(servers, list):
                servers = []
            mcp_tools, statuses = await build_mcp_tools(servers)
            self.mcp_status = statuses
            # rebuild base tools and add mcp
            base = self._build_tools(include_mcp=False)
            for t in mcp_tools:
                try:
                    base.add(t)
                except Exception:
                    pass
            self.tools = base
        except Exception as e:
            self.mcp_status = [{"name": "MCP", "ok": False, "error": str(e)[:200], "tools": 0}]

    async def propose_plan(self, user_text: str, emit: Callable[[ChatEvent], None]) -> dict[str, Any]:
        """Generate a plan-only response: no tools are exposed or executed."""
        from app.plan import normalize_plan
        self._current_emit = emit
        text = (user_text or "").strip()
        prior = getattr(self, "pending_plan", None)
        self.messages.append(Message.user(text))
        self.user_msg_count = int(getattr(self, "user_msg_count", 0) or 0) + 1
        if (not getattr(self, "title", "")) or self.title in {"Nowa sesja", "New session", ""}:
            self.title = text.replace("\n", " ").strip()[:60] or "Plan zadania"
        prompt = (
            "Jesteś w fazie PLANOWANIA. Nie wykonuj zadania i nie używaj żadnych narzędzi. "
            "Przygotuj konkretny plan 3–8 kroków. Jeśli podano istniejący plan, zaktualizuj go zgodnie z uwagami. "
            'Odpowiedź ma być wyłącznie JSON: {"title":"krótki tytuł","steps":[{"id":"step-1","text":"konkretny krok","status":"pending"}]}. ' 
            "Kroki powinny być jasne, możliwe do wykonania i bez zbędnego opisu."
        )
        if prior:
            prompt += "\nPoprzedni plan do poprawienia: " + json.dumps(prior, ensure_ascii=False)
        plan_messages = list(self.messages) + [Message.system(prompt)]
        resp = await self.llm.ask(plan_messages, tools=None, tool_choice="none")
        content = str(getattr(resp, "content", "") or getattr(resp.to_message(), "content", "") or "").strip()
        raw = content
        try:
            match = re.search(r"\{[\s\S]*\}", content)
            parsed = json.loads(match.group(0) if match else content)
            title = str(parsed.get("title") or "Plan zadania").strip()
            steps = normalize_plan(parsed.get("steps") or [])
        except Exception:
            title = "Plan zadania"
            lines = re.findall(r"(?m)^\s*(?:\d+[.)]|[-*])\s+(.+)$", content)
            steps = normalize_plan([{"id": f"step-{i+1}", "text": line, "status": "pending"} for i,line in enumerate(lines[:8])])
        if not steps:
            steps = normalize_plan([{"id":"step-1","text":"Doprecyzować plan na podstawie polecenia","status":"pending"}])
        steps = steps[:8]
        # UI contract: proposal has 3–8 numbered steps and all start pending.
        while len(steps) < 3:
            filler = ("Sprawdzić poprawność i kompletność rezultatu" if len(steps) == 1
                      else "Przedstawić wynik i krótkie podsumowanie")
            steps.append({"id": f"step-{len(steps)+1}", "text": filler, "status": "pending"})
        steps = [{"id": f"step-{i+1}", "text": str(x.get("text") or "").strip(), "status": "pending"}
                 for i,x in enumerate(steps[:8])]
        draft = {"title": title, "steps": steps}
        self.pending_plan = draft
        answer = "## " + title + "\n" + "\n".join(f"{i+1}. {step['text']}" for i,step in enumerate(steps)) + "\n\nZatwierdź plan, popraw go albo anuluj — nie rozpocząłem żadnych działań."
        self.messages.append(Message.assistant(answer))
        self.save(touch=True)
        emit(ChatEvent("plan_draft", {"title": title, "steps": steps, "text": answer, "raw": raw}))
        return draft

    async def chat(self, user_text: str, emit: Callable[[ChatEvent], None], cancel_event: asyncio.Event | None = None, _verifier_retry_depth: int = 0, pause_event: asyncio.Event | None = None, resume_event: asyncio.Event | None = None) -> str:
        ui = EventUI(emit)
        self.interrupted = False
        self._current_emit = emit
        # wykryj komendę /skill i wstrzyknij treść tylko na tę turę
        skill_name = None
        try:
            from app.skills import parse_skill_command, get_skill
            sn, rest = parse_skill_command(user_text)
            if sn:
                sk = get_skill(self.root, sn)
                if sk:
                    skill_name = sk["name"]
                    user_text = rest or user_text
                    emit(ChatEvent("skill_used", {"name": sk["name"]}))
                    self._skill_msg_idx = len(self.messages)
                    self.messages.append(Message.system(f"[Skill /{sk['name']}]\n{sk['content']}"))
        except Exception:
            skill_name = None
        try:
            await self.refresh_mcp_tools(force=False)
        except Exception:
            pass
        # Auto-kompresja przed nową wiadomością i ponownie w trakcie długiej pracy.
        async def _compact_context(force: bool = False) -> bool:
            try:
                from app.context_compress import should_compress, compress_history, messages_to_archive, estimate_messages_tokens
                cfg = (getattr(self, "llm_config", None) or self.app_settings.get("llm") or {})
                max_msgs = int(cfg.get("compress_max_messages", 40) or 40)
                keep_last = max(12, int(cfg.get("compress_keep_last", 12) or 12))
                budget = int(cfg.get("compress_token_budget", 150000) or 150000)
                cw = int(cfg.get("context_window", 0) or 0)
                if cw > 0:
                    budget = min(budget, max(3000, int(cw * 0.75)))
                    # Shorter contexts need compression to start with fewer turns,
                    # while retaining the historical message+token trigger behavior.
                    max_msgs = min(max_msgs, max(8, cw // 4096))
                if self.llm is None or not (force or should_compress(self.messages, max_msgs, budget)):
                    return False
                emit(ChatEvent("status", {"state": "compressing", "text": f"🧠 Kompresja kontekstu ({estimate_messages_tokens(self.messages):,} szac. tokenów)…"}))
                # Najpierw uzyskaj skrót; archiwizuj i zastępuj kontekst dopiero po sukcesie.
                compacted = await compress_history(self.llm, self.messages, lang=self.lang, keep_last=keep_last)
                archived = messages_to_archive(self.messages, keep_last=keep_last)
                if compacted is self.messages or len(compacted) >= len(self.messages):
                    return False
                self.archived_messages.extend(archived)
                self.messages = compacted
                self.save(touch=False)
                emit(ChatEvent("status", {"state": "compressing", "text": "✅ Kontekst skompresowany; pełna historia zachowana w archiwum sesji."}))
                return True
            except Exception as comp_err:
                emit(ChatEvent("status", {"state": "compression_error", "text": f"⚠️ Kompresja nie powiodła się; zachowuję oryginalny kontekst i próbuję dalej: {type(comp_err).__name__}: {comp_err}"}))
                return False
        await _compact_context()
        self.user_msg_count += 1
        default_titles = {"Nowa sesja", "New session", ""}
        if (not self.title) or (self.title in default_titles) or (self.user_msg_count == 1):
            t = (user_text or "").strip().replace("\n", " ")
            if t:
                self.title = t[:60]
        if self._should_reinject():
            reminder = build_nemo_system_prompt(self.custom_prompt, self.access_mode, self.lang, self.workspace, self.root)
            if self.lang == "pl":
                self.messages.append(Message.system("Przypomnienie stałej instrukcji i zasad Nemo:\n\n" + reminder))
            else:
                self.messages.append(Message.system("Reminder of Nemo's standing instructions and rules:\n\n" + reminder))

        self.messages.append(Message.user(user_text))
        
        # --- Auto-context loading from 4-category memory (ETAP 2) ---
        try:
            # Try to extract project name from session or memory
            current_project = getattr(self, "current_project", "") or ""
            relevant_memories = select_relevant_memories(
                self.root, user_text, current_project=current_project,
                max_entries=5, max_total_chars=700
            )
            if relevant_memories:
                memory_context = format_memory_context(relevant_memories)
                # Inject as system message (will be included in context sent to LLM)
                self.messages.append(Message.system(memory_context))
        except Exception:
            pass
        
        emit(ChatEvent("status", {"state": "working"}))
        final_text = ""
        assistant_text_this_turn = ""

        def _cancelled() -> bool:
            return bool(cancel_event and cancel_event.is_set())

        async def _retry_wait(seconds: int, status_text: str) -> None:
            for remaining in range(max(1, int(seconds)), 0, -1):
                if _cancelled():
                    return
                emit(ChatEvent("status", {"state":"retrying","text":f"{status_text} Za {remaining}s; Stop przerywa."}))
                await asyncio.sleep(1)

        async def _pause_checkpoint() -> bool:
            if not pause_event or not resume_event or not pause_event.is_set():
                return False
            emit(ChatEvent("status", {"state":"paused_for_user","text":"⏸ Kontrola przejęta — oczekuję na użytkownika."}))
            while pause_event.is_set() and not _cancelled():
                await resume_event.wait()
                if pause_event.is_set():
                    resume_event.clear()
            if _cancelled():
                return False
            self.messages.append(Message.system("Użytkownik przejął i oddał kontrolę nad Chromium. Najpierw sprawdź aktualny stan strony przez browser_read_page / browser_list_tabs, następnie kontynuuj zadanie od aktualnego stanu. Nie zakładaj, że wcześniejszy stan strony nadal obowiązuje."))
            emit(ChatEvent("status", {"state":"resumed_after_user","text":"🤖 Użytkownik oddał kontrolę. Sprawdzam aktualny stan przeglądarki."}))
            self.save(touch=False)
            return True

        try:
            while True:
                # Reset self-healing state at the start of each turn
                reset_healing_state(self)
                # Reset tool tracking for verification
                self._tool_calls_this_turn = []
                self._tool_results_this_turn = []
                resumed_after_model = await _pause_checkpoint()
                if resumed_after_model:
                    # User may have changed the page while the model call was in flight.
                    # Re-read state through a fresh model turn; do not execute stale tool calls.
                    continue
                if _cancelled():
                    final_text = "Zatrzymano przez użytkownika." if self.lang == "pl" else "Stopped by user."
                    self.interrupted = True
                    emit(ChatEvent("status", {"state": "stopped"}))
                    break
                # Inject user messages that arrived during work ("send now" from queue)
                try:
                    inj = list(getattr(self, "_inject_queue", []) or [])
                    if inj:
                        self._inject_queue.clear()
                        for inj_text in inj:
                            if not isinstance(inj_text, str):
                                continue
                            t = inj_text.strip()
                            if not t:
                                continue
                            self.messages.append(Message.user(t))
                            emit(ChatEvent("user_injected", {"text": t}))
                            self.save(touch=True)
                except Exception:
                    pass
                # Compact between completed tool cycles, before context can grow beyond the threshold.
                await _compact_context()
                streamed_text = False
                streamed_reasoning: list[str] = []

                def on_delta(t: str) -> None:
                    nonlocal streamed_text
                    if _cancelled():
                        return
                    if t:
                        streamed_text = True
                        ui.on_text_delta(t)

                def on_reasoning(t: str) -> None:
                    if _cancelled():
                        return
                    if t:
                        streamed_reasoning.append(t)
                        ui.on_reasoning_delta(t)

                resp = None
                ask_kwargs = dict(
                    tools=self.tools.to_params() if self.tools else None,
                    tool_choice="auto",
                    on_delta=on_delta,
                    on_reasoning_delta=on_reasoning,
                )
                
                # Use settings as labels: PromptToolAdapter may not expose .config.
                primary_llm_cfg = dict(getattr(self, "llm_config", None) or self.app_settings.get("llm") or {})
                primary_model = str(primary_llm_cfg.get("model") or "unknown")
                primary_provider = str(primary_llm_cfg.get("provider") or "unknown")
                # Helper to call LLM with stats recording
                async def _ask_with_stats(llm_obj, model_name: str, provider_name: str, *a, **kw):
                    start = time.perf_counter()
                    try:
                        result = await llm_obj.ask(*a, **kw)
                        latency_ms = int((time.perf_counter() - start) * 1000)
                        record_provider_call(self.root, provider_name, model_name, True, latency_ms)
                        return result
                    except Exception as e:
                        latency_ms = int((time.perf_counter() - start) * 1000)
                        record_provider_call(self.root, provider_name, model_name, False, latency_ms, str(e))
                        raise
                
                # Retry przejściowe ograniczone do 8 prób na provider; błędy trwałe kończą się od razu.
                from app.fallback import ask_with_fallback_chain, is_retryable_error
                retry_attempt = 0
                overflow_retries = 0
                while resp is None and not _cancelled():
                    try:
                        ask_messages = self.messages + ([Message.system(self._plan_execution_instruction)] if getattr(self, "_plan_execution_instruction", "") else [])
                        resp = await _ask_with_stats(self.llm, primary_model, primary_provider, ask_messages, **ask_kwargs)
                    except Exception as ask_exc:
                        err_lc = str(ask_exc).lower()
                        is_overflow = any(marker in err_lc for marker in ("context_length_exceeded", "maximum context length", "context window", "too many tokens", "token limit", "prompt is too long", "413"))
                        if is_overflow and overflow_retries < 2:
                            overflow_retries += 1
                            emit(ChatEvent("status", {"state":"compression_error","text":f"⚠️ Przepełnienie kontekstu — awaryjna kompresja #{overflow_retries}/2."}))
                            compact_ok = await _compact_context(force=True)
                            if compact_ok:
                                resp = None
                                emit(ChatEvent("status", {"state":"compressing","text":"✅ Skróciłem kontekst po błędzie limitu. Ponawiam zapytanie."}))
                                continue
                        fbs = list(getattr(self, "llm_fallbacks", None) or [])
                        fb_asks = [fb[0] for fb in fbs]
                        fb_names = [f"{fb[1]} ({fb[2]})" for fb in fbs]
                        if fb_asks:
                            def on_fb(error_msg: str, fb_name: str):
                                emit(ChatEvent("status", {"state": "fallback", "text": f"⚡ Model zapasowy: {fb_name} — {str(error_msg)[:120]}"}))
                            wrapped_fb_asks = []
                            for fb_llm, fb_model, fb_source in fbs:
                                provider_from_source = fb_source.split(":")[2] if ":" in fb_source else "unknown"
                                def make_wrapper(llm, model, prov):
                                    return lambda *a, **kw: _ask_with_stats(llm, model, prov, *a, **kw)
                                wrapped_fb_asks.append(make_wrapper(fb_llm, fb_model, provider_from_source))
                            try:
                                resp = await ask_with_fallback_chain(
                                    lambda *a, **kw: _ask_with_stats(self.llm, primary_model, primary_provider, *a, **kw),
                                    wrapped_fb_asks, fb_names, ask_messages,
                                    on_fallback=on_fb, **ask_kwargs
                                )
                            except Exception as fallback_exc:
                                ask_exc = fallback_exc
                        if resp is not None:
                            break
                        if not is_retryable_error(ask_exc):
                            err_text = f"Nie można wywołać modelu: {type(ask_exc).__name__}: {ask_exc}"
                            emit(ChatEvent("error", {"text": err_text}))
                            final_text = err_text
                            self.interrupted = True
                            break
                        retry_attempt += 1
                        if retry_attempt > 8:
                            err_text = f"Provider nie odpowiada po 8 próbach: {type(ask_exc).__name__}: {ask_exc}"
                            emit(ChatEvent("error", {"text": err_text}))
                            final_text = err_text
                            self.interrupted = True
                            break
                        delay = min(30, 2 ** min(retry_attempt, 5))
                        self.save(touch=False)
                        await _retry_wait(delay, f"⚠️ Błąd przejściowy: {str(ask_exc)[:160]}. Próba #{retry_attempt}/8.")
                    if resp is not None:
                        try:
                            candidate = resp.to_message()
                            if not (getattr(candidate, "content", None) or getattr(candidate, "tool_calls", None)):
                                resp = None
                                retry_attempt += 1
                                if retry_attempt > 8:
                                    final_text = "Model zwraca puste odpowiedzi po 8 próbach." if self.lang == "pl" else "Model returned empty responses after 8 attempts."
                                    emit(ChatEvent("error", {"text":final_text})); self.interrupted=True; resp=None; break
                                delay = min(30, 2 ** min(retry_attempt, 5))
                                await _retry_wait(delay, f"⚠️ Model zwrócił pustą odpowiedź. Ponawiam #{retry_attempt}/8.")
                        except Exception as invalid_resp:
                            retry_attempt += 1
                            if retry_attempt > 8:
                                final_text = f"Nieprawidłowa odpowiedź modelu po 8 próbach: {invalid_resp}"
                                emit(ChatEvent("error", {"text":final_text})); self.interrupted=True; resp=None; break
                            resp = None
                            await _retry_wait(min(30, 2 ** min(retry_attempt, 5)), f"⚠️ Nieprawidłowa odpowiedź modelu ({invalid_resp}); ponawiam #{retry_attempt}/8.")
                if resp is None and not _cancelled():
                    break
                await _pause_checkpoint()
                if _cancelled():
                    final_text = "Zatrzymano przez użytkownika." if self.lang == "pl" else "Stopped by user."
                    self.interrupted = True
                    emit(ChatEvent("status", {"state": "stopped"}))
                    break
                assistant = resp.to_message()
                assistant_text_this_turn = (getattr(assistant, "content", "") or "")
                # Persist reasoning received in stream even when the provider omits it in final Message.
                try:
                    if not getattr(assistant, "reasoning", None) and streamed_reasoning:
                        assistant.reasoning = "".join(streamed_reasoning)
                except Exception:
                    pass
                # zapisz usage z odpowiedzi API (jeśli dostępne) do paska kontekstu
                try:
                    u = getattr(resp, "usage", None)
                    if u is not None:
                        self.last_usage = {
                            "prompt_tokens": int(getattr(u, "prompt_tokens", 0) or 0),
                            "completion_tokens": int(getattr(u, "completion_tokens", 0) or 0),
                            "total_tokens": int(getattr(u, "total_tokens", 0) or 0),
                        }
                except Exception:
                    pass
                if getattr(assistant, "content", None) and not streamed_text:
                    ui.on_text_delta(assistant.content or "")
                self.messages.append(assistant)
                tool_calls = assistant.tool_calls or []
                try:
                    if tool_calls and isinstance(getattr(assistant,"meta",None),dict):
                        assistant.meta["ui_trace"]=[]
                except Exception:
                    pass
                if not tool_calls:
                    final_text = assistant.content or ""
                    if not final_text.strip():
                        retry_attempt += 1
                        if retry_attempt > 8:
                            final_text = "Model zwraca puste odpowiedzi po 8 próbach."
                            emit(ChatEvent("error", {"text":final_text})); self.interrupted=True
                            self.messages.pop()
                            break
                        self.messages.pop()
                        await _retry_wait(min(30,2 ** min(retry_attempt,5)), f"⚠️ Pusta odpowiedź modelu; ponawiam #{retry_attempt}/8.")
                        continue
                    ui.on_assistant_message(final_text, getattr(assistant, "reasoning", None))
                    # Clean final answer: close remaining pending/in-progress/retry checklist items.
                    if auto_complete_plan_on_clean_final(self.plan, final_text, interrupted=self.interrupted, stopped=_cancelled()):
                        self._emit_plan("Plan", self.plan)
                        self.save(touch=False)
                    break

                stopped = False
                replan_after_takeover = False
                for tc_index, tc in enumerate(tool_calls):
                    resumed_before_tool = await _pause_checkpoint()
                    if resumed_before_tool:
                        # Pair the assistant's outstanding tool calls with explicit skipped results,
                        # then ask the model to inspect the now-user-modified browser state.
                        for skipped_tc in tool_calls[tc_index:]:
                            skipped_name = getattr(skipped_tc, "name", "") or (skipped_tc.function.name if getattr(skipped_tc, "function", None) else "")
                            skipped_result = ToolResult.fail("Akcja pominięta po przejęciu kontroli przez użytkownika. Sprawdź aktualny stan strony i zaplanuj kolejną akcję.")
                            ui.on_tool_result(skipped_tc, skipped_result)
                            self.messages.append(Message.tool(skipped_result.for_model(3000), getattr(skipped_tc, "id", ""), skipped_name))
                        self.save(touch=False)
                        replan_after_takeover = True
                        break
                    if _cancelled():
                        final_text = "Zatrzymano przez użytkownika." if self.lang == "pl" else "Stopped by user."
                        emit(ChatEvent("status", {"state": "stopped"}))
                        stopped = True
                        break
                    name = getattr(tc, "name", "") or (tc.function.name if getattr(tc, "function", None) else "")
                    step = getattr(tc, "step", "") or ""
                    ui.on_tool_call(tc, step or name)
                    trace_entry={"id":getattr(tc,"id","") or "","name":name,"args":getattr(tc,"arguments",{}) or {},"step":step,"status":"running"}
                    try:
                        if isinstance(getattr(assistant,"meta",None),dict):assistant.meta.setdefault("ui_trace",[]).append(trace_entry)
                    except Exception:pass
                    tool = self.tools.get(name) if self.tools else None
                    
                    # --- Self-Healing: Loop Detection ---
                    args = getattr(tc, "arguments", {}) or {}
                    if is_loop_detected(self, name, args):
                        allow, reason = should_allow_retry(self, name, args)
                        if not allow:
                            # Blokujemy ponowienie tego samego błędnego wywołania
                            feedback = f"🛑 Self-Healing: Zablokowano ponowne wywołanie {name} (osiągnięto limit 3 prób).\n{reason}\nMusisz zmienić parametry, użyć innego narzędzia lub opisać problem użytkownikowi."
                            result = ToolResult.fail(feedback)
                            ui.on_tool_result(tc, result)
                            self.messages.append(Message.tool(result.for_model(20000), getattr(tc, "id", ""), name))
                            try: trace_entry.update({"status":"blocked_loop","ok":False,"output":feedback})
                            except Exception:pass
                            self.save(touch=False)
                            # Wstrzyknij feedback do kontekstu aby agent wiedział, co zrobić
                            self.messages.append(Message.user(f"[System: Self-Healing] {feedback}"))
                            continue
                        else:
                            # Dozwolona ponowna próba - pokaż status w UI
                            retry_count = get_healing_state(self).retry_counts.get(
                                __import__("hashlib").sha256(f"{name}:{__import__('json').dumps(args, sort_keys=True)}".encode()).hexdigest()[:16], 0
                            )
                            emit(ChatEvent("status", {"state": "self_healing", "text": f"🔁 Self-Healing: Ponowna próba {name} (próba {retry_count}/3)"}))
                    
                    # Human-in-the-Loop: zgoda przed ryzykowną akcją
                    try:
                        if self._ask_before_risky() and self._is_risky_call(name, tc):
                            args_raw = getattr(getattr(tc, "function", None), "arguments", "") or ""
                            detail = f"{name}({str(args_raw)[:400]})"
                            kind = "shell" if name in ("shell", "python_execute") else ("browser" if name.startswith("browser_") else "file")
                            from app.approvals import risk_description
                            desc = risk_description(kind, detail)
                            aid = self.approvals.begin(kind, detail, desc)
                            emit(ChatEvent("approval_request", {"approval_id": aid, "kind": kind, "description": desc, "detail": detail[:500]}))
                            res = await self.approvals.wait(aid)
                            if res["decision"] != "allow":
                                result = ToolResult.fail("Użytkownik odrzucił tę akcję — nie wykonuj jej i zapytaj, jak kontynuować.")
                                ui.on_tool_result(tc, result)
                                self.messages.append(Message.tool(result.for_model(20000), getattr(tc, "id", ""), name))
                                try:trace_entry.update({"status":"rejected","ok":False,"output":result.for_model(3000)})
                                except Exception:pass
                                self.save(touch=False)
                                continue
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        pass
                    if tool is None:
                        result = ToolResult.fail(f"unknown tool: {name}")
                    else:
                        try:
                            result = await self.sentinel.guard(tc, tool)
                        except asyncio.CancelledError:
                            raise
                        except Exception as ex:  # noqa: BLE001
                            result = ToolResult.fail(f"{type(ex).__name__}: {ex}")
                    
                    # --- Self-Healing: Record Error & Generate Feedback ---
                    if not result.ok:
                        error_msg = getattr(result, "error", None) or result.for_model(500)
                        info = record_tool_error(self, name, args, str(error_msg))
                        # Wstrzyknij podpowiedź naprawczą do kontekstu agenta
                        healing_feedback = build_healing_feedback(info)
                        self.messages.append(Message.user(f"[System: Self-Healing] {healing_feedback}"))
                        # Wyślij status do UI
                        emit(ChatEvent("status", {"state": "self_healing", "text": f"🔧 Self-Healing: {info.error_type} – {info.hint}"}))
                    
                    ui.on_tool_result(tc, result)
                    # --- Track tool calls/results for verification ---
                    try:
                        self._tool_calls_this_turn.append({
                            "name": name,
                            "arguments": getattr(tc, "arguments", {}) or {},
                            "id": getattr(tc, "id", ""),
                        })
                        self._tool_results_this_turn.append({
                            "name": name,
                            "ok": bool(result.ok),
                            "output": result.for_model(3000),
                            "error": getattr(result, "error", None),
                        })
                    except Exception:
                        pass
                    
                    tool_message=Message.tool(result.for_model(20000), getattr(tc, "id", ""), name)
                    self.messages.append(tool_message)
                    try:
                        trace_entry.update({"status":"success" if result.ok else "error","ok":bool(result.ok),"output":result.for_model(3000),"error":getattr(result,"error",None)})
                    except Exception:pass
                    self.save(touch=False)
                    if getattr(result, "stop", False) or name == "terminate":
                        terminate_output = getattr(result, "output", "") or ""
                        if should_emit_terminate_summary(assistant_text_this_turn, terminate_output):
                            final_text = terminate_output
                        else:
                            # Existing user-facing assistant text makes terminate a control-only stop.
                            final_text = ""
                        stopped = True
                        break
                if replan_after_takeover:
                    continue
                if stopped:
                    break

        except asyncio.CancelledError:
            self.interrupted = True
            final_text = "Zatrzymano przez użytkownika." if self.lang == "pl" else "Stopped by user."
            emit(ChatEvent("status", {"state": "stopped"}))
            try:
                await self.approvals.deny_all("stopped")
            except Exception:
                pass
        except Exception as e:  # noqa: BLE001
            self.interrupted = True
            err = f"Błąd: {type(e).__name__}: {e}" if self.lang == "pl" else f"Error: {type(e).__name__}: {e}"
            emit(ChatEvent("error", {"text": err}))
            final_text = err
            try:
                await self.approvals.deny_all("error")
            except Exception:
                pass
        finally:
            self._current_emit = None
            # usuń tymczasową wiadomość skilla (nie zapisujemy jej na stałe)
            if getattr(self, "_skill_msg_idx", None) is not None:
                try:
                    idx = self._skill_msg_idx
                    if 0 <= idx < len(self.messages):
                        m = self.messages[idx]
                        role = getattr(m, "role", None)
                        rv = role.value if hasattr(role, "value") else str(role or "")
                        c = getattr(m, "content", "") or ""
                        if rv == "system" and c.startswith("[Skill /"):
                            self.messages.pop(idx)
                except Exception:
                    pass
                self._skill_msg_idx = None
            self.save(touch=True)
        
        # --- ETAP 2: Deterministic Verification (ALWAYS, 0 LLM tokens) ---
        verification_messages = []
        try:
            # 1. Check plan completeness if plan exists
            if self.plan:
                plan_result = verify_plan_complete(self.plan)
                if not plan_result.ok:
                    verification_messages.append(f"📋 Plan: {plan_result.message}")
                    for d in (plan_result.details or []):
                        verification_messages.append(f"   {d}")
                else:
                    verification_messages.append(f"📋 Plan: {plan_result.message}")
            
            # 2. Check tool results if any tools were used
            tool_calls = getattr(self, "_tool_calls_this_turn", [])
            tool_results = getattr(self, "_tool_results_this_turn", [])
            if tool_calls or tool_results:
                # Get user's last message as requirements
                user_msgs = [m for m in self.messages if getattr(m, "role", None) and getattr(m.role, "value", "") == "user"]
                last_user_msg = user_msgs[-1].content if user_msgs else ""
                tool_result = verify_tool_results_for_task(last_user_msg, tool_calls, tool_results)
                if not tool_result.ok:
                    verification_messages.append(f"🔧 Narzędzia: {tool_result.message}")
                    for d in (tool_result.details or []):
                        verification_messages.append(f"   {d}")
                else:
                    verification_messages.append(f"🔧 Narzędzia: {tool_result.message}")
            
            # Emit verification status if any checks ran
            if verification_messages:
                emit(ChatEvent("status", {"state": "verification", "text": "\n".join(verification_messages)}))
            
            # --- Optional Verifier (only if exact_mode enabled) ---
            if self.exact_mode and _verifier_retry_depth < 1 and (tool_calls or self.plan):
                emit(ChatEvent("status", {"state": "verifier", "text": "🔍 Verifier: weryfikacja wyników..."}))
                verifier_result = await run_verifier(
                    self.llm,
                    last_user_msg,
                    tool_calls,
                    tool_results,
                    self.plan if self.plan else None,
                )
                if verifier_result.get("verified"):
                    emit(ChatEvent("status", {"state": "verifier", "text": "✅ Zweryfikowano: wymagania spełnione"}))
                else:
                    issues = verifier_result.get("issues", [])
                    retry = verifier_result.get("retry", False)
                    retry_instr = verifier_result.get("retry_instruction", "")
                    msg = "⚠️ Verifier: wymagania NIE spełnione"
                    if issues:
                        msg += "\n   " + "\n   ".join(issues)
                    if retry and retry_instr:
                        msg += f"\n   🔁 Sugerowana poprawka: {retry_instr}"
                        # Actually run the verifier-requested correction (once) instead of only appending it.
                        self.messages.append(Message.user(f"[Verifier] {retry_instr}"))
                        emit(ChatEvent("status", {"state": "verifier_retry", "text": "🔁 Verifier wskazał poprawkę — agent wykonuje ją teraz."}))
                        retry_result = await self.chat(retry_instr, emit, cancel_event, _verifier_retry_depth + 1, pause_event=pause_event, resume_event=resume_event)
                        return retry_result or final_text
                    emit(ChatEvent("status", {"state": "verifier", "text": msg}))
        except Exception:
            pass  # verification never blocks
        
        # Make sure the user sees a final answer even when the model ended via terminate/tool-only flow.
        if final_text and final_text.strip():
            try:
                last = self.messages[-1] if self.messages else None
                last_role = getattr(getattr(last, "role", None), "value", getattr(last, "role", None))
                last_content = getattr(last, "content", "") or ""
                if last_role != "assistant" or last_content.strip() != final_text.strip():
                    self.messages.append(Message.assistant(final_text))
                    self.save(touch=True)
                emit(ChatEvent("assistant", {"content": final_text, "reasoning": ""}))
            except Exception as emit_err:
                emit(ChatEvent("status", {"state": "persistence_error", "text": f"Nie udało się zapisać końcowej odpowiedzi: {emit_err}"}))
        emit(ChatEvent("status", {"state": "idle"}))
        self._plan_execution_instruction = ""
        return final_text
