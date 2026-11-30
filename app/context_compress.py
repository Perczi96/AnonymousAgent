"""Kontekst i kompresja: gdy historia sesji rośnie za bardzo, skompresuj stare
wiadomości w krótki skrót (jedno tanie wywołanie LLM), zachowując świeże.

Heurystyka tokenów: ~4 znaki na token (bez tiktoken – sprzęt 4 GB RAM).
Lekki moduł, bez nowych zależności.
"""
from __future__ import annotations

from typing import Any, Optional

# domyślne progi
DEFAULT_MAX_MESSAGES = 40      # powyżej tylu wiadomości rozważ kompresję
DEFAULT_KEEP_LAST = 12         # zachowaj świeży kontekst, w tym kompletne tool-call/result pary
DEFAULT_TOKEN_BUDGET = 150000  # próg kompresji; szacunek znak/token, nie limit modelu


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // 4)


def estimate_messages_tokens(messages: list[Any]) -> int:
    total = 0
    for m in messages:
        c = getattr(m, "content", "") or ""
        total += estimate_tokens(c)
        tcs = getattr(m, "tool_calls", None) or []
        for tc in tcs:
            try:
                total += estimate_tokens(str(getattr(tc, "name", "") or ""))
                fn = getattr(tc, "function", None)
                if fn is not None:
                    total += estimate_tokens(str(getattr(fn, "arguments", "") or ""))
            except Exception:
                pass
    return total


def messages_to_archive(messages: list[Any], keep_last: int = DEFAULT_KEEP_LAST) -> list[Any]:
    """Return non-system messages removed from context by compression, for display archive."""
    if not messages or len(messages) <= keep_last + 1:
        return []
    rest_start = 0
    for i, m in enumerate(messages):
        role = getattr(m, "role", None)
        rv = role.value if hasattr(role, "value") else str(role or "")
        if rv == "system":
            rest_start = i + 1
            break
    cut = max(rest_start, len(messages) - keep_last)
    # Never start the retained tail with a tool result or orphan an assistant tool-call message.
    while cut > rest_start:
        m = messages[cut]
        role = getattr(m, "role", None)
        rv = role.value if hasattr(role, "value") else str(role or "")
        if rv == "tool":
            cut -= 1
            continue
        if rv == "assistant" and (getattr(m, "tool_calls", None) or []):
            cut -= 1
            continue
        break
    old = messages[rest_start:cut]
    return [m for m in old if (getattr(getattr(m, "role", None), "value", getattr(m, "role", None)) != "system")]


def should_compress(messages: list[Any], max_messages: int = DEFAULT_MAX_MESSAGES,
                    token_budget: int = DEFAULT_TOKEN_BUDGET) -> bool:
    if not messages:
        return False
    return len(messages) > max_messages and estimate_messages_tokens(messages) > token_budget


COMPRESS_PROMPT_PL = (
    "Poniżej historia rozmowy z agentem. Utwórz dokładny, strukturalny zapis kontynuacyjny (do ok. 6000 tokenów). "
    "Zachowaj: cel i wymagania użytkownika; decyzje i ograniczenia; co już wykonano; dokładne wyniki, ścieżki, nazwy plików, "
    "ustawienia i identyfikatory; błędy oraz ich rozwiązania; co jest w toku; czego NIE wolno robić; następne kroki. "
    "Nie pomijaj informacji tylko dlatego, że były w wywołaniach narzędzi. Oddziel fakty od przypuszczeń. Język: polski.\n\n"
)
COMPRESS_PROMPT_EN = (
    "Below is an agent conversation. Produce a detailed continuation record (up to roughly 6000 tokens). "
    "Preserve goals, requirements, decisions, constraints, completed work, exact tool results/paths/names/settings/IDs, "
    "errors and fixes, ongoing work, prohibited actions and next steps. Do not omit tool findings. Distinguish facts from guesses.\n\n"
)

async def compress_history(llm: Any, messages: list[Any], lang: str = "pl",
                           keep_last: int = DEFAULT_KEEP_LAST) -> list[Any]:
    """Zwraca nową listę wiadomości: [system?] + [skrót jako system] + ostatnie keep_last.

    llm: obiekt z metodą ask(messages, ...) zwracający resp z .to_message() lub atrybutem content.
    """
    from nanomuse.schema import Message

    if len(messages) <= keep_last + 1:
        return messages
    head = messages[:1] if (getattr(messages[0], "role", None) and str(getattr(messages[0].role, "value", getattr(messages[0].role, "value", ""))) == "system") else []
    # znajdź pierwszy system
    first_system = None
    rest_start = 0
    for i, m in enumerate(messages):
        role = getattr(m, "role", None)
        rv = role.value if hasattr(role, "value") else str(role or "")
        if rv == "system":
            first_system = m
            rest_start = i + 1
            break
    if first_system is None:
        rest_start = 0
    cut = max(rest_start, len(messages) - keep_last)
    while cut > rest_start:
        m = messages[cut]
        role = getattr(m, "role", None)
        rv = role.value if hasattr(role, "value") else str(role or "")
        if rv == "tool" or (rv == "assistant" and (getattr(m, "tool_calls", None) or [])):
            cut -= 1
            continue
        break
    old = messages[rest_start:cut]
    recent = messages[cut:]
    if not old:
        return messages

    # zbuduj tekst historii do skrócenia
    parts: list[str] = []
    for m in old:
        role = getattr(m, "role", None)
        rv = role.value if hasattr(role, "value") else str(role or "")
        c = (getattr(m, "content", "") or "").strip()
        name = getattr(m, "name", "") or ""
        if c:
            parts.append(f"[{rv}{':' + name if name else ''}] {c}")
        tcs = getattr(m, "tool_calls", None) or []
        for tc in tcs:
            nm = getattr(tc, "name", "") or (getattr(getattr(tc, "function", None), "name", "") or "")
            args = getattr(tc, "arguments", None)
            if args is None:
                args = getattr(getattr(tc, "function", None), "arguments", "") or ""
            parts.append(f"[tool_call {nm}] {str(args)}")
    transcript = "\n".join(parts)
    # Summarize all old history in bounded chunks; never silently truncate the transcript.
    chunk_chars = 120000
    chunks = [transcript[i:i+chunk_chars] for i in range(0, len(transcript), chunk_chars)] or [transcript]
    async def _summarize(text: str, instruction: str) -> str:
        resp = await llm.ask([Message.user(instruction + text)], tools=None, tool_choice="auto")
        msg = resp.to_message() if hasattr(resp, "to_message") else resp
        result = (getattr(msg, "content", "") or "").strip()
        if not result:
            raise RuntimeError("Compression returned an empty summary")
        return result
    summaries: list[str] = []
    try:
        for idx, chunk in enumerate(chunks, 1):
            chunk_instruction = (COMPRESS_PROMPT_PL if lang == "pl" else COMPRESS_PROMPT_EN)
            chunk_instruction += f"\n[Część {idx}/{len(chunks)} — skrót tej części do ok. 1500 tokenów; zachowaj fakty i chronologię]\n\n"
            summaries.append(await _summarize(chunk, chunk_instruction))
        if len(summaries) == 1:
            summary = summaries[0]
        else:
            merge_instruction = (
                "Połącz poniższe części w jeden spójny, szczegółowy zapis kontynuacyjny. Zachowaj wymagania, "
                "decyzje, wykonane czynności, wyniki, ścieżki/identyfikatory, błędy, ograniczenia, stan i następne kroki. "
                "Nie usuwaj faktów ani nie dopowiadaj. Uporządkuj chronologicznie, usuń tylko duplikaty. Limit ok. 6000 tokenów.\n\n"
            )
            summary = await _summarize("\n\n--- PODSUMOWANIE CZĘŚCI ---\n\n".join(summaries), merge_instruction)
    except Exception as e:
        raise RuntimeError(f"Compression request failed: {type(e).__name__}: {e}") from e
    marker = ("## Skrót wcześniejszej rozmowy (auto-kompresja)\n" if lang == "pl"
              else "## Summary of earlier conversation (auto-compressed)\n") + summary
    out: list[Any] = []
    if first_system is not None:
        out.append(first_system)
    out.append(Message.system(marker))
    out.extend(recent)
    return out
