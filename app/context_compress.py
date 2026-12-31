"""Deterministic context accounting, safe history pruning and compression."""
from __future__ import annotations
import asyncio, copy, json, re
from typing import Any
from app.unicode_safety import sanitize_text_tree

DEFAULT_MAX_MESSAGES=120
DEFAULT_KEEP_LAST=18
DEFAULT_TOKEN_BUDGET=30000
TASK_STATE_MAX_CHARS=5000
SUMMARIZER_TIMEOUT_SECONDS=45


def estimate_tokens(text: str) -> int:
    # Conservative lightweight estimate. Calibrated by provider usage in the session UI.
    return max(0, (len(text)+3)//4)


def _role(m):
    r=getattr(m,'role',None); return r.value if hasattr(r,'value') else str(r or '')

def _tool_calls(m): return getattr(m,'tool_calls',None) or []

def message_payload(m: Any) -> dict:
    """API-relevant message fields only; deliberately excludes reasoning and UI metadata."""
    sanitize_text_tree(m)
    role=_role(m); out={'role':sanitize_text_tree(role)}
    content=getattr(m,'content',None)
    if content is not None: out['content']=sanitize_text_tree(_strip_think(str(content)))
    name=getattr(m,'name',None)
    if name: out['name']=sanitize_text_tree(name)
    tcid=getattr(m,'tool_call_id',None)
    if tcid: out['tool_call_id']=sanitize_text_tree(tcid)
    calls=[]
    for tc in _tool_calls(m):
        fn=getattr(tc,'function',None)
        nm=getattr(tc,'name',None) or getattr(fn,'name',None) or ''
        args=getattr(tc,'arguments',None)
        if args is None: args=getattr(fn,'arguments',None)
        if isinstance(args,dict): args=json.dumps(args,ensure_ascii=False,sort_keys=True,separators=(',',':'))
        if args is None: args=''
        calls.append(sanitize_text_tree({'id':getattr(tc,'id',''),'type':'function','function':{'name':nm,'arguments':str(args)}}))
    if calls: out['tool_calls']=calls
    return out

def _strip_think(text: str) -> str:
    text=re.sub(r'<think(?:\s[^>]*)?>[\s\S]*?</think\s*>','',text,flags=re.I)
    text=re.sub(r'<\|(?:think|thinking)\|>[\s\S]*?<\|/\s*(?:think|thinking)\s*\|>','',text,flags=re.I)
    return text.strip()

def estimate_messages_tokens(messages: list[Any]) -> int:
    raw=json.dumps([message_payload(m) for m in (messages or [])],ensure_ascii=False,sort_keys=True,separators=(',',':'))
    return estimate_tokens(raw)

_PAYLOAD_CACHE: dict[tuple[Any, ...], dict] = {}
_PAYLOAD_CACHE_MAX = 32


def _msg_sig(m: Any) -> str:
    role = _role(m)
    content = str(getattr(m, "content", "") or "")
    name = str(getattr(m, "name", "") or "")
    tcid = str(getattr(m, "tool_call_id", "") or "")
    calls = _tool_calls(m)
    tc_parts = []
    for tc in calls:
        fn = getattr(tc, "function", None)
        nm = getattr(tc, "name", None) or getattr(fn, "name", None) or ""
        args = getattr(tc, "arguments", None)
        if args is None:
            args = getattr(fn, "arguments", None)
        tc_parts.append(f"{getattr(tc, 'id', '')}:{nm}:{args}")
    tc_blob = "|".join(tc_parts)
    return f"{role}\x00{name}\x00{tcid}\x00{len(content)}\x00{content}\x00{tc_blob}"


def estimate_messages_signature(messages: list[Any]) -> str:
    """Fast digest spanning every message so cache keys detect edits anywhere in history."""
    import hashlib as _hashlib
    h = _hashlib.blake2b(digest_size=16)
    msgs = messages or []
    h.update(str(len(msgs)).encode("ascii"))
    for m in msgs:
        h.update(b"\x1e")
        h.update(_msg_sig(m).encode("utf-8", "ignore"))
    return h.hexdigest()


def estimate_payload(messages: list[Any], tools: list[dict] | None = None, system_prompt: str='') -> dict:
    import copy as _copy
    import hashlib as _hashlib
    tool_list=tools or []
    msgs = messages or []
    msgs_digest = estimate_messages_signature(msgs)
    tools_names = tuple(str((t.get('function') or {}).get('name', '')) for t in tool_list)
    tools_raw_for_key = json.dumps(tool_list, ensure_ascii=False, sort_keys=True, separators=(',', ':')) if tool_list else ""
    tools_digest = _hashlib.blake2b(tools_raw_for_key.encode('utf-8', 'ignore'), digest_size=8).hexdigest() if tools_raw_for_key else ""
    sp_digest = _hashlib.blake2b(str(system_prompt or '').encode('utf-8', 'ignore'), digest_size=8).hexdigest() if system_prompt else ""
    cache_key = (len(msgs), msgs_digest, len(tool_list), tools_names, tools_digest, sp_digest)
    cached = _PAYLOAD_CACHE.get(cache_key)
    if cached is not None:
        return _copy.deepcopy(cached)
    serialized_msgs=[message_payload(m) for m in msgs]
    sys_chars=sum(len(str(m.get('content') or '')) for m in serialized_msgs if m.get('role')=='system')
    memory_text='\n'.join(str(m.get('content') or '') for m in serialized_msgs if m.get('role')=='system' and 'KONTEKST PAMIĘCI' in str(m.get('content') or '')); memory_chars=len(memory_text)
    history=[m for m in serialized_msgs if m.get('role')!='system']
    built=[];mcp=[]
    for t in tool_list:
        if str((t.get('function') or {}).get('name','')).startswith(('mcp__','mcp_')):mcp.append(t)
        else:built.append(t)
    built_raw = json.dumps(built,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    mcp_raw = json.dumps(mcp,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    hist_raw = json.dumps(history,ensure_ascii=False,sort_keys=True,separators=(',',':'))
    parts={'system_memory':{'chars':memory_chars,'tokens':estimate_tokens(memory_text) if memory_chars else 0},'system_prompt':{'chars':max(0,sys_chars-memory_chars),'tokens':estimate_tokens('x'*(max(0,sys_chars-memory_chars)))},'builtin_tools':{'count':len(built),'chars':len(built_raw),'tokens':estimate_tokens(built_raw)},'mcp_tools':{'count':len(mcp),'chars':len(mcp_raw),'tokens':estimate_tokens(mcp_raw)},'history':{'messages':len(history),'chars':len(hist_raw),'tokens':estimate_tokens(hist_raw)}}
    total_raw=json.dumps({'messages':serialized_msgs,'tools':tool_list},ensure_ascii=False,sort_keys=True,separators=(',',':'))
    parts['total']={'chars':len(total_raw),'tokens':estimate_tokens(total_raw)}
    if len(_PAYLOAD_CACHE) >= _PAYLOAD_CACHE_MAX:
        _PAYLOAD_CACHE.pop(next(iter(_PAYLOAD_CACHE)), None)
    _PAYLOAD_CACHE[cache_key] = _copy.deepcopy(parts)
    return parts

def compact_tool_params(tool_params: list[dict] | None) -> list[dict]:
    """Trim verbose descriptions and unused schema metadata while preserving callable schema semantics."""
    def schema(x,depth=0):
        if not isinstance(x,dict):return x
        if depth>8:return {"type":x.get("type","object")}
        keep={k:x[k] for k in ("type","required","enum","const","properties","items","additionalProperties","oneOf","anyOf","allOf","minimum","maximum","exclusiveMinimum","exclusiveMaximum","multipleOf","minLength","maxLength","minItems","maxItems","uniqueItems","minProperties","maxProperties","pattern","format","default","nullable","$ref","$defs","definitions","not","propertyNames","readOnly","writeOnly","deprecated") if k in x}
        if isinstance(keep.get("properties"),dict):keep["properties"]={k:schema(v,depth+1) for k,v in keep["properties"].items() if isinstance(v,dict)}
        if isinstance(keep.get("items"),dict):keep["items"]=schema(keep["items"],depth+1)
        if isinstance(keep.get("additionalProperties"),dict):keep["additionalProperties"]=schema(keep["additionalProperties"],depth+1)
        for k in ("oneOf","anyOf","allOf"):
            if isinstance(keep.get(k),list):keep[k]=[schema(v,depth+1) for v in keep[k] if isinstance(v,dict)]
        return keep
    out=[]
    for t in tool_params or []:
        f=t.get("function") or {}; name=str(f.get("name") or "")
        desc=str(f.get("description") or "").strip()
        # descriptions remain actionable but are capped; MCP schema descriptions are omitted in the schema.
        if name.startswith("mcp__"):desc=desc[:160]
        else:desc=desc[:220]
        out.append({"type":"function","function":{"name":name,"description":desc,"parameters":schema(f.get("parameters") or {"type":"object","properties":{}})}})
    return out


def should_compress(messages: list[Any], max_messages: int=DEFAULT_MAX_MESSAGES, token_budget: int=DEFAULT_TOKEN_BUDGET, total_tokens: int|None=None) -> bool:
    n=len(messages or [])
    # Message-count alone must never trigger compression: tool-heavy runs inflate it without real context pressure.
    budget=max(1000,int(token_budget))
    tokens=total_tokens if total_tokens is not None else estimate_messages_tokens(messages)
    return tokens>budget

def _recent_cut(messages: list[Any], keep_last: int=DEFAULT_KEEP_LAST) -> int:
    """Cut only before a user turn, retaining recent turns and all call/result pairs."""
    if not messages:return 0
    non_system=[i for i,m in enumerate(messages) if _role(m)!='system']
    if len(non_system)<=keep_last:return len(messages)
    users=[i for i,m in enumerate(messages) if _role(m)=='user']
    # Auto mode is intentionally conservative: only compress when there is at
    # least one complete turn older than the six turns we promise to retain.
    if len(users)<=6:return 0
    # Keep six complete user turns (their assistant/tool cycles remain together).
    cut=users[-6]
    # Ensure no tool result or assistant call is split at the retained boundary.
    while cut>0 and _role(messages[cut-1]) in ('tool','assistant') and _tool_calls(messages[cut-1]):cut-=1
    return cut

def _redact_archived_message(m: Any) -> Any:
    """Return a copy of m with sensitive browser session/cookie content redacted before archiving."""
    copied = copy.deepcopy(m)
    if isinstance(copied, dict):
        from app.session_persist import _redact_dict_message
        return _redact_dict_message(copied)
    is_sensitive = bool(
        getattr(m, "_nemo_sensitive_session_data", False)
        or getattr(copied, "_nemo_sensitive_session_data", False)
        or (isinstance(getattr(copied, "meta", None), dict) and copied.meta.get("sensitive"))
    )
    if is_sensitive:
        from app.redaction import redact_sensitive_session_output
        content = getattr(copied, "content", None)
        if content is not None:
            try:
                copied.content = redact_sensitive_session_output(content, for_ui=False)
            except Exception:
                pass
        try:
            object.__setattr__(copied, "_nemo_sensitive_session_data", True)
        except Exception:
            pass
    return copied


def messages_to_archive(messages: list[Any], keep_last: int=DEFAULT_KEEP_LAST) -> list[Any]:
    cut=_recent_cut(messages,keep_last)
    if cut <= 0 or cut >= len(messages or []):
        return []
    return [_redact_archived_message(m) for m in messages[:cut] if _role(m)!='system']

def _system_kind(text: str) -> str:
    value = str(text or "")
    low = value.lower()
    if value.startswith(("Przypomnienie stałej instrukcji", "Reminder of Nemo\'s standing instructions")):
        return "anti_drift"
    if re.search(r"##\s*(?:Cel główny zadania|Main task goal)", value, re.I):
        return "task_state"
    if value.startswith("[Skill /"):
        match = re.match(r"\[Skill /([^]\s]+)", value)
        return "skill:" + (match.group(1).lower() if match else "unknown")
    if "mcp manifest" in low:
        return "mcp_manifest"
    if "plan_execution" in low or "instrukcja wykonania planu" in low or "plan wykonania" in low:
        return "plan_hint"
    if "loop_guard" in low or "pętlę powtarzania" in low or "repeated-output loop" in low:
        return "loop_guard"
    if "[nemo internal output-truncation recovery]" in low:
        return "output_truncation"
    if "[nemo internal auto-continue]" in low:
        return "auto_continue"
    if "użytkownik przejął i oddał kontrolę" in low or "user took and returned control" in low:
        return "browser_takeover"
    if "kontekst pamięci" in low or "memory context" in low:
        return "memory"
    return "other:" + value


def normalize_system_messages(messages: list[Any], max_task_state_chars: int = TASK_STATE_MAX_CHARS) -> list[Any]:
    """Keep the first two system messages byte-stable and one current copy of each dynamic kind."""
    result = []
    seen = set()
    system_index = 0
    for message in messages or []:
        if _role(message) != "system":
            result.append(message)
            continue
        text = str(getattr(message, "content", "") or "")
        if system_index < 2:
            result.append(message)
            system_index += 1
            continue
        system_index += 1
        kind = _system_kind(text)
        if kind in seen:
            # Later task-state/Anti-Drift entries supersede older copies; the
            # compactor emits the newest task state at the end of the system block.
            if kind == "task_state":
                result = [m for m in result if not (_role(m) == "system" and _system_kind(str(getattr(m, "content", "") or "")) == kind)]
            else:
                continue
        seen.add(kind)
        if kind == "anti_drift":
            short = ("Przypomnienie stałej instrukcji: stosuj bez zmian aktualny prompt bazowy z początku kontekstu oraz zatwierdzone zasady użytkownika.")
            try:
                message.content = short
            except Exception:
                pass
        if kind == "task_state" and len(text) > max_task_state_chars:
            try:
                message.content = text[:max_task_state_chars - 80].rstrip() + "\n[… stan zadania skrócony do limitu …]"
            except Exception:
                pass
        result.append(message)
    return result


def prune_tool_outputs_by_turn(messages: list[Any], keep_turns: int = 3, max_chars: int = 1600) -> list[Any]:
    """Shrink older tool payloads by user-turn age, keeping the newest complete turns intact."""
    copied = sanitize_text_tree(copy.deepcopy(messages or []))
    turn_by_index = {}
    turn = 0
    for i, message in enumerate(copied):
        if _role(message) == "user":
            turn += 1
        turn_by_index[i] = turn
    latest_turn = turn
    for i, message in enumerate(copied):
        if _role(message) != "tool" or turn_by_index.get(i, 0) >= latest_turn:
            continue
        text = str(getattr(message, "content", "") or "")
        if len(text) <= max_chars:
            continue
        head = max(450, max_chars - 420)
        tail = min(300, max(120, max_chars - head))
        omitted = max(0, len(text) - head - tail)
        try:
            message.content = sanitize_text_tree(
                "[STARSZY WYNIK NARZĘDZIA SKRÓCONY — pełna treść zachowana w archiwum sesji]\n"
                + text[:head] + f"\n[… pominięto {omitted} znaków …]\n" + text[-tail:]
            )
        except Exception:
            pass
    return sanitize_text_tree(copied)


def _looks_like_raw_http_html(text: str) -> bool:
    prefix = str(text or "")[:6000].lower()
    return any(marker in prefix for marker in (
        "http/1.0", "http/1.1", "http/2", "content-type: text/html",
        "<!doctype html", "<html", "<head>",
    ))


def prune_large_user_payloads(messages: list[Any], max_chars: int = 4200) -> tuple[list[Any], list[Any]]:
    """Archive and excerpt already-processed raw HTTP/HTML user payloads, preserving the newest user turn intact."""
    # Preserve identity of untouched messages (notably messages[0:2], the frozen KV-cache prefix).
    copied = list(messages or [])
    user_indexes = [i for i, message in enumerate(copied) if _role(message) == "user"]
    if len(user_indexes) <= 1:
        return copied, []
    archived = []
    max_chars = max(1800, int(max_chars))
    for index in user_indexes[:-1]:
        message = copied[index]
        text = str(getattr(message, "content", "") or "")
        if len(text) <= 12000:
            continue
        if not _looks_like_raw_http_html(text):
            continue
        title_match = re.search(r"<title\b[^>]*>(.*?)</title\s*>", text[:160000], re.I | re.S)
        title = re.sub(r"\s+", " ", title_match.group(1)).strip()[:180] if title_match else ""
        url_match = re.search(r"https?://[^\s\"'<>]+", text[:6000], re.I)
        url = url_match.group(0)[:220] if url_match else ""
        archived.append(copy.deepcopy(message))
        # Only the one message being shortened needs a copy; all other objects remain untouched.
        message = copy.deepcopy(message)
        copied[index] = message
        head = min(3000, max_chars - 900)
        tail = min(500, max(180, max_chars - head - 420))
        omitted = max(0, len(text) - head - tail)
        note = (
            "[NEMO: wcześniejszy payload HTTP/HTML skrócony po przetworzeniu; "
            f"oryginał {len(text)} znaków zachowany w archiwum sesji. "
            + (f"Tytuł: {title}. " if title else "")
            + (f"URL: {url}. " if url else "")
            + f"Pominięto {omitted} znaków.]"
        )
        excerpt = text[:head] + "\n\n" + note + "\n\n" + text[-tail:]
        try:
            message.content = sanitize_text_tree(excerpt[:max_chars])
        except Exception:
            pass
    return copied, sanitize_text_tree(archived)


def turn_count(messages: list[Any]) -> int:
    return sum(1 for message in (messages or []) if _role(message) == "user")


def should_recompress_after(total_tokens: int, post_compress_tokens: int, token_budget: int, hard_limit: int | None = None) -> bool:
    """Require meaningful new growth after compaction unless the hard safety limit is near."""
    post = max(0, int(post_compress_tokens or 0))
    if post <= 0:
        return True
    growth = max(8000, int(max(1000, token_budget) * 0.25))
    return int(total_tokens or 0) >= post + growth or (hard_limit is not None and int(total_tokens or 0) >= int(hard_limit))


def should_semantic_compress(total_tokens: int, token_budget: int, at_task_boundary: bool) -> bool:
    """Soft 65% trigger is legal only at a completed logical task boundary."""
    return bool(at_task_boundary and int(total_tokens or 0) >= int(max(1000, token_budget) * 0.65))


def compression_block_reason(messages: list[Any], history_tokens: int, fixed_tokens: int, keep_turns: int = 3, tool_limit: int = 1600) -> str:
    """Explain accurately whether the remaining payload is fixed or protected recent work."""
    turn = 0
    rows = []
    for message in (messages or []):
        if _role(message) == "user":
            turn += 1
        if _role(message) == "tool" and len(str(getattr(message, "content", "") or "")) > tool_limit:
            rows.append((turn, len(str(getattr(message, "content", "") or ""))))
    protected_from = turn
    protected = [size for turn_no, size in rows if turn_no >= protected_from]
    if protected:
        return (f"Brak dalszej redukcji tylko dla {len(protected)} dużych wyników w najnowszej turze chronionej przed cięciem. Historia: {history_tokens:,} tok.; "
                f"stała baza system + narzędzia: {fixed_tokens:,} tok.")
    return (f"Historia już minimalna: {history_tokens:,} tok., reszta to baza system + narzędzia: "
            f"{fixed_tokens:,} tok. Nie ma starszych wyników ani zakończonych tur do bezpiecznego skrócenia.")


def has_compressible_content(messages: list[Any], keep_turns: int = 3, tool_limit: int = 1600) -> bool:
    """Cheap preflight: true only if an old turn or an old tool payload can shrink."""
    user_messages = [message for message in (messages or []) if _role(message) == "user"]
    user_turns = len(user_messages)
    if user_turns > 6:
        return True
    if any(len(str(getattr(message, "content", "") or "")) > 12000
           and _looks_like_raw_http_html(str(getattr(message, "content", "") or ""))
           for message in user_messages[:-1]):
        return True
    turn = 0
    turns = {}
    for i, message in enumerate(messages or []):
        if _role(message) == "user":
            turn += 1
        turns[i] = turn
    protected_from = turn
    return any(_role(m) == "tool" and turns.get(i, 0) < protected_from
               and len(str(getattr(m, "content", "") or "")) > tool_limit
               for i, m in enumerate(messages or []))


def prune_tool_outputs(messages: list[Any], recent_results: int=6, max_chars: int=1400, recent_max_chars: int=6000, total_tokens: int|None=None) -> list[Any]:
    """Copy messages and mechanically shrink older tool outputs, preserving tool-call IDs."""
    copied=sanitize_text_tree(copy.deepcopy(messages or []))
    if total_tokens is not None and total_tokens < 18000:
        recent_results=max(recent_results,6); max_chars=max(max_chars,10000); recent_max_chars=max(recent_max_chars,12000)
    tool_idxs=[i for i,m in enumerate(copied) if _role(m)=='tool']
    old_cutoff=set(tool_idxs[:-max(0,recent_results)] if recent_results else tool_idxs)
    for i in tool_idxs:
        m=copied[i]; text=str(getattr(m,'content','') or '')
        limit=max_chars if i in old_cutoff else recent_max_chars
        if len(text)<=limit:continue
        head=max(400,limit-500);tail=min(350,max(100,limit-head))
        omitted=max(0,len(text)-head-tail)
        new=f"[WYNIK NARZĘDZIA SKRÓCONY — wcześniej odczytany; pełny wynik pozostaje w historii zapisanej lokalnie]\n{text[:head]}\n[… pominięto {omitted} znaków …]\n{text[-tail:]}"
        try:m.content=sanitize_text_tree(new)
        except Exception:pass
    # Strip private reasoning from API copy only.
    for m in copied:
        try:
            if hasattr(m,'reasoning'):m.reasoning=None
            if hasattr(m,'reasoning_content'):m.reasoning_content=None
            if getattr(m,'content',None):m.content=_strip_think(str(m.content))
        except Exception:pass
    return sanitize_text_tree(copied)

COMPRESS_PROMPT_PL=("Zaktualizuj istniejący Stan zadania, scalając go z nowymi faktami — NIGDY nie zastępuj wcześniejszego celu ogólnikiem. Zwróć ZAWSZE dokładnie te cztery sekcje i w tej kolejności:\n## Cel główny zadania (1–2 zdania)\n## Ustalenia i ograniczenia użytkownika\n## Zarejestrowane ślady (status wymaga weryfikacji)\n## Gdzie jesteśmy teraz / następny krok\nZachowaj dosłownie istotne ścieżki plików, URL-e, nazwy, komendy, parametry, decyzje, zakazy, wyniki testów i błędy. Odróżniaj wykonane od planowanego. Nie zgaduj. Nie pomijaj celu pierwotnego. Nie kopiuj dużych wyników narzędzi. Polski, konkretnie, limit 2500 tokenów.\n\n")
COMPRESS_PROMPT_EN=("Update and merge the existing Task State with new facts; NEVER replace the original goal with generic wording. Always return exactly these four sections in order:\n## Main task goal (1–2 sentences)\n## User decisions and constraints\n## Recorded traces (verification status)\n## Current position / next step\nPreserve exact paths, URLs, names, commands, parameters, decisions, prohibitions, test results and errors. Separate completed from planned. Do not invent or omit the original goal. Avoid copying large tool outputs. Limit 2500 tokens.\n\n")

def full_tool_outputs_pruned(original: list[Any], compacted: list[Any]) -> list[Any]:
    """Return original tool messages whose matching compacted result was shortened."""
    by_id={str(getattr(m,"tool_call_id","") or ""):m for m in compacted if _role(m)=="tool"}
    out=[]
    for m in original or []:
        if _role(m)!="tool":continue
        tid=str(getattr(m,"tool_call_id","") or "");new=by_id.get(tid)
        if new and len(str(getattr(m,"content","") or ""))>len(str(getattr(new,"content","") or "")):
            out.append(_redact_archived_message(m))
    return out


def _history_transcript(messages: list[Any], content_limit: int = 1800) -> str:
    """Compact transcript with both tool outputs and the matching requested actions."""
    rows = []
    for message in messages or []:
        role = _role(message)
        content = _strip_think(str(getattr(message, "content", "") or ""))
        if content:
            rows.append(f"[{role}] {content[:content_limit]}")
        for call in _tool_calls(message):
            fn = getattr(call, "function", None)
            name = getattr(call, "name", None) or getattr(fn, "name", None) or "tool"
            args = getattr(call, "arguments", None) or getattr(fn, "arguments", None) or ""
            rows.append(f"[tool_call {name}] {str(args)[:500]}")
    return "\n".join(rows)


def _mechanical_summary(old: list[Any], lang='pl', limit_chars=5000, prior_state: str='') -> str:
    """Deterministic fallback with a hard cap that never drops a required section heading."""
    users, assistants, tools, calls = [], [], [], []
    for message in old:
        role = _role(message)
        content = _strip_think(str(getattr(message, 'content', '') or '')).strip()
        if content:
            if role == 'user': users.append(content)
            elif role == 'assistant': assistants.append(content)
            elif role == 'tool': tools.append(content)
        for call in _tool_calls(message):
            fn = getattr(call, 'function', None)
            name = getattr(call, 'name', None) or getattr(fn, 'name', None) or 'tool'
            args = getattr(call, 'arguments', None) or getattr(fn, 'arguments', None) or ''
            calls.append(f"{name}({str(args)[:220]})")

    def rows(values, count=5, width=320):
        selected = values[-count:]
        return '\n'.join('- ' + value[:width].replace('\n', ' ') for value in selected) or '- Brak potwierdzonych danych.'

    if lang == 'pl':
        goal = users[0][:900] if users else 'Cel nie został jednoznacznie zapisany w dostępnej historii.'
        if prior_state:
            match = re.search(r'##\s*Cel główny zadania[^\n]*\n([\s\S]*?)(?=\n##|$)', prior_state, re.I)
            if match and match.group(1).strip():
                goal = match.group(1).strip()[:900]
        constraints = rows(users[1:] if len(users) > 1 else users, 5, 300)
        completed_values = (
            (["Zarejestrowane wywołania (same w sobie nie potwierdzają wykonania): " + '; '.join(calls[-8:])] if calls else [])
            + ["Wiadomość asystenta — niezweryfikowana: " + x for x in assistants[-3:]]
            + ["Wynik narzędzia — wymaga niezależnej weryfikacji: " + x for x in tools[-3:]]
        )
        completed = rows(completed_values, 6, 360)
        current = ('Ostatnia instrukcja użytkownika: ' + users[-1][:520] if users else 'Brak nowej instrukcji użytkownika.')
        if assistants:
            current += '\nOstatni stan odpowiedzi agenta: ' + assistants[-1][:520]
        sections = [
            ('## Cel główny zadania', goal),
            ('## Ustalenia i ograniczenia użytkownika', constraints),
            ('## Zarejestrowane ślady (status wymaga weryfikacji)', completed),
            ('## Gdzie jesteśmy teraz / następny krok', current),
        ]
    else:
        goal = users[0][:900] if users else 'The original goal is not explicit in the available history.'
        if prior_state:
            match = re.search(r'##\s*Main task goal[^\n]*\n([\s\S]*?)(?=\n##|$)', prior_state, re.I)
            if match and match.group(1).strip():
                goal = match.group(1).strip()[:900]
        constraints = rows(users[1:] if len(users) > 1 else users, 5, 300)
        completed_values = (
            ["Assistant message — not independently verified: " + x for x in assistants[-3:]]
            + ["Tool output — independent verification required: " + x for x in tools[-3:]]
            + ["Recorded tool call (not proof of execution): " + x for x in calls[-8:]]
        )
        completed = rows(completed_values, 6, 360)
        current = users[-1][:520] if users else 'No recent user instruction.'
        sections = [
            ('## Main task goal', goal),
            ('## User decisions and constraints', constraints),
            ('## Recorded traces (verification status)', completed),
            ('## Current position / next step', current),
        ]

    limit = max(1200, int(limit_chars))
    headers_size = sum(len(header) + 1 for header, _ in sections) + 6
    available = max(400, limit - headers_size)
    weights = (0.24, 0.22, 0.34, 0.20)
    rendered = []
    for (header, body), weight in zip(sections, weights):
        body_budget = max(80, int(available * weight))
        rendered.append(header + '\n' + body[:body_budget].rstrip())
    result = '\n\n'.join(rendered)
    # The section headings are structural invariants; truncate bodies, never the headings.
    if len(result) > limit:
        overflow = len(result) - limit
        for index in range(len(rendered) - 1, -1, -1):
            header, body = sections[index]
            current_body = rendered[index][len(header) + 1:]
            if current_body:
                trim = min(len(current_body), overflow)
                rendered[index] = header + '\n' + current_body[:-trim].rstrip()
                overflow -= trim
            if overflow <= 0:
                break
        result = '\n\n'.join(rendered)
    return result



def inject_research_state_block(messages: list[Any], research_state: Any = None, plan: list[dict[str, Any]] | None = None) -> list[Any]:
    """Upsert one deterministic backend state block after the frozen system prefix."""
    from app.core.schema import Message
    from app.research_state import normalize_research_state
    state = normalize_research_state(research_state)
    prefix = "[RESEARCH STATE — BACKEND]"
    kept = []
    for index, message in enumerate(messages or []):
        content = str(getattr(message, "content", "") or "")
        if index >= 2 and _role(message) == "system" and content.startswith(prefix):
            continue
        kept.append(message)
    if not state["phase_search_calls"] and not state["phase_sources"] and not state.get("contradictions") and not (plan or []):
        return kept
    lines = [
        prefix,
        f"phase_search_calls={state['phase_search_calls']} (main={state['phase_main_search_calls']}, subagents={state['phase_subagent_search_calls']}); "
        f"phase_sources={len(state['phase_sources'])} (main={state['phase_main_sources']}, subagents={state['phase_subagent_sources']}); "
        f"phase_minimum_met={str(state['phase_minimum_met']).lower()}",
        "Sources are backend-counted only when a nonempty, unblocked page body was read:",
    ]
    for source in state["phase_sources"][-12:]:
        lines.append(f"- {source['url']} | date={source['date']} | status={source['status']} | origin={source['origin']}")
    if state.get("contradictions"):
        lines.append("Contradictions:")
        for contradiction in state["contradictions"][:8]:
            lines.append(f"- {contradiction}")
    evidence_steps = []
    for step in (plan or [])[:12]:
        if not isinstance(step, dict) or not step.get("evidence"):
            continue
        evidence = step.get("evidence")
        if isinstance(evidence, list):
            evidence = "; ".join(str(x) for x in evidence[:8])
        evidence_steps.append(f"- {str(step.get('id') or '')}: {str(step.get('text') or '')[:120]} | evidence: {str(evidence)[:500]}")
    if evidence_steps:
        lines.append("Plan evidence:")
        lines.extend(evidence_steps)
    block = Message.system("\n".join(lines)[:5000])
    # messages[0] and messages[1] are the frozen system prefix (base prompt + v1.5.0 dynamic block).
    kept.insert(min(2, len(kept)), block)
    return kept


async def compress_history(llm: Any, messages: list[Any], lang: str='pl', keep_last: int=DEFAULT_KEEP_LAST, manual: bool=False, research_state: Any = None, plan: list[dict[str, Any]] | None = None) -> list[Any]:
    from app.core.schema import Message
    messages = sanitize_text_tree(messages or [])
    if not messages:
        return messages
    if manual:
        compacted, _archived = await compress_history_manual(llm, messages, lang=lang, keep_turns=2)
        return inject_research_state_block(compacted, research_state, plan)
    cut = _recent_cut(messages, keep_last)
    first_system = next((m for m in messages if _role(m) == 'system'), None)
    prior_state_msgs = [m for m in messages if _role(m) == 'system' and re.search(r'##\s*(?:Cel główny zadania|Main task goal)', str(getattr(m, 'content', '') or ''), re.I)]
    prior_state = '\n\n'.join(str(getattr(m, 'content', '') or '') for m in prior_state_msgs)
    other_systems = [m for m in messages if _role(m) == 'system' and m is not first_system and m not in prior_state_msgs]
    if cut <= 0 or cut >= len(messages):
        # Six recent turns may contain all history: summarize the older half and
        # shrink only their tool payloads, leaving the newest three turns untouched.
        pruned = prune_tool_outputs_by_turn(messages, keep_turns=3, max_chars=1600)
        if estimate_messages_tokens(pruned) >= estimate_messages_tokens(messages):
            return inject_research_state_block(messages, research_state, plan)
        turn = 0
        old_turns = []
        for message in messages:
            if _role(message) == 'user':
                turn += 1
            if _role(message) != 'system' and turn < max(1, turn_count(messages) - 2):
                old_turns.append(message)
        summary = ''
        if old_turns:
            compacted_by_id = {str(getattr(m, "tool_call_id", "") or ""): m for m in pruned if _role(m) == "tool"}
            old_turns = [compacted_by_id.get(str(getattr(m, "tool_call_id", "") or ""), m) if _role(m) == "tool" else m for m in old_turns]
            transcript = ('[POPRZEDNI STAN ZADANIA — SCAL Z NOWYMI FAKTAMI]\n' + prior_state + '\n\n' if prior_state else '') + _history_transcript(old_turns)
            if llm is not None:
                try:
                    ask = sanitize_text_tree([Message.user((COMPRESS_PROMPT_PL if lang == 'pl' else COMPRESS_PROMPT_EN) + transcript)])
                    response = await asyncio.wait_for(llm.ask(ask, tools=None, tool_choice='none'), timeout=SUMMARIZER_TIMEOUT_SECONDS)
                    result = response.to_message() if hasattr(response, 'to_message') else response
                    candidate = _strip_think(str(getattr(result, 'content', '') or ''))
                    required = ('## Cel główny zadania', '## Ustalenia i ograniczenia użytkownika', '## Zarejestrowane ślady (status wymaga weryfikacji)', '## Gdzie jesteśmy teraz / następny krok') if lang == 'pl' else ('## Main task goal', '## User decisions and constraints', '## Recorded traces (verification status)', '## Current position / next step')
                    if candidate and all(h in candidate for h in required):
                        summary = candidate[:TASK_STATE_MAX_CHARS]
                except Exception:
                    summary = ''
            if not summary:
                summary = _mechanical_summary(old_turns, lang, limit_chars=3600, prior_state=prior_state)
        non_state_systems = [m for m in messages if _role(m) == 'system' and m is not first_system and m not in prior_state_msgs]
        if summary:
            out = ([first_system] if first_system is not None else []) + non_state_systems + [Message.system(summary)]
            out.extend(m for m in pruned if _role(m) != 'system')
            if estimate_messages_tokens(out) < estimate_messages_tokens(messages):
                return inject_research_state_block(sanitize_text_tree(normalize_system_messages(out)), research_state, plan)
        return inject_research_state_block(sanitize_text_tree(normalize_system_messages(pruned)), research_state, plan)
    old = [m for m in messages[:cut] if _role(m) != 'system']
    recent = messages[cut:]
    old_compact = _manual_shrink_tool_results(old, 1600)
    transcript = _history_transcript(old_compact, content_limit=1800)
    if prior_state:
        transcript = '[POPRZEDNI STAN ZADANIA — OBOWIĄZKOWO SCAL, NIE NADPISUJ CELU]\n' + prior_state + '\n\n' + transcript
    summary = ''
    if llm is not None and transcript.strip():
        try:
            ask_messages = sanitize_text_tree([Message.user((COMPRESS_PROMPT_PL if lang == 'pl' else COMPRESS_PROMPT_EN) + transcript)])
            resp = await asyncio.wait_for(llm.ask(ask_messages, tools=None, tool_choice='none'), timeout=SUMMARIZER_TIMEOUT_SECONDS)
            msg = resp.to_message() if hasattr(resp, 'to_message') else resp
            summary = _strip_think(str(getattr(msg, 'content', '') or ''))
            required = ('## Cel główny zadania', '## Ustalenia i ograniczenia użytkownika', '## Zarejestrowane ślady (status wymaga weryfikacji)', '## Gdzie jesteśmy teraz / następny krok') if lang == 'pl' else ('## Main task goal', '## User decisions and constraints', '## Recorded traces (verification status)', '## Current position / next step')
            if not summary or any(h not in summary for h in required):
                summary = ''
            else:
                summary = summary[:TASK_STATE_MAX_CHARS]
        except Exception:
            summary = ''
    if not summary:
        summary = _mechanical_summary(old_compact, lang, prior_state=prior_state)
    old_chars = sum(len(str(getattr(m, 'content', '') or '')) + sum(len(str(getattr(tc, 'arguments', '') or '')) for tc in _tool_calls(m)) for m in old_compact)
    if len(summary) > max(1500, old_chars * 0.65):
        summary = _mechanical_summary(old_compact, lang, limit_chars=max(1800, min(5000, old_chars // 3)), prior_state=prior_state)
    out = []
    if first_system is not None: out.append(first_system)
    out.extend(other_systems)
    out.append(Message.system(summary))
    out.extend(prune_tool_outputs_by_turn(recent, keep_turns=3, max_chars=1600))
    if estimate_messages_tokens(out) >= estimate_messages_tokens(messages):
        summary = _mechanical_summary(old_compact, lang, limit_chars=1500, prior_state=prior_state)
        out = ([first_system] if first_system is not None else []) + other_systems + [Message.system(summary)]
        out.extend(prune_tool_outputs_by_turn(recent, keep_turns=3, max_chars=900))
    return inject_research_state_block(sanitize_text_tree(normalize_system_messages(out)), research_state, plan)


def _manual_recent_cut(messages: list[Any], keep_turns: int = 2) -> int:
    """Return a user-turn boundary, retaining only the newest complete turns."""
    users = [i for i, m in enumerate(messages or []) if _role(m) == "user"]
    keep = max(1, min(2, int(keep_turns or 2)))
    if len(users) <= keep:
        return 0
    cut = users[-keep]
    # The boundary is always at a user message, so every preceding assistant/tool
    # cycle stays together in the archived segment.
    return cut


def messages_to_archive_manual(messages: list[Any], keep_turns: int = 2) -> list[Any]:
    cut = _manual_recent_cut(messages, keep_turns)
    return [_redact_archived_message(m) for m in (messages or [])[:cut] if _role(m) != "system"]


def _manual_shrink_tool_results(messages: list[Any], limit: int = 700, preserve_latest_turn: bool = False) -> list[Any]:
    """Copy and cap every tool result without removing its tool_call_id/message."""
    copied = copy.deepcopy(messages or [])
    limit = max(240, int(limit))
    turn = 0
    message_turns = {}
    for index, message in enumerate(copied):
        if _role(message) == "user":
            turn += 1
        message_turns[index] = turn
    latest_turn = turn
    for index, message in enumerate(copied):
        if _role(message) != "tool" or (preserve_latest_turn and message_turns.get(index, 0) >= latest_turn):
            continue
        text = str(getattr(message, "content", "") or "")
        if len(text) <= limit:
            continue
        head = max(160, limit - 220)
        tail = min(140, max(40, limit - head))
        omitted = max(0, len(text) - head - tail)
        try:
            message.content = ("[WYNIK NARZĘDZIA SKRÓCONY — pełna odpowiedź zachowana w archiwum lokalnym]\n"
                              + text[:head] + f"\n[… pominięto {omitted} znaków …]\n" + text[-tail:])
        except Exception:
            pass
    return copied


async def compress_history_manual(llm: Any, messages: list[Any], lang: str = "pl",
                                  keep_turns: int = 2) -> tuple[list[Any], list[Any]]:
    """Aggressive user-requested compaction; returns compact messages and full archived prefix."""
    from app.core.schema import Message
    messages = sanitize_text_tree(messages or [])
    if not messages:
        return messages, []
    cut = _manual_recent_cut(messages, keep_turns)
    first_system = next((m for m in messages if _role(m) == "system"), None)
    other_systems = [m for m in messages if _role(m) == "system" and m is not first_system]
    old = [m for m in messages[:cut] if _role(m) != "system"]
    prior_state_msgs = [m for m in messages if _role(m) == "system" and re.search(r"##\s*(?:Cel główny zadania|Main task goal)", str(getattr(m, "content", "") or ""), re.I)]
    prior_state = "\n\n".join(str(getattr(m, "content", "") or "") for m in prior_state_msgs)
    other_systems = [m for m in other_systems if m not in prior_state_msgs]
    recent = [m for m in messages[cut:] if _role(m) != "system"]
    archived = messages_to_archive_manual(messages, keep_turns)

    # Compress tool payloads in the archived portion before giving it to the model.
    old_compact = _manual_shrink_tool_results(old, 520, preserve_latest_turn=False)
    summary = ""
    if old_compact:
        transcript = "\n".join(
            f"[{_role(m)}] {str(getattr(m, 'content', '') or '')[:1800]}"
            for m in old_compact if str(getattr(m, "content", "") or "").strip()
        )
        if llm is not None and transcript.strip():
            try:
                ask_messages = sanitize_text_tree([Message.user((COMPRESS_PROMPT_PL if lang == "pl" else COMPRESS_PROMPT_EN) + transcript)])
                response = await asyncio.wait_for(llm.ask(ask_messages, tools=None, tool_choice="none"), timeout=SUMMARIZER_TIMEOUT_SECONDS)
                result = response.to_message() if hasattr(response, "to_message") else response
                summary = _strip_think(str(getattr(result, "content", "") or ""))
                required = ("## Cel główny zadania", "## Ustalenia i ograniczenia użytkownika", "## Zarejestrowane ślady (status wymaga weryfikacji)", "## Gdzie jesteśmy teraz / następny krok") if lang == "pl" else ("## Main task goal", "## User decisions and constraints", "## Recorded traces (verification status)", "## Current position / next step")
                if not summary or any(h not in summary for h in required):
                    summary = ""
                else:
                    summary = summary[:TASK_STATE_MAX_CHARS]
            except Exception:
                summary = ""
        if not summary:
            summary = _mechanical_summary(old_compact, lang, limit_chars=3600, prior_state=prior_state)
        # Never let a model-generated summary grow beyond a compact continuation note.
        old_size = sum(len(str(getattr(m, "content", "") or "")) for m in old_compact)
        if len(summary) > max(1400, int(old_size * .45)):
            summary = _mechanical_summary(old_compact, lang, limit_chars=max(1800, min(3600, old_size // 5)), prior_state=prior_state)

    # Retain the newest two complete turns, but aggressively trim oversized tool
    # results there too. Their full originals are archived below. If there is no
    # archived prefix, derive a compact state from the retained turn before trimming.
    recent_compact = _manual_shrink_tool_results(recent, 1200, preserve_latest_turn=True)
    if not summary and any(_role(m) == "tool" and len(str(getattr(m, "content", "") or "")) > 760 for m in recent):
        summary = _mechanical_summary(recent, lang, limit_chars=2600, prior_state=prior_state)
    out = []
    if first_system is not None:
        out.append(first_system)
    out.extend(other_systems)
    if summary:
        out.append(Message.system(summary))
    out.extend(recent_compact)

    # A second mechanical pass guarantees a meaningful reduction for very large
    # tool payloads even when the summarizer fails or returns a verbose answer.
    if estimate_messages_tokens(out) >= estimate_messages_tokens(messages):
        recent_compact = _manual_shrink_tool_results(recent, 600, preserve_latest_turn=True)
        out = ([first_system] if first_system is not None else []) + other_systems
        if old:
            out.append(Message.system(_mechanical_summary(old_compact, lang, limit_chars=2200, prior_state=prior_state)))
        out.extend(recent_compact)
    out, full_user_payloads_pruned = prune_large_user_payloads(out)
    archived.extend(full_user_payloads_pruned)
    return sanitize_text_tree(normalize_system_messages(out)), sanitize_text_tree(archived)
