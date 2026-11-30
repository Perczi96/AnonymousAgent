"""Deterministic verification + optional Verifier (ETAP 2).

- verify_step(): szybkie sprawdzenia lokalne (0 tokenów LLM)
- run_verifier(): opcjonalny, zwięzły etap weryfikacji przez LLM (tylko gdy tryb włączony)
"""
from __future__ import annotations

import py_compile
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class VerificationResult:
    ok: bool
    message: str
    details: list[str] = None

    def __bool__(self) -> bool:
        return self.ok


def verify_file_write(path: Path, min_size: int = 1) -> VerificationResult:
    """Sprawdza czy plik istnieje i ma rozmiar > min_size."""
    try:
        if not path.exists():
            return VerificationResult(False, f"Plik nie istnieje: {path}")
        size = path.stat().st_size
        if size < min_size:
            return VerificationResult(False, f"Plik pusty lub zbyt mały ({size} B): {path}")
        return VerificationResult(True, f"Plik OK ({size} B): {path}")
    except Exception as e:
        return VerificationResult(False, f"Błąd weryfikacji pliku: {e}")


def verify_python_syntax(path: Path) -> VerificationResult:
    """Szybki py_compile jako podpowiedź (nie blokada)."""
    try:
        py_compile.compile(str(path), doraise=True)
        return VerificationResult(True, f"Składnia Python OK: {path}")
    except py_compile.PyCompileError as e:
        return VerificationResult(False, f"Błąd składni Python: {e}")
    except Exception as e:
        return VerificationResult(False, f"Błąd kompilacji: {e}")


def verify_plan_complete(plan: list[dict[str, Any]]) -> VerificationResult:
    """Sprawdza czy wszystkie kroki planu mają status 'done'."""
    if not plan:
        return VerificationResult(True, "Brak planu – pominięte")
    incomplete = [s for s in plan if s.get("status") != "done"]
    if incomplete:
        details = [f"  - {s.get('id')}: {s.get('text')[:60]} (status: {s.get('status')})" for s in incomplete]
        return VerificationResult(
            False,
            f"Plan ma {len(incomplete)} nieukończonych kroków",
            details
        )
    return VerificationResult(True, f"Wszystkie {len(plan)} kroki planu zakończone")


def verify_tool_results_for_task(task_description: str, tool_calls: list[dict], tool_results: list[dict]) -> VerificationResult:
    """Prosta heurystyka: czy użyto narzędzi zgodnie z opisem zadania.
    
    To jest tylko szybka kontrola deterministyczna - nie zastępuje Verifiera.
    """
    # Liczba wywołań narzędzi
    if not tool_calls:
        return VerificationResult(False, "Nie wywołano żadnych narzędzi", ["Zadanie mogło wymagać użycia narzędzi"])
    
    # Sprawdź czy były błędy
    failed = [r for r in tool_results if not r.get("ok", True)]
    if failed:
        return VerificationResult(
            False, 
            f"{len(failed)} z {len(tool_results)} wywołań narzędzi zakończyło się błędem",
            [f"  - {f.get('name')}: {f.get('error', '')[:80]}" for f in failed[:3]]
        )
    
    return VerificationResult(True, f"Wszystkie {len(tool_calls)} wywołania narzędzi zakończone sukcesem")


# --- Optional Verifier (LLM-based, only when exact_mode enabled) ---

VERIFIER_PROMPT = """Jesteś Weryfikatorem zadań. Twoim zadaniem jest porównać WYMAGANIA UŻYTKOWNIKA z RZECZYWISTYMI WYNIKAMI narzędzi i ocenić czy zadanie zostało wykonane poprawnie.

WYMAGANIA UŻYTKOWNIKA:
{user_requirements}

RZECZYWISTE WYNIKI NARZĘDZI (ostatnie {tool_count} wywołań):
{tool_results}

PLAN (jeśli był):
{plan}

Oceń krótko:
1. Czy wymagania zostały spełnione? (TAK/NIE)
2. Co brakuje lub jest nie tak? (max 3 punkty)
3. Czy sugerujesz jedną pętlę poprawkową? (TAK/NIE - jeśli TAK, napisz co konkretnie poprawić)

Odpowiedz TYLKO w formacie:
VERDICT: TAK|NIE
ISSUES: lista問題
RETRY: TAK|NIE
RETRY_INSTRUCTION: konkretna instrukcja co poprawić (jeśli RETRY: TAK)
"""


async def run_verifier(
    llm: Any,
    user_requirements: str,
    tool_calls: list[dict],
    tool_results: list[dict],
    plan: list[dict] | None = None,
) -> dict[str, Any]:
    """Uruchamia zwięzłego Verifiera (1 wywołanie LLM) do oceny wykonania zadania.
    
    Używane TYLKO gdy tryb 'Tryb dokładny (Plan + Weryfikacja)' jest WŁĄCZONY.
    """
    # Przygotuj podsumowanie narzędzi
    tool_summary = []
    for i, (call, result) in enumerate(zip(tool_calls[-10:], tool_results[-10:])):  # ostatnie 10
        name = call.get("name", "?")
        args = call.get("arguments", {})
        ok = result.get("ok", False)
        output = str(result.get("output", ""))[:300]
        error = result.get("error", "")
        tool_summary.append(f"{i+1}. {name}({args}) -> {'OK' if ok else 'BŁĄD'}: {output}{(' | ' + error) if error else ''}")
    
    plan_text = ""
    if plan:
        plan_text = "\n".join([f"  {s.get('id')}: {s.get('text')} [{s.get('status')}]" for s in plan])
    
    prompt = VERIFIER_PROMPT.format(
        user_requirements=user_requirements[:2000],
        tool_count=len(tool_calls),
        tool_results="\n".join(tool_summary),
        plan=plan_text or "(brak planu)",
    )
    
    try:
        resp = await llm.ask([{"role": "user", "content": prompt}])
        text = resp.to_message().content or ""
        
        # Parsuj odpowiedź
        verdict = "NIE"
        issues = []
        retry = False
        retry_instruction = ""
        
        for line in text.split("\n"):
            line = line.strip()
            if line.startswith("VERDICT:"):
                verdict = line.split(":", 1)[1].strip()
            elif line.startswith("ISSUES:"):
                issues = [i.strip() for i in line.split(":", 1)[1].split(";") if i.strip()]
            elif line.startswith("RETRY:"):
                retry = line.split(":", 1)[1].strip().upper() == "TAK"
            elif line.startswith("RETRY_INSTRUCTION:"):
                retry_instruction = line.split(":", 1)[1].strip()
        
        return {
            "verified": verdict == "TAK",
            "issues": issues,
            "retry": retry,
            "retry_instruction": retry_instruction,
            "raw": text,
        }
    except Exception as e:
        return {
            "verified": False,
            "issues": [f"Błąd Verifiera: {e}"],
            "retry": False,
            "retry_instruction": "",
            "raw": "",
        }