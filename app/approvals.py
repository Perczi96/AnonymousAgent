"""Human-in-the-Loop: prośby o zgodę na ryzykowne akcje.

ApprovalManager: rejestr oczekujących zgód (asyncio.Event per approval_id),
timeout, automatyczne odrzucenie przy Stop/rozłączeniu — ZERO deadlocków.
Lekki moduł, bez nowych zależności.
"""
from __future__ import annotations

import asyncio
import re
import time
import uuid
from typing import Any, Optional

DEFAULT_TIMEOUT = 300.0  # 5 min

# --- wykrywanie ryzykownych akcji ---

SHELL_DANGEROUS = re.compile(
    r"(?i)\b(rm\s+-[a-z]*r[a-z]*f?|rmdir\s+/s|del\s+/[fq]|erase\b|format\b|diskpart\b|"
    r"reg\s+delete|Remove-Item\b.*(-Recurse|-Force)|rd\s+/s|shred\b|mkfs\b|dd\s+if=.*of=/dev/)"
)

BROWSER_RISKY = re.compile(
    r"(?i)(kup|kupię|zapłać|zaplacę|zamów|zamow|przelej|przelew|płatność|platnosc|"
    r"potwierdź\s+zakup|potwierdz\s+zakup|usuń|skasuj|wyślij\s+wiadomość|opublikuj|"
    r"buy|pay|checkout|purchase|order|transfer|delete|remove\s+account|confirm\s+purchase|send\s+message|publish)"
)


def is_risky_shell(command: str) -> bool:
    return bool(command and SHELL_DANGEROUS.search(command))


def is_risky_browser_text(text: str) -> bool:
    return bool(text and BROWSER_RISKY.search(text))


def risk_description(kind: str, detail: str) -> str:
    if kind == "shell":
        return f"Ryzykowna komenda shell (może usunąć dane): {detail}"
    if kind == "file":
        return f"Ryzykowna operacja na plikach: {detail}"
    if kind == "browser":
        return f"Ryzykowne kliknięcie/wpisanie w przeglądarce (nieodwracalna akcja): {detail}"
    return f"Ryzykowna akcja: {detail}"


class ApprovalManager:
    def __init__(self, timeout: float = DEFAULT_TIMEOUT):
        self.timeout = timeout
        self._pending: dict[str, dict[str, Any]] = {}
        self._lock = asyncio.Lock()

    def begin(self, kind: str, detail: str, description: str) -> str:
        """Rejestruje oczekującą zgodę i zwraca approval_id (bez czekania)."""
        approval_id = uuid.uuid4().hex[:12]
        entry = {"id": approval_id, "kind": kind, "detail": detail,
                 "description": description, "event": asyncio.Event(), "decision": None,
                 "created": time.time()}
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is None:
            raise RuntimeError("begin() wymaga pętli asyncio")
        # wstaw synchronicznie (lock jest asyncio, ale tu jesteśmy w tej samej pętli przed await)
        self._pending[approval_id] = entry
        return approval_id

    async def wait(self, approval_id: str, timeout: Optional[float] = None) -> dict[str, Any]:
        entry = self._pending.get(approval_id)
        if not entry:
            return {"approval_id": approval_id, "decision": "deny", "reason": "unknown"}
        try:
            await asyncio.wait_for(entry["event"].wait(), timeout=timeout or self.timeout)
        except asyncio.TimeoutError:
            entry["decision"] = "deny"
            entry["reason"] = "timeout"
        finally:
            self._pending.pop(approval_id, None)
        return {"approval_id": approval_id, "decision": entry["decision"] or "deny",
                "reason": entry.get("reason", "")}

    async def request(self, kind: str, detail: str, description: str,
                      timeout: Optional[float] = None) -> dict[str, Any]:
        """Rejestruje prośbę i czeka na decyzję. Zwraca {'decision': 'allow'|'deny', ...}.
        Timeout/Stop -> deny (brak zakleszczenia)."""
        approval_id = uuid.uuid4().hex[:12]
        ev = asyncio.Event()
        entry = {"id": approval_id, "kind": kind, "detail": detail,
                 "description": description, "event": ev, "decision": None,
                 "created": time.time()}
        async with self._lock:
            self._pending[approval_id] = entry
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout or self.timeout)
        except asyncio.TimeoutError:
            entry["decision"] = "deny"
            entry["reason"] = "timeout"
        finally:
            async with self._lock:
                self._pending.pop(approval_id, None)
        return {"approval_id": approval_id, "decision": entry["decision"] or "deny",
                "reason": entry.get("reason", "")}

    async def respond(self, approval_id: str, decision: str) -> bool:
        async with self._lock:
            entry = self._pending.get(approval_id)
        if not entry:
            return False
        entry["decision"] = "allow" if decision == "allow" else "deny"
        entry["event"].set()
        return True

    async def deny_all(self, reason: str = "stopped") -> int:
        """Odrzuca wszystkie oczekujące (Stop / rozłączenie klienta)."""
        async with self._lock:
            items = list(self._pending.values())
        n = 0
        for entry in items:
            entry["decision"] = "deny"
            entry["reason"] = reason
            entry["event"].set()
            n += 1
        return n

    def pending(self) -> list[dict[str, Any]]:
        return [{k: v for k, v in e.items() if k != "event"} for e in self._pending.values()]
