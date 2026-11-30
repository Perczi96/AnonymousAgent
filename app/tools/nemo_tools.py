from __future__ import annotations

import asyncio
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
from typing import ClassVar
from urllib.parse import urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from nanomuse.schema import RiskLevel, ToolResult
from nanomuse.tools.base import BaseTool


def _within(path: Path, root: Path) -> bool:
    try: path.resolve().relative_to(root.resolve()); return True
    except Exception: return False

class _PublicRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _safe_url(newurl)
        return super().redirect_request(req,fp,code,msg,headers,newurl)
PUBLIC_OPENER=build_opener(_PublicRedirect())

def _safe_url(url: str) -> str:
    u=urlparse((url or '').strip())
    if u.scheme not in ('https','http') or not u.hostname: raise ValueError('Dozwolone są wyłącznie adresy HTTP/HTTPS.')
    import ipaddress
    import socket
    host=u.hostname.lower()
    if host in ('localhost','localhost.localdomain') or host.endswith('.local'): raise ValueError('Adres lokalny zablokowany.')
    try:
        ips=[ipaddress.ip_address(host)]
    except ValueError:
        try: ips=[ipaddress.ip_address(x[4][0]) for x in socket.getaddrinfo(host,None)]
        except Exception: ips=[]
    if any(ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified for ip in ips):
        raise ValueError('Adres prywatny/lokalny zablokowany.')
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
    """Wczytuje pamięć z migracją starych wpisów."""
    p = root / "data" / "memory.json"
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(d, list):
            return []
        # Migracja: dodaj kategorię brakującym wpisom
        migrated = [_migrate_memory_entry(entry) for entry in d]
        # Zapisz z powrotem jeśli były zmiany
        if any("category" not in e for e in d):
            _save_memory(root, migrated)
        return migrated
    except FileNotFoundError:
        return []
    except Exception:
        return []

def _save_memory(root: Path, rows: list[dict]) -> None:
    p = root / "data" / "memory.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


class MemoryTool(BaseTool):
    name: str = 'memory'
    description: str = (
        'Trwała pamięć Nemo (4 kategorie): user (preferencje użytkownika), '
        'project (fakty projektowe), episodic (lekcje z zadań), knowledge (wiedza techniczna). '
        'Akcje: save, search, list, delete. Parametry: category (user|project|episodic|knowledge), project (nazwa projektu). '
        'Gdy rozwiążesz nietypowy problem z narzędziem/API po błędzie, możesz zapisać krótką lekcję w kategorii episodic.'
    )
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
    
    def _load(self):
        return _load_memory_with_migration(self.root)
    
    def _save(self, rows):
        _save_memory(self.root, rows)
    
    async def execute(self, action='list', text='', tags=None, id='', limit=20, category='', project='', **_):
        rows = self._load()
        
        if action == 'save':
            if not text.strip():
                return ToolResult.fail('Podaj treść pamięci.')
            cat = category.strip().lower() if category else "knowledge"
            if cat not in VALID_MEMORY_CATEGORIES:
                cat = "knowledge"
            rec = {
                'id': uuid.uuid4().hex[:12],
                'text': text.strip(),
                'tags': [str(t)[:40] for t in (tags or [])[:20]],
                'category': cat,
                'project': project.strip() if project else "",
                'created_at': time.time(),
            }
            rows.append(rec)
            self._save(rows)
            return ToolResult(output=f"Zapisano pamięć [{CATEGORY_LABELS.get(cat, cat)}] {rec['id']}")
        
        # Filtruj po kategorii jeśli podano
        if category:
            cat = category.strip().lower()
            if cat in VALID_MEMORY_CATEGORIES:
                rows = [r for r in rows if r.get("category") == cat]
        
        # Filtruj po projekcie jeśli podano
        if project:
            rows = [r for r in rows if r.get("project") == project.strip()]
        
        if action == 'list':
            return ToolResult(output=json.dumps(rows[-max(1, min(int(limit), 100)):], ensure_ascii=False, indent=2))
        
        if action == 'search':
            q = text.strip().lower()
            if q:
                res = [r for r in rows if q in r.get('text', '').lower() or any(q in t.lower() for t in r.get('tags', []))]
            else:
                res = rows
            return ToolResult(output=json.dumps(res[-max(1, min(int(limit), 100)):], ensure_ascii=False, indent=2))
        
        if action == 'delete':
            if not id:
                return ToolResult.fail('delete wymaga id.')
            new = [r for r in rows if r.get('id') != id]
            if len(new) == len(rows):
                return ToolResult.fail('Nie znaleziono id.')
            self._save(new)
            return ToolResult(output='Usunięto rekord pamięci ' + id)
        
        return ToolResult.fail('Nieznana akcja.')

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
                with zipfile.ZipFile(p) as z:
                    xml=z.read('word/document.xml')
                root=ET.fromstring(xml);ns={'w':'http://schemas.openxmlformats.org/wordprocessingml/2006/main'}
                paras=[]
                for par in root.findall('.//w:p',ns):
                    paras.append(''.join(t.text or '' for t in par.findall('.//w:t',ns)))
                out='\n'.join(paras)
            elif ext=='.xlsx':
                with zipfile.ZipFile(p) as z:
                    wb=ET.fromstring(z.read('xl/workbook.xml'));ns={'m':'http://schemas.openxmlformats.org/spreadsheetml/2006/main','r':'http://schemas.openxmlformats.org/officeDocument/2006/relationships'}
                    rels=ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))
                    relmap={x.attrib['Id']:x.attrib['Target'] for x in rels}
                    sheets=[(s.attrib.get('name','Sheet'),relmap.get(s.attrib.get('{'+ns['r']+'}id'),'')) for s in wb.findall('.//m:sheet',ns)]
                    if sheet and sheet not in [x[0] for x in sheets]:return ToolResult.fail('Nie znaleziono arkusza: '+sheet)
                    target=next((x for x in sheets if x[0]==sheet),sheets[0] if sheets else None)
                    if not target:return ToolResult.fail('Brak arkuszy.')
                    t=target[1].lstrip('/')
                    if not t.startswith('xl/'):t='xl/'+t
                    ss=[]
                    if 'xl/sharedStrings.xml' in z.namelist():
                        sr=ET.fromstring(z.read('xl/sharedStrings.xml'));ss=[''.join(v.text or '' for v in x.findall('.//m:t',ns)) for x in sr.findall('m:si',ns)]
                    sh=ET.fromstring(z.read(t));rows=[]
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
            return ToolResult(output=out[:cap]+(f'\n[ucięto do {cap} znaków]' if len(out)>cap else ''))
        except Exception as e:return ToolResult.fail(f'document_read: {type(e).__name__}: {e}')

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

class BrowserEvalJSTool(BaseTool):
    name: str = 'browser_eval_js'
    description: str = 'Uruchamia JS na aktywnej karcie roboczej Chromium przez CDP; zwraca wartość. Nie używaj na karcie Anonymous Agent.'
    parameters: ClassVar[dict] = {'type':'object','properties':{'script':{'type':'string'},'tab_index':{'type':'integer'},'frame_id':{'type':'string'},'timeout':{'type':'number','default':10}},'required':['script']}
    risk: RiskLevel = RiskLevel.MODERATE;egress: bool = True;reads_private_data: bool = True
    root:Path
    app_port:int|None=None
    async def execute(self,script='',tab_index=None,frame_id=None,timeout=10,**_):
        try:
            from app.tools.browser_cdp import _is_protected_url, get_browser_cdp_manager
            mgr=get_browser_cdp_manager(self.app_port)
            target=await mgr.get_target(tab_index)
            if _is_protected_url(str(target.get('url','')),self.app_port):return ToolResult.fail('Karta aplikacji Nemo jest chroniona.')
            _,sess=await mgr._get_session(target)
            from app.tools.browser_cdp import _eval, _wrap_eval_script
            wrapped = _wrap_eval_script(script)
            v = await _eval(sess, wrapped, frame_id=frame_id, timeout=max(1,min(float(timeout),30)))
            return ToolResult(output=json.dumps(v,ensure_ascii=False,default=str) if not isinstance(v,str) else v)
        except Exception as e:return ToolResult(output=f'browser_eval_js ERROR: {type(e).__name__}: {e}')
