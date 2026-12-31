"""Opt-in Nuclei integration. Direct argv execution; no shell."""
from __future__ import annotations
import asyncio, json, os, re, shutil, signal, time
from pathlib import Path
from typing import Any, ClassVar

ANSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
ORDER = {"critical":0,"high":1,"medium":2,"low":3,"info":4,"unknown":5}
SAFE_FLAGS = {"-follow-redirects","-disable-redirects"}

def find_binary(root: Path, configured: str = ""):
    candidates = ([Path(configured).expanduser()] if configured else []) + [root/"narzedzia/bin/nuclei", Path.home()/"go/bin/nuclei"]
    for p in candidates:
        try:
            if p.is_file() and os.access(p, os.X_OK): return str(p.resolve())
        except OSError: pass
    return shutil.which("nuclei")

def templates_dir():
    return next((p for p in [Path.home()/"nuclei-templates",Path.home()/".config/nuclei/templates"] if p.is_dir()),None)

async def run_argv(argv, timeout, limit=8*1024*1024):
    proc=await asyncio.create_subprocess_exec(*argv,stdin=asyncio.subprocess.DEVNULL,stdout=asyncio.subprocess.PIPE,stderr=asyncio.subprocess.PIPE,start_new_session=True)
    out=bytearray(); err=bytearray()
    async def drain(stream,buf):
        while True:
            chunk=await stream.read(65536)
            if not chunk: break
            if len(buf)<limit: buf.extend(chunk[:limit-len(buf)])
    tasks=[asyncio.create_task(drain(proc.stdout,out)),asyncio.create_task(drain(proc.stderr,err))]
    timed_out=False
    try:
        await asyncio.wait_for(proc.wait(),timeout=max(1,float(timeout)))
        await asyncio.gather(*tasks)
    except (asyncio.TimeoutError,asyncio.CancelledError) as exc:
        timed_out=isinstance(exc,asyncio.TimeoutError)
        from app.platform_utils import is_windows, kill_process_tree_win32
        if is_windows():
            if not kill_process_tree_win32(proc.pid):
                try: proc.terminate()
                except (ProcessLookupError, OSError): pass
            try: await asyncio.wait_for(proc.wait(),timeout=1.5)
            except Exception:
                try: proc.kill()
                except (ProcessLookupError, OSError): pass
                try: await proc.wait()
                except Exception: pass
        else:
            try: os.killpg(proc.pid,signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError): pass
            try: await asyncio.wait_for(proc.wait(),timeout=1.5)
            except Exception:
                try: os.killpg(proc.pid,signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError): pass
                try: await proc.wait()
                except Exception: pass
        for task in tasks:
            if not task.done(): task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        if not timed_out: raise
    stdout=sanitize_output(out.decode("utf-8","replace"))
    stderr=sanitize_output(err.decode("utf-8","replace"))
    if timed_out: stderr=(stderr+"\nTimeout — zachowano wyniki częściowe.").strip()
    if len(out)>=limit or len(err)>=limit: stderr=(stderr+"\nWyjście ograniczono limitem pamięci.").strip()
    return (proc.returncode if proc.returncode is not None else 124),stdout,stderr

def stderr_excerpt(value: str, limit: int = 5000) -> str:
    """Keep the diagnostic head (where crashes are reported) and a short tail."""
    text = sanitize_output(value).strip()
    if len(text) <= limit:
        return text
    head_size = max(1, int(limit * 0.72))
    tail_size = max(1, limit - head_size - 40)
    return text[:head_size] + "\n… [stderr skrócono; pominięto środek] …\n" + text[-tail_size:]


def normalize_tags(value: Any) -> set[str]:
    """Normalize a comma-separated string or list of tag values."""
    values = value if isinstance(value, (list, tuple, set)) else [value]
    result: set[str] = set()
    for item in values:
        if not isinstance(item, str):
            continue
        for tag in item.split(","):
            cleaned = tag.strip().strip("\\\"'[] ").lower()
            if cleaned:
                result.add(cleaned)
    return result


def template_tags(head: str) -> set[str]:
    match = re.search(r"(?im)^\s*tags\s*:\s*(.*?)\s*(?:#.*)?$", head)
    return normalize_tags(match.group(1)) if match else set()


def json_flag_for_version(version_text: str) -> str:
    return "-json" if re.search("Version: *v?2[.]", str(version_text or ""), re.I) else "-jsonl"


def sanitize_output(value):
    from app.redaction import redact_text
    text = ANSI_RE.sub("", str(value or ""))
    return redact_text(text, mask="[REDACTED]")


def _validate_template_paths(templates: Any, templates_root: Path | None) -> tuple[list[str] | None, str | None]:
    if not isinstance(templates, list):
        return [], None
    if templates and templates_root is None:
        return None, "Nie znaleziono katalogu nuclei-templates."
    base = templates_root.resolve() if templates_root is not None else None
    validated: list[str] = []
    for item in templates:
        if not isinstance(item, str):
            return None, "Nieprawidłowa ścieżka/ID szablonu."
        raw = item.strip()
        if (
            not raw
            or raw.startswith("-")
            or "," in raw
            or "\x00" in raw
            or re.match(r"(?i)^[a-z][a-z0-9+.-]*://", raw)
        ):
            return None, "Nieprawidłowa ścieżka/ID szablonu."
        candidate_path = Path(raw)
        if candidate_path.is_absolute():
            return None, "Nieprawidłowa ścieżka/ID szablonu: niedozwolona ścieżka bezwzględna."
        if ".." in candidate_path.parts or "\\" in raw:
            return None, "Nieprawidłowa ścieżka/ID szablonu."
        assert base is not None
        resolved = (base / raw).resolve(strict=False)
        try:
            resolved.relative_to(base)
        except ValueError:
            return None, "Nieprawidłowa ścieżka/ID szablonu: wychodzi poza katalog szablonów."
        validated.append(resolved.relative_to(base).as_posix())
    return validated, None


def workspace_child(workspace: Path, name: str) -> Path:
    base=workspace.resolve()
    candidate=(base/name).resolve()
    candidate.relative_to(base)
    return candidate


def parse_findings(raw):
    result=[]
    for line in raw.splitlines():
        try: item=json.loads(line)
        except (ValueError,TypeError): continue
        if not isinstance(item,dict): continue
        info=item.get("info") if isinstance(item.get("info"),dict) else {}
        sev=str(info.get("severity") or item.get("severity") or "unknown").lower()
        result.append({"template":str(item.get("template-id") or item.get("template") or "unknown")[:240],"name":str(info.get("name") or item.get("template-id") or "Nuclei finding")[:240],"severity":sev if sev in ORDER else "unknown","matched_at":str(item.get("matched-at") or item.get("host") or item.get("url") or "")[:1000],"matcher":str(item.get("matcher-name") or "")[:160],"extracted":item.get("extracted-results") if isinstance(item.get("extracted-results"),list) else []})
    return sorted(result,key=lambda x:(ORDER.get(x["severity"],9),x["template"],x["matched_at"]))

try:
    from app.core.tools.base import BaseTool
    from app.core.schema import RiskLevel, ToolResult
    class NucleiTool(BaseTool):
        name: str = "nuclei"
        description: str = ("Opcjonalny skaner Nuclei dla celów, do których użytkownik ma uprawnienia. "
            "Akcje: status, update_templates, list_templates, validate_templates, scan. Najpierw sprawdź status, odkryj szablony i zwaliduj je przed skanem. "
            "Nie skanuj systemów bez jawnej zgody. Używaj umiarkowanych limitów i zapisuj raport w workspace.")
        parameters: ClassVar[dict] = {"type":"object","properties":{
            "action":{"type":"string","enum":["status","update_templates","list_templates","validate_templates","scan"]},
            "keyword":{"type":"string"},"target":{"type":"string"},
            "targets":{"type":"array","items":{"type":"string"},"maxItems":100},
            "templates":{"type":"array","items":{"type":"string"},"maxItems":100},
            "tags":{"type":["array","string"],"items":{"type":"string"},"maxItems":30},
            "exclude_tags":{"type":"array","items":{"type":"string"},"maxItems":30},
            "severity":{"type":"array","items":{"type":"string","enum":["info","low","medium","high","critical"]}},
            "rate_limit":{"type":"integer","minimum":1,"maximum":200},"concurrency":{"type":"integer","minimum":1,"maximum":30},
            "timeout":{"type":"integer","minimum":1,"maximum":600},"headers":{"type":["array","object"]},
            "extra_args":{"type":"array","items":{"type":"string"},"maxItems":8},"save_report":{"type":"boolean","default":True}},
            "required":["action"]}
        risk: RiskLevel = RiskLevel.MODERATE
        workspace: Path
        root: Path
        def __init__(self,workspace,root,**kwargs):
            super().__init__(workspace=Path(workspace).resolve(),root=Path(root).resolve(),**kwargs)
        def config(self):
            try:
                d=json.loads((self.root/"data/nuclei_config.json").read_text(encoding="utf-8"))
                return d if isinstance(d,dict) else {}
            except Exception: return {}
        def binary(self): return find_binary(self.root,str(self.config().get("binary_path") or ""))
        async def execute(self,action="",**kw):
            try:
                binary=self.binary()
                if not binary: return ToolResult.fail("Nie znaleziono Nuclei. Zainstaluj binarkę lub ustaw jej ścieżkę w Ustawienia → Aplikacja → Nuclei.")
                if action=="status":
                    code,out,err=await run_argv([binary,"-version"],8)
                    td=templates_dir(); count=sum(1 for _ in td.rglob("*.yaml")) if td else 0
                    return ToolResult(output=json.dumps({"binary":binary,"version":(out+err).strip()[:500],"templates_dir":str(td) if td else None,"template_count":count,"exit_code":code},ensure_ascii=False))
                if action=="update_templates":
                    code,out,err=await run_argv([binary,"-ut"],180)
                    return ToolResult(output=json.dumps({"exit_code":code,"stdout":out[-4000:],"stderr":err[-3000:]},ensure_ascii=False))
                if action=="list_templates":
                    td=templates_dir()
                    if not td: return ToolResult.fail("Nie znaleziono katalogu nuclei-templates.")
                    key=str(kw.get("keyword") or "").lower()[:80]; found=[]
                    requested_tags = normalize_tags(kw.get("tags"))
                    for p in td.rglob("*.yaml"):
                        rel=p.relative_to(td).as_posix()
                        try:
                            head=p.read_text(encoding="utf-8",errors="ignore")[:8192]
                        except OSError:
                            continue
                        tags_match=re.search(r"(?im)^\s*tags\s*:\s*(.*?)\s*(?:#.*)?$",head)
                        name_match=re.search(r"(?im)^\s*name\s*:\s*(.*?)\s*(?:#.*)?$",head)
                        tags=tags_match.group(1).strip()[:240] if tags_match else ""
                        name=name_match.group(1).strip()[:180] if name_match else ""
                        actual_tags = template_tags(head)
                        if requested_tags and not requested_tags.intersection(actual_tags):
                            continue
                        if not key or key in rel.lower() or key in tags.lower() or key in name.lower():
                            found.append({"path":rel,"name":name,"tags":tags})
                        if len(found)>=100: break
                    return ToolResult(output=json.dumps({"templates":found,"count_returned":len(found),"truncated":len(found)>=100},ensure_ascii=False))
                if action=="validate_templates":
                    td=templates_dir()
                    templates=kw.get("templates") if isinstance(kw.get("templates"),list) else []
                    if not td: return ToolResult.fail("Nie znaleziono katalogu nuclei-templates.")
                    if not templates or len(templates)>100: return ToolResult.fail("Podaj 1–100 ścieżek/ID szablonów do walidacji.")
                    safe_templates, tpl_err = _validate_template_paths(templates, td)
                    if tpl_err:
                        return ToolResult.fail(tpl_err)
                    code,out,err=await run_argv([binary,"-validate","-duc","-nc","-t",",".join(safe_templates)],60)
                    return ToolResult(output=json.dumps({"valid":code==0,"exit_code":code,"templates":safe_templates,"stdout":out[-5000:],"stderr":err[-3000:]},ensure_ascii=False))
                if action!="scan": return ToolResult.fail("Nieznana akcja Nuclei.")
                targets=kw.get("targets") if isinstance(kw.get("targets"),list) else []
                if str(kw.get("target") or "").strip(): targets=[kw["target"]]
                targets=[str(x).strip() for x in targets if str(x).strip()]
                if not targets or len(targets)>100: return ToolResult.fail("Podaj target albo targets (1–100 celów).")
                for target in targets:
                    if len(target)>2048 or any(ord(c)<32 for c in target) or not re.match(r"^(https?://|[A-Za-z0-9][A-Za-z0-9.-]*(?::\d+)?(?:/.*)?$)",target):
                        return ToolResult.fail("Nieprawidłowy format celu.")
                rate=max(1,min(200,int(kw.get("rate_limit") or 50))); conc=max(1,min(30,int(kw.get("concurrency") or 10))); timeout=max(1,min(600,int(kw.get("timeout") or 180)))
                version_code, version_out, version_err = await run_argv([binary, "-version"], 8)
                version_text = version_out + version_err
                json_flag = json_flag_for_version(version_text)
                argv=[binary,"-silent","-nc","-duc","-ni","-or",json_flag,"-rl",str(rate),"-c",str(conc),"-timeout","10"]
                target_file=None
                if len(targets)==1: argv += ["-u",targets[0]]
                else:
                    td=workspace_child(self.workspace,"tmp"); td.mkdir(parents=True,exist_ok=True)
                    target_file=td/("nuclei-targets-"+str(os.getpid())+"-"+str(time.time_ns())+".txt")
                    target_file.write_text("\n".join(targets)+"\n",encoding="utf-8"); argv += ["-l",str(target_file)]
                templates=kw.get("templates") if isinstance(kw.get("templates"),list) else []
                if templates:
                    safe_templates, tpl_err = _validate_template_paths(templates, templates_dir())
                    if tpl_err:
                        if target_file: target_file.unlink(missing_ok=True)
                        return ToolResult.fail(tpl_err)
                    argv += ["-t",",".join(safe_templates)]
                for key,flag in (("tags","-tags"),("exclude_tags","-etags"),("severity","-severity")):
                    values=kw.get(key) if isinstance(kw.get(key),list) else []
                    if values: argv += [flag,",".join(str(x) for x in values[:30])]
                headers=kw.get("headers") or []
                if isinstance(headers,dict): headers=[str(k)+": "+str(v) for k,v in headers.items()]
                for h in headers[:20]:
                    h=str(h)
                    if "\r" in h or "\n" in h or ":" not in h or len(h)>2048:
                        if target_file: target_file.unlink(missing_ok=True)
                        return ToolResult.fail("Nieprawidłowy nagłówek HTTP.")
                    argv += ["-H",h]
                for flag in kw.get("extra_args",[])[:8]:
                    if not isinstance(flag,str) or not any(flag==safe or flag.startswith(safe+"=") for safe in SAFE_FLAGS):
                        if target_file: target_file.unlink(missing_ok=True)
                        return ToolResult.fail("extra_args zawiera flagę spoza białej listy.")
                    argv.append(flag)
                started=time.monotonic()
                try: code,raw,err=await run_argv(argv,timeout)
                finally:
                    if target_file:
                        try: target_file.unlink(missing_ok=True)
                        except OSError: pass
                findings=parse_findings(raw); elapsed=round(time.monotonic()-started,2); report_json=report_md=None
                if kw.get("save_report",True):
                    reports=workspace_child(self.workspace,"nuclei_reports"); reports.mkdir(parents=True,exist_ok=True)
                    stamp=time.strftime("%Y%m%d-%H%M%S")+"-"+str(time.time_ns())
                    jp=reports/("nuclei-"+stamp+".jsonl"); mp=reports/("nuclei-"+stamp+".md")
                    jp.write_text(sanitize_output(raw),encoding="utf-8")
                    lines=["# Raport Nuclei","",("## BŁĄD WYKONANIA — Nuclei zakończyło się kodem "+str(code) if code != 0 else "## Status: OK"),"","Czas: "+str(elapsed)+" s","Wyniki: "+str(len(findings)),""]
                    if code != 0 and err:
                        lines += ["### stderr", "", "```text", stderr_excerpt(err, 3000), "```", ""]
                    for sev in ORDER:
                        rows=[x for x in findings if x["severity"]==sev]
                        if rows:
                            lines += ["## "+sev.upper()+" ("+str(len(rows))+")",""]
                            lines += ["- "+x["name"]+" — "+x["matched_at"]+" ("+x["template"]+")"+("; matcher: "+x["matcher"] if x["matcher"] else "")+("; extracted: "+", ".join(str(v) for v in x["extracted"][:5]) if x["extracted"] else "") for x in rows]
                            lines += [""]
                    mp.write_text("\n".join(lines),encoding="utf-8")
                    report_json=str(jp.relative_to(self.workspace)); report_md=str(mp.relative_to(self.workspace))
                grouped={s:sum(1 for x in findings if x["severity"]==s) for s in ORDER}
                result={"ok":code==0,"execution_error":code!=0,"status":"ok" if code==0 else "execution_error","exit_code":code,"duration_seconds":elapsed,"total_findings":len(findings),"by_severity":{k:v for k,v in grouped.items() if v},"findings":findings[:200],"report_jsonl":report_json,"report_markdown":report_md,"stderr":stderr_excerpt(err)}
                return ToolResult(output=json.dumps(result,ensure_ascii=False))
            except asyncio.CancelledError: raise
            except Exception as exc: return ToolResult.fail("Nuclei: "+type(exc).__name__+": "+sanitize_output(exc)[:400])
except Exception:
    NucleiTool = None
