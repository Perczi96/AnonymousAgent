"""Deterministic context accounting, safe history pruning and compression."""
from __future__ import annotations
import copy, json, re
from typing import Any

DEFAULT_MAX_MESSAGES=120
DEFAULT_KEEP_LAST=18
DEFAULT_TOKEN_BUDGET=30000


def estimate_tokens(text: str) -> int:
    # Conservative lightweight estimate. Calibrated by provider usage in the session UI.
    return max(0, (len(text)+3)//4)


def _role(m):
    r=getattr(m,'role',None); return r.value if hasattr(r,'value') else str(r or '')

def _tool_calls(m): return getattr(m,'tool_calls',None) or []

def message_payload(m: Any) -> dict:
    """API-relevant message fields only; deliberately excludes reasoning and UI metadata."""
    role=_role(m); out={'role':role}
    content=getattr(m,'content',None)
    if content is not None: out['content']=_strip_think(str(content))
    name=getattr(m,'name',None)
    if name: out['name']=name
    tcid=getattr(m,'tool_call_id',None)
    if tcid: out['tool_call_id']=tcid
    calls=[]
    for tc in _tool_calls(m):
        fn=getattr(tc,'function',None)
        nm=getattr(tc,'name',None) or getattr(fn,'name',None) or ''
        args=getattr(tc,'arguments',None)
        if args is None: args=getattr(fn,'arguments',None)
        if isinstance(args,dict): args=json.dumps(args,ensure_ascii=False,separators=(',',':'))
        if args is None: args=''
        calls.append({'id':getattr(tc,'id',''),'type':'function','function':{'name':nm,'arguments':str(args)}})
    if calls: out['tool_calls']=calls
    return out

def _strip_think(text: str) -> str:
    text=re.sub(r'<think(?:\s[^>]*)?>[\s\S]*?</think\s*>','',text,flags=re.I)
    text=re.sub(r'<\|(?:think|thinking)\|>[\s\S]*?<\|/\s*(?:think|thinking)\s*\|>','',text,flags=re.I)
    return text.strip()

def estimate_messages_tokens(messages: list[Any]) -> int:
    raw=json.dumps([message_payload(m) for m in (messages or [])],ensure_ascii=False,separators=(',',':'))
    return estimate_tokens(raw)

def estimate_payload(messages: list[Any], tools: list[dict] | None = None, system_prompt: str='') -> dict:
    tool_list=tools or []
    serialized_msgs=[message_payload(m) for m in (messages or [])]
    sys_chars=sum(len(str(m.get('content') or '')) for m in serialized_msgs if m.get('role')=='system')
    memory_text='\n'.join(str(m.get('content') or '') for m in serialized_msgs if m.get('role')=='system' and 'KONTEKST PAMIĘCI' in str(m.get('content') or '')); memory_chars=len(memory_text)
    history=[m for m in serialized_msgs if m.get('role')!='system']
    built=[];mcp=[]
    for t in tool_list:
        raw=json.dumps(t,ensure_ascii=False,separators=(',',':'))
        if str((t.get('function') or {}).get('name','')).startswith(('mcp__','mcp_')):mcp.append(t)
        else:built.append(t)
    parts={'system_memory':{'chars':memory_chars,'tokens':estimate_tokens(memory_text) if memory_chars else 0},'system_prompt':{'chars':max(0,sys_chars-memory_chars),'tokens':estimate_tokens('x'*(max(0,sys_chars-memory_chars)))},'builtin_tools':{'count':len(built),'chars':len(json.dumps(built,ensure_ascii=False,separators=(',',':'))),'tokens':estimate_tokens(json.dumps(built,ensure_ascii=False,separators=(',',':')))},'mcp_tools':{'count':len(mcp),'chars':len(json.dumps(mcp,ensure_ascii=False,separators=(',',':'))),'tokens':estimate_tokens(json.dumps(mcp,ensure_ascii=False,separators=(',',':')))},'history':{'messages':len(history),'chars':len(json.dumps(history,ensure_ascii=False,separators=(',',':'))),'tokens':estimate_tokens(json.dumps(history,ensure_ascii=False,separators=(',',':')))}}
    total_raw=json.dumps({'messages':serialized_msgs,'tools':tool_list},ensure_ascii=False,separators=(',',':'))
    parts['total']={'chars':len(total_raw),'tokens':estimate_tokens(total_raw)}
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

def messages_to_archive(messages: list[Any], keep_last: int=DEFAULT_KEEP_LAST) -> list[Any]:
    cut=_recent_cut(messages,keep_last)
    return [m for m in messages[:cut] if _role(m)!='system']

def prune_tool_outputs(messages: list[Any], recent_results: int=6, max_chars: int=1400, recent_max_chars: int=6000, total_tokens: int|None=None) -> list[Any]:
    """Copy messages and mechanically shrink older tool outputs, preserving tool-call IDs."""
    copied=copy.deepcopy(messages or [])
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
        try:m.content=new
        except Exception:pass
    # Strip private reasoning from API copy only.
    for m in copied:
        try:
            if hasattr(m,'reasoning'):m.reasoning=None
            if hasattr(m,'reasoning_content'):m.reasoning_content=None
            if getattr(m,'content',None):m.content=_strip_think(str(m.content))
        except Exception:pass
    return copied

COMPRESS_PROMPT_PL=("Skompresuj wcześniejszą historię do rzeczowego zapisu kontynuacyjnego. ZACHOWAJ DOKŁADNIE twarde fakty: nazwy plików, ścieżki, komendy, identyfikatory, parametry, decyzje użytkownika, ograniczenia, aktualny cel, wykonane działania, istotne wyniki, błędy/rozwiązania i następne kroki. Nie zgaduj ani nie uogólniaj tych konkretów. Nie powtarzaj wielkich wyników narzędzi; zaznacz, że zostały odczytane. Nie wymyślaj. Polski. Limit 2500 tokenów.\n\n")
COMPRESS_PROMPT_EN=("Summarize earlier history into a factual continuation record: goals, requirements, decisions, constraints, completed actions, important findings, names/paths/IDs, errors and fixes, current state and next steps. Avoid reproducing large tool outputs; note they were inspected. Do not invent. Limit 2500 tokens.\n\n")

def full_tool_outputs_pruned(original: list[Any], compacted: list[Any]) -> list[Any]:
    """Return original tool messages whose matching compacted result was shortened."""
    by_id={str(getattr(m,"tool_call_id","") or ""):m for m in compacted if _role(m)=="tool"}
    out=[]
    for m in original or []:
        if _role(m)!="tool":continue
        tid=str(getattr(m,"tool_call_id","") or "");new=by_id.get(tid)
        if new and len(str(getattr(m,"content","") or ""))>len(str(getattr(new,"content","") or "")):
            out.append(copy.deepcopy(m))
    return out


def _mechanical_summary(old: list[Any], lang='pl', limit_chars=5000) -> str:
    rows=[]
    for m in old:
        role=_role(m); c=_strip_think(str(getattr(m,'content','') or ''))
        if role=='tool' and len(c)>900:c=c[:650]+' … [wynik skrócony; pełny zachowany w archiwum] … '+c[-180:]
        if c:rows.append(f"[{role}] {c}")
        for tc in _tool_calls(m):
            fn=getattr(tc,'function',None);name=getattr(tc,'name',None) or getattr(fn,'name',None) or 'tool';args=getattr(tc,'arguments',None) or getattr(fn,'arguments',None) or ''
            rows.append(f"[wywołanie {name}] {str(args)[:500]}")
    result='\n'.join(rows)
    if len(result)>limit_chars:result=result[:limit_chars]+'\n[… starsze szczegóły mechanicznie pominięte …]'
    title='## Mechaniczny skrót wcześniejszej historii (fallback)\n' if lang=='pl' else '## Mechanical history summary (fallback)\n'
    return title+result

async def compress_history(llm: Any, messages: list[Any], lang: str='pl', keep_last: int=DEFAULT_KEEP_LAST, manual: bool=False) -> list[Any]:
    from nanomuse.schema import Message
    if not messages:return messages
    if manual:
        compacted, _archived = await compress_history_manual(llm, messages, lang=lang, keep_turns=2)
        return compacted
    cut=_recent_cut(messages,keep_last)
    if cut<=0 or cut>=len(messages):
        # If recent history itself is oversized, prune older tool results in a copy.
        pruned=prune_tool_outputs(messages,recent_results=6,max_chars=10000,recent_max_chars=12000)
        return pruned if estimate_messages_tokens(pruned)<estimate_messages_tokens(messages) else messages
    first_system=next((m for m in messages if _role(m)=='system'),None)
    other_systems=[m for m in messages if _role(m)=='system' and m is not first_system]
    old=[m for m in messages[:cut] if _role(m)!='system']
    recent=messages[cut:]
    # Include any older memory/system notes in the summary, except the base prompt.
    transcript='\n'.join(f"[{_role(m)}] {str(getattr(m,'content','') or '')[:5000]}" for m in messages[:cut] if _role(m)!='system')
    summary=''
    if llm is not None and transcript.strip():
        try:
            resp=await llm.ask([Message.user((COMPRESS_PROMPT_PL if lang=='pl' else COMPRESS_PROMPT_EN)+transcript)],tools=None,tool_choice='none')
            msg=resp.to_message() if hasattr(resp,'to_message') else resp
            summary=_strip_think(str(getattr(msg,'content','') or ''))
            if not summary or len(summary)>12000:raise ValueError('summary empty/too long')
        except Exception:
            summary=''
    if not summary:summary=_mechanical_summary(old,lang)
    # Bound summary and ensure it is not larger than the removed segment.
    old_chars=sum(len(str(getattr(m,'content','') or ''))+sum(len(str(getattr(tc,'arguments','') or '')) for tc in _tool_calls(m)) for m in old)
    if len(summary)>max(1500,old_chars*0.65):summary=_mechanical_summary(old,lang,limit_chars=max(900,min(5000,old_chars//3)))
    out=[]
    if first_system is not None:out.append(first_system)
    out.extend(other_systems)
    out.append(Message.system(summary))
    out.extend(prune_tool_outputs(recent,recent_results=6,max_chars=1400,recent_max_chars=12000))
    # Guarantee measurable reduction with mechanical pruning if summary itself fails.
    if estimate_messages_tokens(out)>=estimate_messages_tokens(messages):
        summary=_mechanical_summary(old,lang,limit_chars=1200)
        out=[]
        if first_system is not None:out.append(first_system)
        out.extend(other_systems)
        out.append(Message.system(summary));out.extend(prune_tool_outputs(recent,recent_results=6,max_chars=1000,recent_max_chars=12000))
    return out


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
    return [copy.deepcopy(m) for m in (messages or [])[:cut] if _role(m) != "system"]


def _manual_shrink_tool_results(messages: list[Any], limit: int = 700) -> list[Any]:
    """Copy and cap every tool result without removing its tool_call_id/message."""
    copied = copy.deepcopy(messages or [])
    limit = max(240, int(limit))
    for message in copied:
        if _role(message) != "tool":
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
    from nanomuse.schema import Message
    if not messages:
        return messages, []
    cut = _manual_recent_cut(messages, keep_turns)
    first_system = next((m for m in messages if _role(m) == "system"), None)
    other_systems = [m for m in messages if _role(m) == "system" and m is not first_system]
    old = [m for m in messages[:cut] if _role(m) != "system"]
    recent = [m for m in messages[cut:] if _role(m) != "system"]
    archived = messages_to_archive_manual(messages, keep_turns)

    # Compress tool payloads in the archived portion before giving it to the model.
    old_compact = _manual_shrink_tool_results(old, 520)
    summary = ""
    if old_compact:
        transcript = "\n".join(
            f"[{_role(m)}] {str(getattr(m, 'content', '') or '')[:1800]}"
            for m in old_compact if str(getattr(m, "content", "") or "").strip()
        )
        if llm is not None and transcript.strip():
            try:
                response = await llm.ask([Message.user((COMPRESS_PROMPT_PL if lang == "pl" else COMPRESS_PROMPT_EN) + transcript)],
                                         tools=None, tool_choice="none")
                result = response.to_message() if hasattr(response, "to_message") else response
                summary = _strip_think(str(getattr(result, "content", "") or ""))
                if not summary or len(summary) > 7000:
                    summary = ""
            except Exception:
                summary = ""
        if not summary:
            summary = _mechanical_summary(old_compact, lang, limit_chars=1800)
        # Never let a model-generated summary grow beyond a compact continuation note.
        old_size = sum(len(str(getattr(m, "content", "") or "")) for m in old_compact)
        if len(summary) > max(900, int(old_size * .45)):
            summary = _mechanical_summary(old_compact, lang, limit_chars=max(700, min(1800, old_size // 5)))

    # Retain the newest two complete turns, but aggressively trim oversized tool
    # results there too. Their full originals are archived below.
    recent_compact = _manual_shrink_tool_results(recent, 760)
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
        recent_compact = _manual_shrink_tool_results(recent, 360)
        out = ([first_system] if first_system is not None else []) + other_systems
        if old:
            out.append(Message.system(_mechanical_summary(old_compact, lang, limit_chars=1000)))
        out.extend(recent_compact)
    return out, archived
