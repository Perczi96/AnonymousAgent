from __future__ import annotations

import asyncio
from bisect import bisect_right
import csv
import json
import os
import re
import shutil
import subprocess
import time
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from nanomuse.tools import Files as NanoFiles
from nanomuse.tools.files import shown_path


class NemoFiles(NanoFiles):
    """Workspace files with bounded character pagination and whole-file metrics."""
    description: str = "Workspace files: read with offset/limit/tail; write, append, list, search. Reads report exact character/line ranges; writes report whole-file words, lines and chars."
    parameters: dict[str, Any] = {
        "type": "object", "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["read", "write", "append", "list", "search"]},
            "path": {"type": "string", "description": "Workspace-relative file path."},
            "content": {"type": "string"}, "pattern": {"type": "string"},
            "offset": {"type": "integer", "minimum": 0, "description": "Character offset from the start (read only)."},
            "limit": {"type": "integer", "minimum": 1, "maximum": 50000, "description": "Maximum characters to read."},
            "tail": {"type": "integer", "minimum": 1, "maximum": 50000, "description": "Read this many final characters; overrides offset."},
        }, "required": ["action"]
    }

    @staticmethod
    def _metrics(text: str) -> tuple[int, int, int]:
        return len(re.findall(r"\S+", text)), len(text.splitlines()), len(text)

    async def execute(self, action: str = "", path: str | None = None, content: str | None = None,
                      pattern: str | None = None, offset: int = 0, limit: int = 12000,
                      tail: int | None = None, **kwargs: Any) -> ToolResult:
        allowed = {"action", "path", "content", "pattern", "offset", "limit", "tail"}
        unknown = sorted(set(kwargs) - allowed)
        if unknown:
            return ToolResult.fail(f"Nieznane parametry: {', '.join(unknown)}. Dozwolone: action, path, content, pattern, offset, limit, tail.")
        if action == "read":
            try:
                start = max(0, int(offset or 0))
                cap = max(1, min(50000, int(limit or 12000)))
                tail_count = max(1, min(50000, int(tail))) if tail is not None else None
                target = self._resolve(path, must_exist=True)
                if target.is_dir():
                    return await super().execute(action="list", path=path)
                if target.suffix.lower() == ".pdf":
                    base = await super().execute(action="read", path=path)
                    if not base.ok:
                        return base
                    full = str(base.output or "")
                else:
                    full = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
                total = len(full)
                total_lines = len(full.splitlines())
                if tail_count is not None:
                    start = max(0, total - tail_count)
                end = min(total, start + cap) if tail_count is None else total
                chunk = full[start:end]
                if chunk:
                    # Use exact line-start offsets so a chunk ending on a newline
                    # does not count the following (non-existent) line.
                    line_starts = [0]
                    for line in full.splitlines(keepends=True):
                        line_starts.append(line_starts[-1] + len(line))
                    first_line = bisect_right(line_starts, start)
                    last_line = bisect_right(line_starts, end - 1)
                else:
                    first_line = last_line = 0
                header = f"chars {start + 1 if chunk else 0}–{end} of {total} (offset/limit/tail w znakach), lines {first_line}–{last_line} of {total_lines}"
                return ToolResult(output=f"{header}\n{chunk}")
            except Exception as exc:
                return ToolResult.fail(f"files.read: {type(exc).__name__}: {exc}")
        if action in {"write", "append"}:
            try:
                if content is None:
                    return ToolResult.fail("`content` is required")
                from nanomuse.tools.files import unescape_flat
                content, fixed = unescape_flat(content)
                target = self._resolve(path)
                target.parent.mkdir(parents=True, exist_ok=True)
                separator = ""
                if action == "append" and target.exists() and target.is_file() and target.stat().st_size:
                    with target.open("rb") as fh:
                        fh.seek(-1, 2)
                        if fh.read(1) not in (b"\n", b"\r") and content and not content.startswith(("\n", "\r")):
                            separator = "\n"
                with target.open("a" if action == "append" else "w", encoding="utf-8", newline="") as fh:
                    fh.write(separator); fh.write(content)
                whole = await asyncio.to_thread(target.read_text, encoding="utf-8", errors="replace")
                words, lines, chars = self._metrics(whole)
                note = "; escaped newlines normalized" if fixed else ""
                verb = "Appended" if action == "append" else "Wrote"
                return ToolResult(output=f"{verb} {len(content)} chars to {shown_path(target, self.workspace)}; file total: words {words}, lines {lines}, chars {chars}{note}")
            except (PermissionError, FileNotFoundError, IsADirectoryError, OSError) as exc:
                return ToolResult.fail(str(exc))
        if offset not in (0, None) or tail is not None or limit not in (12000, None):
            return ToolResult.fail("offset/limit/tail są dostępne wyłącznie dla action=read.")
        return await super().execute(action=action, path=path, content=content, pattern=pattern, **kwargs)


from nanomuse.schema import RiskLevel, ToolResult
from nanomuse.tools.base import BaseTool
from nanomuse.tools.web import WebSearch


def _within(path: Path, root: Path) -> bool:
    try: path.resolve().relative_to(root.resolve()); return True
    except Exception: return False

class _PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _safe_url(newurl)
        return super().redirect_request(req,fp,code,msg,headers,newurl)
PUBLIC_OPENER=build_opener(_PublicRedirect())

def _safe_url(url: str) -> str:
    import ipaddress
    import socket
    u = urlparse((url or '').strip())
    if u.scheme not in ('https', 'http') or not u.hostname:
        raise ValueError('Dozwolone są wyłącznie adresy HTTP/HTTPS.')
    if u.username or u.password:
        raise ValueError('Dane uwierzytelniające w URL są zablokowane.')
    host = u.hostname.lower().rstrip('.')
    if host in ('localhost', 'localhost.localdomain') or host.endswith(('.local', '.localhost', '.internal')):
        raise ValueError('Adres lokalny zablokowany.')
    try:
        ips = [ipaddress.ip_address(host)]
    except ValueError:
        try:
            infos = socket.getaddrinfo(host, None)
        except OSError as exc:
            raise ValueError('Nie udało się rozwiązać nazwy hosta (fail-closed).') from exc
        ips = []
        for info in infos:
            try:
                ips.append(ipaddress.ip_address(info[4][0]))
            except (IndexError, ValueError):
                continue
        if not ips:
            raise ValueError('Brak rozwiązanego adresu IP dla hosta (fail-closed).')
    _SPECIAL_NETS = (
        ipaddress.ip_network('0.0.0.0/8'),
        ipaddress.ip_network('100.64.0.0/10'),   # CGNAT (RFC 6598)
        ipaddress.ip_network('192.0.0.0/24'),
        ipaddress.ip_network('192.0.2.0/24'),
        ipaddress.ip_network('198.18.0.0/15'),
        ipaddress.ip_network('198.51.100.0/24'),
        ipaddress.ip_network('203.0.113.0/24'),
        ipaddress.ip_network('240.0.0.0/4'),
        ipaddress.ip_network('255.255.255.255/32'),
        ipaddress.ip_network('100::/64'),
        ipaddress.ip_network('2001:db8::/32'),
    )
    for raw_ip in ips:
        ip = getattr(raw_ip, 'ipv4_mapped', None) or raw_ip
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
            or any(ip in net for net in _SPECIAL_NETS)
        ):
            raise ValueError('Adres prywatny/lokalny/specjalny zablokowany.')
    return url

class FileEditTool(BaseTool):
    name: str = 'file_edit'
    description: str = 'Precyzyjna edycja tekstu w istniejącym pliku: replace unikalnego fragmentu lub zamiana linii. Zawsze waliduje liczbę dopasowań i backup pliku przed zapisem.'
    parameters: ClassVar[dict] = {'type':'object','properties':{'path':{'type':'string'},'old_text':{'type':'string'},'new_text':{'type':'string'},'expected_matches':{'type':'integer','default':1},'backup':{'type':'boolean','default':True}},'required':['path','old_text','new_text']}
    risk: RiskLevel = RiskLevel.MODERATE
    reads_private_data: bool = True
    workspace:Path
    root:Path
    full_access:bool=False
    async def execute(self,path='',old_text='',new_text='',expected_matches=1,backup=True,**_):
        try:
            p=Path(os.path.expanduser(path)); p=p if p.is_absolute() else self.workspace/p
            p=p.resolve()
            allowed=_within(p,self.workspace) or (self.full_access and _within(p,self.root))
            if not allowed: return ToolResult.fail('file_edit: ścieżka poza dozwolonym obszarem.')
            if not p.is_file(): return ToolResult.fail('Plik nie istnieje lub nie jest zwykłym plikiem.')
            if not old_text: return ToolResult.fail('old_text nie może być pusty.')
            text=p.read_text(encoding='utf-8')
            count=text.count(old_text)
            if count!=int(expected_matches): return ToolResult.fail(f'Walidacja przerwana: znaleziono {count} dopasowań, oczekiwano {expected_matches}. Plik bez zmian.')
            if backup:
                bp=p.with_name(p.name+'.bak_'+time.strftime('%Y%m%d_%H%M%S'))
                bp.write_text(text,encoding='utf-8')
            new=text.replace(old_text,new_text,int(expected_matches))
            tmp=p.with_name(p.name+'.nemo_tmp')
            tmp.write_text(new,encoding='utf-8')
            os.replace(tmp,p)
            return ToolResult(output=f'Zmieniono dokładnie {count} fragment(ów): {p}'+(f'\nBackup: {bp}' if backup else ''))
        except Exception as e:return ToolResult.fail(f'file_edit: {type(e).__name__}: {e}')

# --- 4-Category Memory System (ETAP 2) ---
VALID_MEMORY_CATEGORIES = ("user", "project", "episodic", "knowledge")
CATEGORY_LABELS = {
    "user": "👤 Użytkownik",
    "project": "📁 Projekt",
    "episodic": "📚 Lekcje",
    "knowledge": "🧠 Wiedza",
}

def _migrate_memory_entry(entry: dict) -> dict:
    """Migruje stary wpis bez kategorii do nowego formatu (kompatybilność wsteczna)."""
    if "category" not in entry:
        # Jeśli ma tag "użytkownik" -> user, inaczej knowledge
        tags = [t.lower() for t in entry.get("tags", [])]
        if "użytkownik" in tags or "user" in tags:
            entry["category"] = "user"
        else:
            entry["category"] = "knowledge"
    return entry

def _load_memory_with_migration(root: Path) -> list[dict]:
    """Compatibility loader backed by SQLite MemoryStore (active, unexpired entries)."""
    from app.memory_store import MemoryStore

    return MemoryStore(root).list_entries(status="active", limit=500)


def _save_memory(root: Path, rows: list[dict]) -> None:
    """Legacy helper retained only for backwards compatibility; use MemoryStore directly."""
    from app.storage_safety import atomic_write_json

    p = root / "data" / "memory.json"
    atomic_write_json(p, rows, mode=0o600, keep_backup=True, fsync_dir=True, validator=lambda x: isinstance(x, list))


class MemoryTool(BaseTool):
    name: str = 'memory'
    description: str = "Trwała pamięć wyłącznie dla faktów, preferencji i lekcji. Nie używaj do roboczych ledgerów ani notatek zadania; dłuższe treści zapisuj przez files."
    parameters: ClassVar[dict] = {
        'type': 'object',
        'properties': {
            'action': {'type': 'string', 'enum': ['save', 'search', 'list', 'delete']},
            'text': {'type': 'string'},
            'tags': {'type': 'array', 'items': {'type': 'string'}},
            'id': {'type': 'string'},
            'limit': {'type': 'integer', 'default': 20},
            'category': {'type': 'string', 'enum': ['user', 'project', 'episodic', 'knowledge']},
            'project': {'type': 'string'},
        },
        'required': ['action']
    }
    root: Path

    def _store(self):
        from app.memory_store import MemoryStore

        return MemoryStore(self.root)

    async def execute(self, action='list', text='', tags=None, id='', limit=20, category='', project='', **_):
        from app.memory_store import (
            MAX_TOOL_TAG_LEN,
            MAX_TOOL_TAGS,
            MAX_TOOL_TEXT_LEN,
            MemoryStoreError,
            normalize_category_lossy,
        )

        store = self._store()
        try:
            if action == 'save':
                cleaned = str(text or '').strip()
                if not cleaned:
                    return ToolResult.fail('Podaj treść pamięci.')
                if len(cleaned) > MAX_TOOL_TEXT_LEN:
                    return ToolResult.fail(
                        f"Pojedynczy wpis pamięci może mieć maksymalnie 1000 znaków (otrzymano {len(cleaned)}). Dłuższe notatki i artefakty zadania zapisz narzędziem files."
                    )
                cat = normalize_category_lossy(category)
                rec = store.add_entry(
                    text=cleaned,
                    category=cat,
                    project=str(project or '').strip(),
                    tags=tags or [],
                    source='tool_memory',
                    max_text_len=MAX_TOOL_TEXT_LEN,
                    max_tags=MAX_TOOL_TAGS,
                    max_tag_len=MAX_TOOL_TAG_LEN,
                )
                return ToolResult(output=f"Zapisano pamięć [{CATEGORY_LABELS.get(cat, cat)}] {rec['id']}")

            cat_filter = None
            if category:
                raw_cat = str(category).strip().lower()
                if raw_cat in VALID_MEMORY_CATEGORIES:
                    cat_filter = raw_cat
            proj_filter = str(project).strip() if project else None
            try:
                cap = max(1, min(int(limit), 100))
            except (TypeError, ValueError):
                cap = 20

            if action == 'list':
                rows = store.list_entries(
                    status='active',
                    category=cat_filter,
                    project=proj_filter,
                    limit=cap,
                )
                return ToolResult(output=json.dumps(rows, ensure_ascii=False, indent=2))

            if action == 'search':
                rows = store.search_entries(
                    str(text or ''),
                    status='active',
                    category=cat_filter,
                    project=proj_filter,
                    limit=cap,
                )
                return ToolResult(output=json.dumps(rows, ensure_ascii=False, indent=2))

            if action == 'delete':
                if not id:
                    return ToolResult.fail('delete wymaga id.')
                deleted = store.delete_entry(str(id))
                if not deleted:
                    return ToolResult.fail('Nie znaleziono id.')
                return ToolResult(output='Usunięto rekord pamięci ' + str(id))

            return ToolResult.fail('Nieznana akcja.')
        except MemoryStoreError as exc:
            return ToolResult.fail(f'memory ({exc.code}): {exc}')

class DownloadFileTool(BaseTool):
    name: str = 'download_file'
    description: str = 'Pobiera zwykły plik użytkownika z publicznego URL do workspace/downloads. Nie służy do instalacji narzędzi.'
    parameters: ClassVar[dict] = {'type':'object','properties':{'url':{'type':'string'},'filename':{'type':'string'},'max_mb':{'type':'integer','default':30}},'required':['url']}
    risk: RiskLevel = RiskLevel.MODERATE; egress: bool = True
    workspace:Path
    async def execute(self,url='',filename='',max_mb=30,**_):
        try:
            url=_safe_url(url);d=self.workspace/'downloads';d.mkdir(parents=True,exist_ok=True)
            name=Path(filename or urlparse(url).path.split('/')[-1] or 'download.bin').name
            name=re.sub(r'[^\w. -]','_',name)[:150] or 'download.bin'
            out=(d/name).resolve()
            if not _within(out,d):return ToolResult.fail('Nieprawidłowa nazwa pliku.')
            req=Request(url,headers={'User-Agent':'AnonymousAgent/1.0'})
            limit=max(1,min(int(max_mb),100))*1024*1024
            def fetch():
                with PUBLIC_OPENER.open(req,timeout=30) as resp:
                    _safe_url(resp.geturl());length=resp.headers.get('Content-Length')
                    if length and int(length)>limit:raise ValueError('Plik przekracza limit.')
                    return resp.read(limit+1)
            data=await asyncio.to_thread(fetch)
            if len(data)>limit:return ToolResult.fail('Plik przekracza limit.')
            out.write_bytes(data)
            return ToolResult(output=f'Pobrano {len(data)} bajtów: {out}')
        except Exception as e:return ToolResult.fail(f'download_file: {type(e).__name__}: {e}')

class DocumentReadTool(BaseTool):
    name: str = 'document_read'
    description: str = 'Czyta PDF (pdftotext), DOCX, XLSX, CSV/TSV i metadane obrazów; zwraca tekst lub podgląd tabel.'
    parameters: ClassVar[dict] = {'type':'object','properties':{'path':{'type':'string'},'max_chars':{'type':'integer','default':12000},'sheet':{'type':'string'},'page':{'type':'integer','minimum':1}},'required':['path']}
    workspace:Path
    root:Path
    full_access:bool=False
    reads_private_data: bool = True
    async def execute(self,path='',max_chars=12000,sheet='',page=None,**_):
        try:
            p=Path(os.path.expanduser(path));p=p if p.is_absolute() else self.workspace/p;p=p.resolve()
            if not (_within(p,self.workspace) or (self.full_access and _within(p,self.root))):return ToolResult.fail('document_read: ścieżka poza dozwolonym obszarem.')
            if not p.is_file():return ToolResult.fail('Plik nie istnieje.')
            cap=max(1000,min(int(max_chars),50000));ext=p.suffix.lower();out=''
            if ext in ('.csv','.tsv'):
                with p.open('r',encoding='utf-8-sig',newline='') as f:
                    rows=list(csv.reader(f,delimiter='\t' if ext=='.tsv' else ','))[:100]
                out='\n'.join(' | '.join(row[:40]) for row in rows)
            elif ext=='.docx':
                from app.attachments import safe_read_zip_member
                with zipfile.ZipFile(p) as z:
                    xml=safe_read_zip_member(z, 'word/document.xml')
                root=ET.fromstring(xml);ns={'w':'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
                paras=[]
                for par in root.findall('.//w:p',ns):
                    paras.append(''.join(t.text or '' for t in par.findall('.//w:t',ns)))
                out='\n'.join(paras)
            elif ext=='.xlsx':
                from app.attachments import safe_read_zip_member
                with zipfile.ZipFile(p) as z:
                    wb=ET.fromstring(safe_read_zip_member(z, 'xl/workbook.xml'));ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main','r':'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}
                    rels=ET.fromstring(safe_read_zip_member(z, 'xl/_rels/workbook.xml.rels'))
                    relmap={x.attrib['Id']:x.attrib['Target'] for x in rels}
                    sheets=[(s.attrib.get('name','Sheet'),relmap.get(s.attrib.get('{'+ns['r']+'}id'),'')) for s in wb.findall('.//m:sheet',ns)]
                    if sheet and sheet not in [x[0] for x in sheets]:return ToolResult.fail('Nie znaleziono arkusza: '+sheet)
                    target=next((x for x in sheets if x[0]==sheet),sheets[0] if sheets else None)
                    if not target:return ToolResult.fail('Brak arkuszy.')
                    t=target[1].lstrip('/')
                    if not t.startswith('xl/'):t='xl/'+t
                    ss=[]
                    if 'xl/sharedStrings.xml' in z.namelist():
                        sr=ET.fromstring(safe_read_zip_member(z, 'xl/sharedStrings.xml'));ss=[''.join(v.text or '' for v in x.findall('.//m:t',ns)) for x in sr.findall('m:si',ns)]
                    sh=ET.fromstring(safe_read_zip_member(z, t));rows=[]
                    for row in sh.findall('.//m:row',ns)[:100]:
                        cells=[]
                        for c in row.findall('m:c',ns)[:40]:
                            v=c.find('m:v',ns);val=v.text if v is not None else ''
                            if c.attrib.get('t')=='s' and val.isdigit() and int(val)<len(ss):val=ss[int(val)]
                            cells.append(f"{c.attrib.get('r','')}={val}")
                        rows.append(' | '.join(cells))
                    out=f'Arkusz: {target[0]}\n'+ '\n'.join(rows)
            elif ext=='.pdf':
                exe=shutil.which('pdftotext')
                if not exe:return ToolResult.fail('PDF: brak pdftotext; zainstaluj poppler-utils.')
                cmd=[exe,'-layout']
                if page is not None:cmd.extend(['-f',str(max(1,int(page))),'-l',str(max(1,int(page)))])
                cmd.extend([str(p),'-'])
                r=await asyncio.to_thread(subprocess.run,cmd,capture_output=True,text=True,timeout=45)
                if r.returncode:return ToolResult.fail(r.stderr[:1000])
                out=(f'PDF page {int(page)}\n' if page is not None else '')+r.stdout
            elif ext in ('.png','.jpg','.jpeg','.webp','.gif','.bmp','.tiff'):
                try:
                    from PIL import Image
                    im=Image.open(p);out=f'Obraz: format={im.format}, size={im.size}, mode={im.mode}, metadata={dict(im.info)}'
                except Exception:
                    out=f'Obraz: {p.name}, rozmiar={p.stat().st_size} B; Pillow nie jest dostępny.'
            else:return ToolResult.fail(f'Nieobsługiwany typ: {ext}')
            from app.provenance import wrap_untrusted_content
            clipped=out[:cap]+(f'\n[ucięto do {cap} znaków]' if len(out)>cap else '')
            return ToolResult(output=wrap_untrusted_content(clipped, source='attachment', origin=p.name))
        except Exception as e:return ToolResult.fail(f'document_read: {type(e).__name__}: {e}')


class NemoWebSearch(WebSearch):
    """Layered web search: optional APIs, DDGS engines, then independent HTTP search."""
    description: str = "Returns search snippets only, not read sources. Query count is determined by the task or active skill."
    parameters: ClassVar[dict] = {
        'type': 'object',
        'properties': {
            'query': {'type': 'string'},
            'max_results': {'type': 'integer', 'minimum': 1, 'maximum': 20},
            'region': {'type': 'string', 'description': 'Region such as pl-pl or us-en; auto-detected when omitted.'},
        },
        'required': ['query'],
    }
    DDGS_BACKENDS: ClassVar[tuple[str, ...]] = ('yahoo', 'duckduckgo', 'brave', 'startpage', 'mojeek')
    HTTP_TIMEOUT: ClassVar[float] = 8.5
    USER_AGENT: ClassVar[str] = 'Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0'
    HTTP_HEADERS: ClassVar[dict[str, str]] = {
        'User-Agent': USER_AGENT,
        'Accept': 'application/rss+xml,application/xml,text/html,application/xhtml+xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'pl-PL,pl;q=0.9,en;q=0.8',
        'Cache-Control': 'no-cache',
    }

    @staticmethod
    def _region_for_query(query: str, region: str = '') -> str:
        requested = (region or '').strip().lower()
        aliases = {
            'pl': 'pl-pl', 'en': 'us-en', 'en-us': 'us-en', 'en-gb': 'uk-en',
            'de': 'de-de', 'fr': 'fr-fr', 'es': 'es-es', 'it': 'it-it',
            'nl': 'nl-nl', 'pt': 'pt-pt', 'sv': 'sv-se', 'no': 'no-no',
            'da': 'da-dk', 'fi': 'fi-fi', 'cs': 'cz-cz', 'uk': 'uk-ua',
        }
        if requested and requested != 'wt-wt':
            candidate = aliases.get(requested, requested)
            if re.fullmatch(r'[a-z]{2}-[a-z]{2}', candidate):
                return candidate
        tokens = set(re.findall(r"[a-ząćęłńóśźż]+", str(query or "").lower()))
        pl_words = {"i", "oraz", "czy", "jak", "jaka", "jaki", "jakie", "jest", "są", "dla", "bez", "przez", "który", "która", "które", "ile", "gdzie", "kiedy", "dlaczego", "polski", "polska", "polsce", "cena", "ceny", "firmy", "firma", "uslugi", "usługi", "pogoda", "najlepszy", "najlepsze", "porównaj", "porownaj"}
        en_words = {"the", "and", "or", "what", "how", "why", "when", "where", "which", "is", "are", "for", "with", "from", "using", "does", "can", "best", "compare", "explain", "error", "python", "linux", "api", "typescript", "javascript", "react", "docker", "kubernetes"}
        if re.search(r"[ąćęłńóśźż]", query) or tokens.intersection(pl_words):
            return "pl-pl"
        if tokens.intersection(en_words):
            return "us-en"
        return "pl-pl" if len(tokens) >= 2 and tokens.issubset(pl_words | {"nemo", "agent", "ai"}) else "us-en"

    @staticmethod
    def _safe_reason(exc: BaseException) -> str:
        raw = str(exc or '').strip() or repr(exc)
        low = raw.lower()
        if 'no results found' in low:
            return 'no_results'
        if '429' in low or 'rate limit' in low or 'too many requests' in low:
            return 'rate_limit (HTTP 429)'
        if re.search(r'\b202\b', low) or 'challenge' in low or 'captcha' in low or 'anubis' in low:
            return 'blocked/challenge (HTTP 202)'
        if re.search(r'\b403\b', low):
            return 'blocked (HTTP 403)'
        if re.search(r'\b(500|502|503|504)\b', low):
            m = re.search(r'\b(500|502|503|504)\b', low)
            return f'HTTP {m.group(1)}'
        if 'timeout' in low or 'timed out' in low:
            return 'timeout'
        if any(x in low for x in ('name or service not known', 'temporary failure in name', 'getaddrinfo', 'dns')):
            return 'dns_error'
        if any(x in low for x in ('ssl', 'tls', 'certificate')):
            return 'tls_error'
        if 'connecterror' in low or 'connection refused' in low or 'connection reset' in low:
            return 'connection_error'
        from app.redaction import redact_text
        clean = redact_text(raw, mask='[REDACTED]')
        clean = re.sub(r'https?://[^\s?]+\?[^\s]+', '[URL_WITH_QUERY_REDACTED]', clean)
        return re.sub(r'\s+', ' ', clean)[:150]

    @staticmethod
    def _clean_url(raw_url: str) -> str:
        from urllib.parse import parse_qs, unquote, urlparse, urlunparse
        import base64
        value = str(raw_url or '').strip()
        if not value:
            return ''
        parsed = urlparse(value)
        host = (parsed.hostname or '').lower()
        query = parse_qs(parsed.query)
        if host.endswith('duckduckgo.com') and parsed.path.startswith('/l/') and query.get('uddg'):
            value = query['uddg'][0]
            parsed = urlparse(value)
            host = (parsed.hostname or '').lower()
        elif host.endswith('google.com') and parsed.path == '/url':
            target = (query.get('q') or query.get('url') or [''])[0]
            if target:
                value = target
                parsed = urlparse(value)
                host = (parsed.hostname or '').lower()
        elif host.endswith('bing.com') and parsed.path.startswith('/ck/a') and query.get('u'):
            token = query['u'][0]
            if token.startswith('a1'):
                try:
                    decoded = base64.urlsafe_b64decode(token[2:] + '=' * (-len(token[2:]) % 4)).decode('utf-8', 'replace')
                    if decoded.startswith(('http://', 'https://')):
                        value = decoded
                        parsed = urlparse(value)
                        host = (parsed.hostname or '').lower()
                except Exception:
                    return ''
        elif host.endswith('bing.com') and parsed.path.startswith('/aclick'):
            return ''
        elif host.endswith('search.yahoo.com') and '/RU=' in parsed.path:
            try:
                target = parsed.path.split('/RU=', 1)[1].split('/RK=', 1)[0]
                if target.startswith(('http%3A', 'https%3A', 'http://', 'https://')):
                    value = unquote(target)
                    parsed = urlparse(value)
                    host = (parsed.hostname or '').lower()
            except Exception:
                return ''
        if parsed.scheme not in ('http', 'https') or not host:
            return ''
        if host == ('wt' + '.wikipedia.org'):
            return ''
        # Reparse after unwrapping so tracking parameters from the wrapper are discarded.
        query = parse_qs(parsed.query)
        tracking = {'utm_source', 'utm_medium', 'utm_campaign', 'utm_term', 'utm_content', 'gclid', 'fbclid', 'rut', 'oc'}
        if parsed.query:
            kept = [(k, v) for k, vals in query.items() if k.lower() not in tracking for v in vals]
            from urllib.parse import urlencode
            new_query = urlencode(kept, doseq=True)
        else:
            new_query = ''
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path or '/', '', new_query, ''))

    @staticmethod
    def _normalize_rows(rows: list[dict], limit: int) -> list[dict[str, str]]:
        out, seen = [], set()
        for row in rows:
            title = re.sub(r'\s+', ' ', str(row.get('title') or '').strip())
            url = NemoWebSearch._clean_url(str(row.get('href') or row.get('url') or row.get('link') or ''))
            snippet = re.sub(r'\s+', ' ', str(row.get('body') or row.get('content') or row.get('snippet') or '').strip())
            if not title or not url or url in seen:
                continue
            seen.add(url)
            published = str(row.get('published') or row.get('published_at') or row.get('published_date') or row.get('pubDate') or row.get('date') or row.get('timestamp') or '').strip()
            normalized = {'title': title[:240], 'url': url, 'snippet': snippet[:600]}
            if published:
                normalized['date'] = published[:80]
            out.append(normalized)
            if len(out) >= limit:
                break
        return out

    @staticmethod
    def _filter_relevant(query: str, rows: list[dict[str, str]]) -> list[dict[str, str]]:
        stop = {
            "the", "and", "for", "with", "from", "that", "this", "what", "how", "are", "was", "is", "to", "of", "in", "on", "at", "by", "an", "a",
            "co", "warto", "mieć", "miec", "jak", "na", "w", "do", "czy", "jest", "się", "sie", "dla", "po", "z", "o", "i", "oraz", "są", "sa", "jaka", "jaki", "jakie", "który", "która", "które", "ile", "gdzie", "kiedy",
        }
        terms = {x for x in re.findall(r"[a-ząćęłńóśźż0-9]+", query.lower()) if len(x) > 2 and x not in stop}
        if not terms:
            return []
        asks_definition = bool(re.search(r"\b(definicja|definiuj|co\s+znaczy|znaczenie|define|definition|meaning\s+of)\b", query.casefold()))
        polish_query = NemoWebSearch._region_for_query(query) == "pl-pl"
        kept = []
        for row in rows:
            title, snippet, url = str(row.get("title") or ""), str(row.get("snippet") or ""), str(row.get("url") or "")
            hay, host_path = (title + " " + snippet).casefold(), url.casefold()
            if not asks_definition and any(domain in host_path for domain in ("sjp.pwn.pl", "sjp.pl", "wiktionary.org", "wikisłownik")):
                continue
            if polish_query and ("neobsahuje" in hay or "musí obsahovat" in hay or "/cs/" in host_path):
                continue
            tokens = set(re.findall(r"[a-ząćęłńóśźż0-9]+", hay))
            overlap = len(terms & tokens)
            minimum = 1 if len(terms) == 1 else 2
            score = overlap / max(1, min(len(terms), 5))
            if overlap >= minimum and (len(terms) == 1 or score >= 0.30):
                kept.append(row)
        return kept

    @staticmethod
    def _format_rows(rows: list[dict[str, str]]) -> str:
        return "SNIPPETS ONLY — NOT READ SOURCES\n" + "\n".join(
            f"{i}. {r['title']}\n   {r['url']}\n   {r['snippet']}" + (f"\n   Published: {r['date']}" if r.get("date") else "")
            for i, r in enumerate(rows, 1))

    @staticmethod
    def _settings_search_config() -> dict[str, str]:
        config = {
            'tavily_api_key': os.getenv('TAVILY_API_KEY', ''),
            'brave_search_api_key': os.getenv('BRAVE_SEARCH_API_KEY', ''),
            'searxng_url': os.getenv('SEARXNG_URL', ''),
            'searxng_api_key': os.getenv('SEARXNG_API_KEY', ''),
        }
        # Read only explicitly named search settings; never log or expose their values.
        try:
            settings_path = Path(__file__).resolve().parents[2] / 'data' / 'app_settings.json'
            settings = json.loads(settings_path.read_text(encoding='utf-8'))
            wanted = set(config)
            def walk(node):
                if isinstance(node, dict):
                    for key, value in node.items():
                        normalized = str(key).lower().replace('-', '_')
                        if normalized in wanted and isinstance(value, str) and value.strip() and not config[normalized]:
                            config[normalized] = value.strip()
                        elif isinstance(value, (dict, list)):
                            walk(value)
                elif isinstance(node, list):
                    for value in node:
                        if isinstance(value, (dict, list)):
                            walk(value)
            walk(settings)
        except Exception:
            pass
        return config

    async def _configured_api_search(self, query: str, limit: int, config: dict[str, str]) -> tuple[str, list[dict[str, str]], list[str]]:
        import httpx
        failures: list[str] = []
        timeout = httpx.Timeout(self.HTTP_TIMEOUT, connect=4.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=self.HTTP_HEADERS) as client:
            if config.get('tavily_api_key'):
                try:
                    response = await client.post('https://api.tavily.com/search', json={
                        'api_key': config['tavily_api_key'], 'query': query, 'max_results': limit, 'search_depth': 'basic'
                    })
                    response.raise_for_status()
                    rows = self._normalize_rows(response.json().get('results', []), limit)
                    if rows:
                        return 'Tavily API', rows, failures
                    failures.append('Tavily: no_results')
                except Exception as exc:
                    failures.append('Tavily: ' + self._safe_reason(exc))
            if config.get('brave_search_api_key'):
                try:
                    response = await client.get('https://api.search.brave.com/res/v1/web/search',
                        params={'q': query, 'count': limit, 'country': 'PL'},
                        headers={'X-Subscription-Token': config['brave_search_api_key'], 'Accept': 'application/json'})
                    response.raise_for_status()
                    rows = self._normalize_rows(response.json().get('web', {}).get('results', []), limit)
                    if rows:
                        return 'Brave Search API', rows, failures
                    failures.append('Brave API: no_results')
                except Exception as exc:
                    failures.append('Brave API: ' + self._safe_reason(exc))
            if config.get('searxng_url'):
                try:
                    base = config['searxng_url'].strip().rstrip('/')
                    endpoint = base if base.endswith('/search') else base + '/search'
                    headers = {'Accept': 'application/json'}
                    if config.get('searxng_api_key'):
                        headers['Authorization'] = 'Bearer ' + config['searxng_api_key']
                    response = await client.get(endpoint, params={'q': query, 'format': 'json'}, headers=headers)
                    response.raise_for_status()
                    rows = self._normalize_rows(response.json().get('results', []), limit)
                    if rows:
                        return 'SearXNG API', rows, failures
                    failures.append('SearXNG: no_results')
                except Exception as exc:
                    failures.append('SearXNG: ' + self._safe_reason(exc))
        return '', [], failures

    async def _http_search(self, query: str, limit: int) -> tuple[list[dict[str, str]], list[str], list[str]]:
        import httpx
        failures: list[str] = []
        sources: list[str] = []
        timeout = httpx.Timeout(self.HTTP_TIMEOUT, connect=4.0)
        async with httpx.AsyncClient(timeout=timeout, follow_redirects=True, headers=self.HTTP_HEADERS) as client:
            async def bing_rss():
                polish_region = self._region_for_query(query) == 'pl-pl'
                params = {'q': query, 'format': 'rss', 'cc': 'PL' if polish_region else 'US', 'setlang': 'pl' if polish_region else 'en'}
                response = await client.get('https://www.bing.com/search', params=params)
                response.raise_for_status()
                root = ET.fromstring(response.text)
                rows = []
                for item in root.findall('.//item'):
                    rows.append({'title': item.findtext('title') or '', 'url': item.findtext('link') or '',
                                 'snippet': item.findtext('description') or '', 'published': item.findtext('pubDate') or ''})
                return self._normalize_rows(rows, limit)

            async def seznam_html():
                response = await client.get('https://search.seznam.cz/', params={'q': query})
                response.raise_for_status()
                from bs4 import BeautifulSoup
                soup = BeautifulSoup(response.text, 'html.parser')
                rows = []
                anchors = soup.select('h3 a[href]') or soup.select('a[href]')
                for anchor in anchors:
                    title = anchor.get_text(' ', strip=True)
                    url = self._clean_url(anchor.get('href', ''))
                    host = (urlparse(url).hostname or '').lower() if url else ''
                    if not title or not url or host.endswith(('seznam.cz', 'firmy.cz', 'mapy.cz')):
                        continue
                    parent = anchor.find_parent('div')
                    container_text = ''
                    for _ in range(3):
                        if parent:
                            candidate = re.sub(r'\s+', ' ', parent.get_text(' ', strip=True))
                            if len(candidate) > len(title) + 24:
                                container_text = candidate
                                break
                            parent = parent.parent
                    snippet = container_text.replace(title, '', 1).strip() if container_text else ''
                    snippet = re.sub(r'^[\w.-]+\s*/\s*', '', snippet)
                    snippet = re.sub(r'\s+', ' ', snippet).strip(' |·-')
                    rows.append({'title': title, 'url': url, 'snippet': snippet})
                    if len(rows) >= limit:
                        break
                return self._normalize_rows(rows, limit)

            try:
                bing_rows = self._filter_relevant(query, await bing_rss())
                if bing_rows:
                    return bing_rows[:limit], ['Bing RSS'], failures
                failures.append('Bing RSS: no_relevant_results')
            except Exception as exc:
                failures.append('Bing RSS: ' + self._safe_reason(exc))
            # Seznam is a final fallback only; never interleave it with Bing.
            try:
                seznam_rows = self._filter_relevant(query, await seznam_html())
                if seznam_rows:
                    return seznam_rows[:limit], ['Seznam HTML'], failures
                failures.append('Seznam HTML: no_relevant_results')
            except Exception as exc:
                failures.append('Seznam HTML: ' + self._safe_reason(exc))
            return [], sources, failures

    async def execute(self, query: str = '', max_results: int = 6, region: str = '', **_: Any) -> ToolResult:
        original_query = str(query or '').strip()
        if not original_query:
            return ToolResult.fail('empty query')
        try:
            limit = max(1, min(20, int(max_results or 6)))
        except Exception:
            limit = 6
        safe_region = self._region_for_query(original_query, region)
        failures: list[str] = []

        # 1) Optional direct APIs, if the user has configured them already.
        try:
            api_name, api_rows, api_failures = await self._configured_api_search(
                original_query, limit, self._settings_search_config())
            failures.extend(api_failures)
            api_rows = self._filter_relevant(original_query, api_rows)
            if api_rows:
                return ToolResult(output=f'Backend: {api_name}\n' + self._format_rows(api_rows))
            if api_failures is not None:
                failures.append(f'{api_name or "Search API"}: irrelevant_results')
        except Exception as exc:
            failures.append('Search API: ' + self._safe_reason(exc))

        # 2) DDGS: individual, verified text backends only; no auto/all and no engine group.
        query_variants = [original_query]
        if re.search(r"\bwuko\b", original_query, re.I):
            query_variants.append("WUKO cennik Polska")
        simplified = re.sub(r"\b(?:19|20)\d{2}\b", " ", original_query)
        simplified = re.sub(r"\b(?:za metr bieżący|za metr|metr bieżący|cena za metr|ceny za metr)\b", " ", simplified, flags=re.I)
        simplified = re.sub(r"\s+", " ", simplified).strip(" ,;:-")
        if len(simplified) >= 8 and all(simplified.casefold() != q.casefold() for q in query_variants):
            query_variants.append(simplified)
        try:
            from ddgs import DDGS
            from ddgs.engines import ENGINES
            available = set(ENGINES.get('text', {}))
            deadline = time.monotonic() + 9.0
            attempted = 0
            for query_index, search_query in enumerate(query_variants):
                backend_candidates = self.DDGS_BACKENDS[:3] if query_index == 0 else self.DDGS_BACKENDS[:1]
                for backend in backend_candidates:
                    if backend not in available or attempted >= 5:
                        continue
                    remaining = deadline - time.monotonic()
                    if remaining <= 0.25:
                        break
                    attempted += 1
                    timeout = min(2.8, remaining)
                    def search_one(q=search_query, b=backend, t=timeout):
                        with DDGS(timeout=t) as client:
                            return list(client.text(q, region=safe_region, max_results=limit, backend=b))
                    try:
                        rows = await asyncio.wait_for(asyncio.to_thread(search_one), timeout=timeout + 0.45)
                    except Exception as first_exc:
                        # A normal empty result is not an exception; retry backend errors exactly once.
                        reason = self._safe_reason(first_exc)
                        low_reason = reason.casefold()
                        no_results = any(token in low_reason for token in ("no_results", "no results", "no result found", "empty results", "no data found"))
                        if no_results:
                            failures.append(f'DDGS {backend}: {reason}')
                            continue
                        try:
                            import random
                            if deadline - time.monotonic() <= 0.55:
                                raise first_exc
                            await asyncio.sleep(random.uniform(0.15, 0.35))
                            retry_timeout = min(1.8, max(0.4, deadline - time.monotonic() - 0.2))
                            def retry_search(q=search_query, b=backend, t=retry_timeout):
                                with DDGS(timeout=t) as client:
                                    return list(client.text(q, region=safe_region, max_results=limit, backend=b))
                            rows = await asyncio.wait_for(asyncio.to_thread(retry_search), timeout=retry_timeout + 0.3)
                            failures.append(f'DDGS {backend}: retried_after_{reason}')
                        except Exception as retry_exc:
                            failures.append(f'DDGS {backend}: {self._safe_reason(retry_exc)}')
                            continue
                    normalized = self._filter_relevant(search_query, self._normalize_rows(rows, limit))
                    if normalized:
                        note = f"\n[Query fallback: {search_query}]" if search_query != original_query else ''
                        return ToolResult(output=f'Backend: DDGS / {backend}\n' + self._format_rows(normalized) + note)
                    failures.append(f'DDGS {backend}: no_results')
        except Exception as exc:
            failures.append('DDGS unavailable: ' + self._safe_reason(exc))

        # 3) Independent HTTP search channels: Bing RSS + Seznam HTML.
        try:
            http_rows, http_sources, http_failures = await self._http_search(original_query, limit)
            failures.extend(http_failures)
            http_rows = self._filter_relevant(original_query, http_rows)
            if http_rows:
                label = ' + '.join(http_sources)
                return ToolResult(output=f'Backend: HTTP fallback ({label})\n' + self._format_rows(http_rows))
        except Exception as exc:
            failures.append('HTTP fallback: ' + self._safe_reason(exc))

        detail = '; '.join(failures[:8]) or 'no_results'
        return ToolResult.fail(
            'search_backends_unavailable: web_search: wszystkie dostępne źródła wyszukiwania są chwilowo niedostępne '
            f'({detail}). Nie ponawiaj web_search. Otwórz wyniki wyszukiwania przez browser_open_tab, następnie '
            'odczytaj je browser_read_page(mode="ax"); jeśli znasz URL źródła, użyj web_fetch. '
            'Nie wymyślaj wyników ani źródeł.'
        )

class ClipboardTool(BaseTool):
    name: str = 'clipboard'
    description: str = 'Schowek Linux: read lub write. Używa xclip/xsel; fallback Wayland wl-clipboard.'
    parameters: ClassVar[dict] = {'type':'object','properties':{'action':{'type':'string','enum':['read','write']},'text':{'type':'string'}},'required':['action']}
    risk: RiskLevel = RiskLevel.MODERATE;reads_private_data: bool = True
    async def execute(self,action='read',text='',**_):
        try:
            if action=='write':
                for cmd in (['wl-copy'],['xclip','-selection','clipboard'],['xsel','--clipboard','--input']):
                    if shutil.which(cmd[0]):
                        await asyncio.to_thread(subprocess.run,cmd,input=text.encode(),check=True,timeout=5);return ToolResult(output=f'Zapisano {len(text)} znaków do schowka.')
                return ToolResult.fail('Brak wl-copy/xclip/xsel.')
            for cmd in (['wl-paste','--no-newline'],['xclip','-selection','clipboard','-o'],['xsel','--clipboard','--output']):
                if shutil.which(cmd[0]):
                    r=await asyncio.to_thread(subprocess.run,cmd,capture_output=True,timeout=5);return ToolResult(output=r.stdout.decode('utf-8','replace')[:20000])
            return ToolResult.fail('Brak wl-paste/xclip/xsel.')
        except Exception as e:return ToolResult.fail(f'clipboard: {type(e).__name__}: {e}')

def _read_allow_session_storage_setting(root: Path | None) -> bool:
    """Dynamically read opt-in allow_browser_session_storage_read from data/app_settings.json (default False)."""
    if root is None:
        return False
    cfg_path = Path(root) / "data" / "app_settings.json"
    if not cfg_path.is_file():
        return False
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
        return bool(data.get("allow_browser_session_storage_read", False)) if isinstance(data, dict) else False
    except Exception:
        return False


class BrowserEvalJSTool(BaseTool):
    name: str = 'browser_eval_js'
    description: str = 'Uruchamia JS na aktywnej karcie roboczej przez wybrany backend CDP lub Firefox/Tor WebDriver BiDi; zwraca wartość. Nie używaj na karcie interfejsu Nemo.'
    parameters: ClassVar[dict] = {'type':'object','properties':{'script':{'type':'string'},'tab_index':{'type':'integer'},'frame_id':{'type':'string'},'timeout':{'type':'number','default':10}},'required':['script']}
    risk: RiskLevel = RiskLevel.MODERATE;egress: bool = True;reads_private_data: bool = True
    root:Path
    app_port:int|None=None
    async def execute(self,script='',tab_index=None,frame_id=None,timeout=10,**_):
        from app.tools.network_tap import browser_eval_session_access_blocked, redact_eval_output
        allow_storage_read = _read_allow_session_storage_setting(self.root)
        if not allow_storage_read and browser_eval_session_access_blocked(script):
            return ToolResult.fail("browser_session_secret_blocked: Odczyt cookies/localStorage/sessionStorage z zalogowanej przeglądarki jest zablokowany dla ochrony sesji użytkownika przed wyciekiem do API LLM. Jeśli strona wymaga zalogowania, poproś użytkownika o użycie «Przejmij kontrolę».")
        try:
            try:
                from app.tools.browser_bidi import _config, browser_eval_js_bidi
                if _config()["engine"] == "bidi":
                    return await browser_eval_js_bidi(
                        script,
                        self.app_port,
                        root=self.root,
                        allow_session_storage_read=allow_storage_read,
                    )
            except Exception:
                pass
            from app.tools.browser_cdp import _is_protected_url, get_browser_cdp_manager
            mgr=get_browser_cdp_manager(self.app_port)
            target=await mgr.get_target(tab_index)
            cur_url = str(target.get('url',''))
            if _is_protected_url(cur_url,self.app_port):return ToolResult.fail('Karta aplikacji Nemo jest chroniona.')
            from app.site_filter import check_url_allowed
            allowed, block_reason = check_url_allowed(cur_url, root=self.root)
            if not allowed:
                return ToolResult.fail(block_reason)
            _,sess=await mgr._get_session(target)
            from app.tools.browser_cdp import _eval, _wrap_eval_script
            wrapped = _wrap_eval_script(script)
            v = await _eval(sess, wrapped, frame_id=frame_id, timeout=max(1,min(float(timeout),30)))
            out_val = v if allow_storage_read else redact_eval_output(v)
            res = ToolResult(output=out_val if isinstance(out_val,str) else json.dumps(out_val,ensure_ascii=False,default=str))
            if allow_storage_read:
                object.__setattr__(res, "_nemo_sensitive_session_data", True)
            return res
        except Exception as e:
            return ToolResult(output=f'browser_eval_js ERROR: {redact_eval_output(f"{type(e).__name__}: {e}")[:250]}')


class NemoWebFetch(BaseTool):
    """WebFetch wrapper enforcing user site_filter (whitelist/blacklist) across initial URL and redirects."""
    name: str = "web_fetch"
    description: str = "Reads the supplied URL and returns page content; a fetched page is a read source, unlike search snippets."
    parameters: ClassVar[dict] = {
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "max_chars": {"type": "integer", "description": "Truncate output (default 8000)."},
        },
        "required": ["url"],
    }
    risk: RiskLevel = RiskLevel.MODERATE
    egress: bool = True
    timeout: float = 30.0
    root: Path | None = None
    transport: Any = None

    async def execute(self, url: str = "", max_chars: int = 8_000, **_: Any) -> ToolResult:
        import httpx
        from nanomuse.tools.base import int_arg
        from nanomuse.tools.web import MAX_BODY_BYTES, MAX_REDIRECTS, USER_AGENT, _is_private_host, _to_text, host_of, read_capped
        from app.site_filter import check_url_allowed

        cur_url = str(url or "").strip()
        if not cur_url:
            return ToolResult.fail("empty url")
        if not cur_url.lower().startswith(("http://", "https://")):
            cur_url = "https://" + cur_url
        if not host_of(cur_url):
            return ToolResult.fail("invalid url")

        allowed, reason = check_url_allowed(cur_url, root=self.root)
        if not allowed:
            return ToolResult.fail(reason)

        max_chars = int_arg(max_chars, 8_000, 500, 60_000)
        headers = {"User-Agent": USER_AGENT, "Accept-Language": "en,zh;q=0.8"}
        try:
            async with httpx.AsyncClient(
                follow_redirects=False, timeout=self.timeout, headers=headers, transport=self.transport
            ) as client:
                resp = None
                for _ in range(MAX_REDIRECTS + 1):
                    allowed_hop, hop_reason = check_url_allowed(cur_url, root=self.root)
                    if not allowed_hop:
                        return ToolResult.fail(hop_reason)
                    host = host_of(cur_url)
                    if not host:
                        raise PermissionError("invalid url")
                    if await asyncio.to_thread(_is_private_host, host):
                        raise PermissionError(f"refusing to fetch private/internal host '{host}'")
                    r = await client.send(client.build_request("GET", cur_url), stream=True)
                    try:
                        if r.is_redirect and "location" in r.headers:
                            cur_url = str(r.next_request.url) if r.next_request else str(r.headers["location"])
                            allowed_next, next_reason = check_url_allowed(cur_url, root=self.root)
                            if not allowed_next:
                                return ToolResult.fail(next_reason)
                            continue
                        body = await read_capped(r, MAX_BODY_BYTES)
                    finally:
                        await r.aclose()
                    kept = [(k, v) for k, v in r.headers.multi_items() if k.lower() not in ("content-encoding", "content-length")]
                    resp = httpx.Response(r.status_code, headers=kept, content=body, request=r.request)
                    break
                if resp is None:
                    raise PermissionError(f"more than {MAX_REDIRECTS} redirects")
        except PermissionError as exc:
            return ToolResult.fail(str(exc))
        except httpx.HTTPError as exc:
            return ToolResult.fail(f"request failed: {exc}")
        ctype = resp.headers.get("content-type", "")
        text = await asyncio.to_thread(_to_text, resp, ctype)
        if resp.status_code >= 400:
            return ToolResult(output=text[:max_chars], error=f"HTTP {resp.status_code}")
        if len(text) > max_chars:
            text = text[:max_chars] + f"\n... [truncated, {len(text)} chars total]"
        return ToolResult(output=f"URL: {resp.url}\nContent-Type: {ctype}\n\n{text}")

