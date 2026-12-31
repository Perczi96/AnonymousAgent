"""Lightweight, local browser recipes shared by Chromium CDP and Firefox/Tor BiDi.

Recipes contain declarative selectors and parameter placeholders only. Browser I/O is
performed exclusively through the already-open browser engine; this module never
fetches pages over HTTP and never reads browser cookies or request headers.
"""
from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import random
import re
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from app.core.tools.base import BaseTool
from app.core.schema import ToolResult

_SECRET_KEY = re.compile(r"(?:password|passwd|secret|api[_-]?key|(?:access|refresh)?[_-]?token|auth(?:orization)?|cookie|set-cookie|csrf|xsrf|session)", re.I)
_SECRET_QUERY = re.compile(r"^(?:token|auth|session|key|password|passwd|secret|access_token|refresh_token|code|signature|sig)$", re.I)
_SECRET_VALUE = re.compile(r"(?i)(?:bearer\s+[a-z0-9._~+/-]{12,}|(?:api[_-]?key|access[_-]?token|refresh[_-]?token|token|auth|session|password|passwd|secret|cookie)\s*[:=]\s*(?!\[REDACTED\])[^\s&]{4,})")
_PARAM = re.compile(r"\{\{([a-zA-Z][a-zA-Z0-9_]{0,40})\}\}")
_SLUG = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,78}[a-z0-9])?$")
_ALLOWED_STEPS = {"navigate", "wait_for_selector", "wait_for_text", "click", "type", "wait_for_human", "extract_scope", "paginate_extract", "save_output"}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def safe_slug(value: str) -> str:
    slug = re.sub(r"[^a-z0-9_-]+", "-", str(value or "").lower()).strip("-_")[:80]
    if not slug or not _SLUG.fullmatch(slug):
        raise ValueError("Nieprawidłowy identyfikator przepisu.")
    return slug


def scrub_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return raw
    try:
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"}:
            if raw.startswith("about:"):
                return raw
            raise ValueError("Przepis może nawigować wyłącznie do adresów HTTP(S).")
        if parsed.username or parsed.password:
            raise ValueError("Dane logowania osadzone w URL są zabronione.")
        clean = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if not _SECRET_QUERY.match(k)]
        # Never preserve fragments that resemble credentials or OAuth responses.
        fragment = "" if re.search(r"(?i)(?:token|auth|session|key|code|secret)=", parsed.fragment) else parsed.fragment
        return urlunparse((parsed.scheme, parsed.netloc, parsed.path, parsed.params, urlencode(clean, doseq=True), fragment))
    except ValueError:
        raise
    except Exception:
        return raw


def _clean_string(value: str, *, url: bool = False) -> str:
    raw = str(value)
    text = raw if url and _PARAM.fullmatch(raw) else (scrub_url(raw) if url else raw)
    if not url:
        # Also scrub token-like query fragments embedded in names/descriptions/labels/defaults.
        text = re.sub(r"(?i)([?&])(?:token|auth|session|key|password|passwd|secret|access_token|refresh_token)=[^&#\s]*", "", text)
        text = re.sub(r"(?i)\b(token|auth|session|key|password|passwd|secret|access_token|refresh_token)\s*[:=]\s*[^\s&,;]+", r"\1=[REDACTED]", text)
    if _SECRET_VALUE.search(text):
        raise ValueError("Wykryto wartość przypominającą sekret. Użyj {{param}} lub wait_for_human; sekret nie został zapisany.")
    return text[:8000]


def sanitize_recipe(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and scrub a recipe before it can reach persistent storage."""
    if not isinstance(raw, dict):
        raise ValueError("Przepis musi być obiektem JSON.")
    rid_source = _clean_string(str(raw.get("id") or raw.get("name") or ""))
    rid = safe_slug(rid_source)
    name = _clean_string(str(raw.get("name") or rid)).strip()[:120]
    if not name:
        raise ValueError("Brak nazwy przepisu.")
    engine = str(raw.get("engine_hint") or "any").lower()
    if engine not in {"any", "cdp", "bidi"}:
        raise ValueError("engine_hint musi mieć wartość any, cdp albo bidi.")
    domain = str(raw.get("domain_pattern") or "").strip().lower()
    if not domain or "/" in domain or "?" in domain or "@" in domain:
        raise ValueError("domain_pattern musi być nazwą hosta lub wzorcem hosta, np. *.forum.example.")
    if _SECRET_VALUE.search(domain):
        raise ValueError("Niebezpieczny domain_pattern.")
    pacing = raw.get("pacing") if isinstance(raw.get("pacing"), dict) else {}
    dmin = max(0, min(30000, int(pacing.get("delay_min_ms", 1500))))
    dmax = max(dmin, min(60000, int(pacing.get("delay_max_ms", 3500))))
    params_out = []
    for item in raw.get("params") or []:
        if not isinstance(item, dict):
            continue
        key = str(item.get("name") or "").strip()
        if not re.fullmatch(r"[a-zA-Z][a-zA-Z0-9_]{0,40}", key) or _SECRET_KEY.search(key):
            raise ValueError(f"Niedozwolony parametr '{key[:40]}'. Hasła i tokeny podawaj wyłącznie przez ręczne logowanie.")
        default = item.get("default", "")
        if isinstance(default, str):
            default = _clean_string(default, url=(key.endswith("url") or key == "start_url"))
        elif not isinstance(default, (int, float, bool, type(None))):
            raise ValueError(f"Nieprawidłowa wartość domyślna parametru {key}.")
        label = _clean_string(str(item.get("label") or key))[:100]
        params_out.append({"name": key, "label": label, "type": "number" if item.get("type") == "number" else "text", "default": default, "required": bool(item.get("required", False))})
    if len(params_out) > 20 or len({p["name"] for p in params_out}) != len(params_out):
        raise ValueError("Maksymalnie 20 unikalnych parametrów.")
    steps_out = []
    for index, step in enumerate(raw.get("steps") or []):
        if not isinstance(step, dict):
            raise ValueError(f"Krok {index}: oczekiwano obiektu.")
        kind = str(step.get("type") or "")
        if kind not in _ALLOWED_STEPS:
            raise ValueError(f"Krok {index}: niedozwolony typ '{kind}'.")
        allowed = {"type", "url", "selector", "fallback_text", "text", "value", "timeout_ms", "scope", "next_selector", "max_pages", "deduplicate", "output_file", "format", "label", "wait_ms"}
        if any(_SECRET_KEY.search(str(k)) or str(k).lower() in {"headers", "cookies", "request_headers", "authorization"} for k in step if k not in allowed):
            raise ValueError(f"Krok {index}: nagłówki, cookies i dane uwierzytelniające nie mogą być częścią przepisu.")
        if any(str(k).lower() in {"headers", "cookies", "request_headers", "authorization"} for k in step):
            raise ValueError(f"Krok {index}: nagłówki i cookies nie mogą być częścią przepisu.")
        out: dict[str, Any] = {"type": kind}
        for key in allowed - {"type"}:
            if key not in step:
                continue
            value = step[key]
            if key in {"url", "output_file", "selector", "scope", "next_selector", "fallback_text", "label", "text", "value"}:
                if not isinstance(value, str):
                    raise ValueError(f"Krok {index}: pole {key} musi być tekstem.")
                out[key] = _clean_string(value, url=(key == "url"))
            elif key in {"timeout_ms", "wait_ms", "max_pages"}:
                if key == "max_pages" and isinstance(value, str) and _PARAM.fullmatch(value):
                    out[key] = value
                else:
                    out[key] = int(value)
            elif key == "deduplicate":
                out[key] = bool(value)
            elif key == "format":
                fmt = str(value).lower()
                if fmt not in {"md", "json"}:
                    raise ValueError("save_output.format: dozwolone md lub json.")
                out[key] = fmt
        if kind in {"wait_for_selector", "click", "type"} and not out.get("selector"):
            raise ValueError(f"Krok {index}: wymagany selector.")
        if kind == "extract_scope" and not (out.get("selector") or out.get("scope")):
            raise ValueError(f"Krok {index}: wymagany selector albo scope.")
        if kind == "type":
            selector = out.get("selector", "").lower()
            if _SECRET_KEY.search(selector) or "password" in selector or "passwd" in selector:
                raise ValueError(f"Krok {index}: nie wolno zapisywać wpisywania do pola hasła/tokena; użyj wait_for_human.")
            text = out.get("text", out.get("value", ""))
            match = _PARAM.fullmatch(text)
            if not match:
                raise ValueError(f"Krok {index}: type musi używać pojedynczego parametru {{param}}; wartości tekstowe nie mogą być utrwalane w przepisie.")
            if match.group(1) not in {p["name"] for p in params_out}:
                raise ValueError(f"Krok {index}: parametr {match.group(1)} nie został zadeklarowany.")
            for param in params_out:
                if param["name"] == match.group(1):
                    param["default"] = ""
        if kind == "paginate_extract":
            if not out.get("scope") or not out.get("next_selector"):
                raise ValueError(f"Krok {index}: paginate_extract wymaga scope i next_selector.")
            max_pages_value = out.get("max_pages", 5)
            if not (isinstance(max_pages_value, str) and _PARAM.fullmatch(max_pages_value)):
                out["max_pages"] = max(1, min(20, int(max_pages_value)))
            out["deduplicate"] = bool(out.get("deduplicate", True))
        if kind == "navigate" and "url" not in out:
            raise ValueError(f"Krok {index}: navigate wymaga url.")
        if kind == "save_output" and not out.get("output_file"):
            raise ValueError(f"Krok {index}: save_output wymaga output_file.")
        steps_out.append(out)
    if not steps_out or len(steps_out) > 60:
        raise ValueError("Przepis musi zawierać 1–60 kroków.")
    return {
        "id": rid, "name": name,
        "description": _clean_string(str(raw.get("description") or ""))[:500],
        "domain_pattern": domain,
        "engine_hint": engine,
        "created_at": str(raw.get("created_at"))[:40] if re.fullmatch(r"\d{4}-\d{2}-\d{2}T[0-9:.+-]+Z?", str(raw.get("created_at") or "")) else _now(),
        "updated_at": _now(),
        "last_run_status": (str(raw.get("last_run_status")) if str(raw.get("last_run_status") or "never") in {"never", "success"} or re.fullmatch(r"failed:\d{1,3}", str(raw.get("last_run_status") or "")) else "never"),
        "params": params_out,
        "pacing": {"delay_min_ms": dmin, "delay_max_ms": dmax},
        "steps": steps_out,
    }


class RecipeStore:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self.directory = self.root / "data" / "browser_recipes"
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, recipe_id: str) -> Path:
        return self.directory / (safe_slug(recipe_id) + ".json")

    def list(self) -> list[dict[str, Any]]:
        rows = []
        for path in sorted(self.directory.glob("*.json")):
            if path.is_symlink():
                continue
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
                rows.append({"id": item["id"], "name": item["name"], "domain_pattern": item["domain_pattern"], "engine_hint": item["engine_hint"], "steps_count": len(item["steps"]), "last_run_status": item.get("last_run_status", "never"), "updated_at": item.get("updated_at", "")})
            except Exception:
                continue
        return rows

    def get(self, recipe_id: str) -> dict[str, Any]:
        path = self._path(recipe_id)
        if not path.is_file() or path.is_symlink():
            raise FileNotFoundError("Nie znaleziono przepisu.")
        item = json.loads(path.read_text(encoding="utf-8"))
        return sanitize_recipe(item)

    def save(self, raw: dict[str, Any]) -> dict[str, Any]:
        recipe = sanitize_recipe(raw)
        path = self._path(recipe["id"])
        payload = json.dumps(recipe, ensure_ascii=False, indent=2) + "\n"
        tmp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
        tmp.write_text(payload, encoding="utf-8")
        tmp.replace(path)
        return recipe

    def update_status(self, recipe_id: str, status: str) -> None:
        try:
            item = self.get(recipe_id)
            item["last_run_status"] = str(status)[:40]
            self.save(item)
        except Exception:
            pass

    def delete(self, recipe_id: str) -> bool:
        path = self._path(recipe_id)
        if path.is_symlink():
            raise ValueError("Odmowa usunięcia dowiązania symbolicznego.")
        if not path.is_file():
            return False
        path.unlink()
        return True


def _matches_domain(pattern: str, url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    pattern = pattern.lower().strip()
    return bool(host and (fnmatch.fnmatchcase(host, pattern) or host == pattern))


def _interpolate(value: str, params: dict[str, Any]) -> str:
    def repl(match):
        key = match.group(1)
        if key not in params:
            raise ValueError(f"Brak wymaganego parametru: {key}")
        return str(params[key])
    return _PARAM.sub(repl, str(value or ""))


class BrowserEngineAdapter:
    """Small common DOM surface backed by the already selected CDP or BiDi engine."""
    def __init__(self, root: Path, app_port: int | None = None, tab_index: int | None = None):
        self.root = Path(root)
        self.app_port = app_port
        self.tab_index = tab_index
        from app.tools.browser_bidi import _config
        self.config = _config()
        self.engine = str(self.config.get("engine") or "cdp").lower()

    async def _bidi(self):
        from app.tools.browser_bidi import get_manager
        manager = get_manager(int(self.config.get("port") or 9223), self.app_port)
        client = await manager.connect()
        if not getattr(manager, "contexts", None):
            raise RuntimeError("Brak otwartej karty BiDi. Otwórz stronę w Tor Browserze/Firefoxie.")
        target = await manager.target(self.tab_index)
        return manager, client, target, str(target.get("id") or "")

    async def _cdp(self):
        from app.tools.browser_cdp import get_browser_cdp_manager
        manager = get_browser_cdp_manager(self.app_port)
        if not await manager.list_targets():
            raise RuntimeError("Brak otwartej karty CDP. Otwórz stronę w Chromium.")
        target = await manager.get_target(self.tab_index)
        return manager, target

    async def current_url(self) -> str:
        if self.engine == "bidi":
            _manager, _client, target, _cid = await self._bidi()
        else:
            _manager, target = await self._cdp()
        return str(target.get("url") or "")

    async def evaluate(self, declaration: str, args: dict[str, Any] | None = None, timeout: float = 10) -> Any:
        from app.tools.browser_cdp import _is_protected_url
        from app.site_filter import check_url_allowed
        if self.engine == "bidi":
            _m, client, target, cid = await self._bidi()
            cur_url = str(target.get("url") or "")
            if _is_protected_url(cur_url, self.app_port):
                raise RuntimeError("Nie można wykonywać przepisu na karcie interfejsu Nemo.")
            allowed, block_reason = check_url_allowed(cur_url, root=self.root)
            if not allowed:
                raise RuntimeError(block_reason)
            raw = json.dumps(args or {}, ensure_ascii=False, separators=(",", ":"))
            return await client.call_function(cid, "function(raw){const args=JSON.parse(raw); return (" + declaration + ")(args);}", args=[raw], timeout=timeout)
        manager, _target = await self._cdp()
        async def run(sess, target):
            cur_url = str(target.get("url") or "")
            if _is_protected_url(cur_url, self.app_port):
                raise RuntimeError("Nie można wykonywać przepisu na karcie interfejsu Nemo.")
            allowed, block_reason = check_url_allowed(cur_url, root=self.root)
            if not allowed:
                raise RuntimeError(block_reason)
            raw = json.dumps(args or {}, ensure_ascii=False, separators=(",", ":"))
            expr = "(" + declaration + ")( " + raw + " )"
            response = await sess.call("Runtime.evaluate", {"expression": expr, "returnByValue": True, "awaitPromise": True, "userGesture": True}, timeout=timeout)
            if response.get("exceptionDetails"):
                detail = response["exceptionDetails"].get("text") or "Błąd JavaScript"
                raise RuntimeError(str(detail)[:220])
            result = response.get("result") or {}
            if result.get("subtype") == "error":
                raise RuntimeError(str(result.get("description") or "Błąd JavaScript")[:220])
            return result.get("value")
        return await manager.with_page(self.tab_index, run)

    async def navigate(self, url: str) -> None:
        from app.site_filter import check_url_allowed
        target_url = scrub_url(url)
        allowed, block_reason = check_url_allowed(target_url, root=self.root)
        if not allowed:
            raise RuntimeError(block_reason)
        if self.engine == "bidi":
            manager, client, target, cid = await self._bidi()
            await client.command("browsingContext.navigate", {"context": cid, "url": target_url, "wait": "complete"}, timeout=65 if ".onion" in target_url else 40)
            await manager.refresh_contexts()
            after_url = await self.current_url()
            allowed_after, block_after = check_url_allowed(after_url, root=self.root)
            if not allowed_after:
                raise RuntimeError(block_after)
            return
        manager, target = await self._cdp()
        async def run(sess, _target):
            await sess.call("Page.navigate", {"url": target_url}, timeout=15)
            from app.tools.browser_cdp import _page_meta, _wait_dom_ready
            await _wait_dom_ready(sess, 20)
            meta = await _page_meta(sess)
            allowed_after, block_after = check_url_allowed(str(meta.get("url") or target_url), root=self.root)
            if not allowed_after:
                raise RuntimeError(block_after)
            return True
        await manager.with_page(self.tab_index, run)


class BrowserRecipeRunner:
    def __init__(self, store: RecipeStore, workspace: Path, engine: Any | None = None,
                 sleep: Callable[[float], Any] = asyncio.sleep, random_uniform: Callable[[float, float], float] = random.SystemRandom().uniform,
                 human_pause: Callable[[], Any] | None = None):
        self.store = store
        self.workspace = Path(workspace).resolve()
        self.engine = engine
        self.sleep = sleep
        self.random_uniform = random_uniform
        self.human_pause = human_pause
        self.results: list[dict[str, Any]] = []
        self.output_paths: list[str] = []
        self._seen: set[str] = set()

    async def _delay(self, pacing: dict[str, int]) -> None:
        lo, hi = int(pacing.get("delay_min_ms", 1500)), int(pacing.get("delay_max_ms", 3500))
        ms = self.random_uniform(lo, hi)
        if ms > 0:
            await self.sleep(ms / 1000.0)

    async def _selector(self, selector: str, timeout_ms: int = 8000) -> bool:
        end = time.monotonic() + max(0.1, min(30, timeout_ms / 1000))
        while time.monotonic() < end:
            found = await self.engine.evaluate("function(a){const e=document.querySelector(a.selector);if(!e)return false;const r=e.getBoundingClientRect(),s=getComputedStyle(e);return r.width>0&&r.height>0&&s.display!=='none'&&s.visibility!=='hidden';}", {"selector": selector}, timeout=5)
            if found:
                return True
            await self.sleep(0.15)
        return False

    async def _extract(self, scope: str, deduplicate: bool = True) -> int:
        rows = await self.engine.evaluate("function(a){return [...document.querySelectorAll(a.scope)].map(e=>(e.innerText||e.textContent||'').trim()).filter(Boolean);}", {"scope": scope}, timeout=12)
        if not isinstance(rows, list):
            raise RuntimeError("Ekstrakcja scope nie zwróciła listy elementów.")
        added = 0
        for row in rows:
            text = re.sub(r"\n{3,}", "\n\n", str(row)).strip()
            if not text:
                continue
            digest = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
            if deduplicate and digest in self._seen:
                continue
            self._seen.add(digest)
            self.results.append({"text": text[:20000], "sha256": digest})
            added += 1
        return added

    async def _click(self, selector: str, fallback_text: str = "") -> bool:
        return bool(await self.engine.evaluate("""function(a){let e=null;try{e=document.querySelector(a.selector)}catch(_){}if(!e&&a.fallback){e=[...document.querySelectorAll('a,button,[role=button]')].find(x=>(x.innerText||x.getAttribute('aria-label')||'').trim()===a.fallback)}if(!e)return false;const s=getComputedStyle(e),r=e.getBoundingClientRect();if(s.display==='none'||s.visibility==='hidden'||r.width<=0||r.height<=0)return false;e.scrollIntoView({block:'center',inline:'nearest'});e.click();return true;}""", {"selector": selector, "fallback": fallback_text}, timeout=8))

    def _output_path(self, relative: str, fmt: str) -> Path:
        raw = Path(relative)
        if raw.is_absolute() or any(part in {"..", ""} for part in raw.parts):
            raise ValueError("output_file musi być bezwzględnie ścieżką względną workspace.")
        if raw.suffix.lower() not in {".md", ".json"}:
            raise ValueError("Dozwolone są wyłącznie pliki .md i .json.")
        target = (self.workspace / raw).resolve()
        if not target.is_relative_to(self.workspace):
            raise ValueError("Ścieżka wyjściowa wychodzi poza workspace.")
        # Refuse symlink traversal in every existing component.
        cur = self.workspace
        for part in raw.parts:
            cur = cur / part
            if cur.exists() and cur.is_symlink():
                raise ValueError("Odmowa zapisu przez dowiązanie symboliczne.")
        if fmt == "md" and target.suffix.lower() != ".md":
            raise ValueError("Format md wymaga rozszerzenia .md.")
        if fmt == "json" and target.suffix.lower() != ".json":
            raise ValueError("Format json wymaga rozszerzenia .json.")
        return target

    async def run(self, recipe_id: str, params: dict[str, Any] | None = None, tab_index: int | None = None) -> dict[str, Any]:
        started = time.monotonic()
        recipe = self.store.get(recipe_id)
        supplied = params if isinstance(params, dict) else {}
        values = {p["name"]: p.get("default", "") for p in recipe["params"]}
        for key, value in supplied.items():
            if key not in values:
                raise ValueError(f"Nieznany parametr: {key}")
            if isinstance(value, str) and _SECRET_VALUE.search(value):
                raise ValueError(f"Parametr {key} wygląda jak sekret; logowanie wykonaj ręcznie przez wait_for_human.")
            values[key] = value
        for spec in recipe["params"]:
            if spec.get("required") and (values.get(spec["name"]) is None or str(values.get(spec["name"])).strip() == ""):
                raise ValueError(f"Brak wymaganego parametru: {spec['name']}")
        if self.engine is None:
            self.engine = BrowserEngineAdapter(self.store.root, tab_index=tab_index)
        current_url = await self.engine.current_url()
        starts_with_navigation = bool(recipe["steps"] and recipe["steps"][0].get("type") == "navigate")
        if not _matches_domain(recipe["domain_pattern"], current_url) and not (starts_with_navigation and current_url in {"about:blank", ""}):
            raise ValueError(f"Aktywna karta ma domenę {urlparse(current_url).hostname or 'nieznaną'}, a przepis wymaga {recipe['domain_pattern']}. Otwórz właściwy wątek w przeglądarce.")
        if recipe["engine_hint"] not in {"any", self.engine.engine}:
            raise ValueError(f"Przepis wymaga silnika {recipe['engine_hint']}, aktywny silnik to {self.engine.engine}.")
        pacing = recipe["pacing"]
        failed_step = None
        current_step = -1
        try:
            for current_step, step in enumerate(recipe["steps"]):
                kind = step["type"]
                selector = _interpolate(str(step.get("selector") or step.get("scope") or step.get("next_selector") or ""), values)
                if kind == "navigate":
                    url = scrub_url(_interpolate(step["url"], values))
                    if not _matches_domain(recipe["domain_pattern"], url):
                        raise RuntimeError("Docelowy URL navigate nie pasuje do domain_pattern przepisu.")
                    await self.engine.navigate(url)
                    if not _matches_domain(recipe["domain_pattern"], await self.engine.current_url()):
                        raise RuntimeError("Nawigacja zakończyła się poza dozwoloną domeną przepisu.")
                elif kind == "wait_for_selector":
                    if not await self._selector(selector, step.get("timeout_ms", 8000)):
                        raise RuntimeError("Nie pojawił się wymagany selektor.")
                elif kind == "wait_for_text":
                    text = _interpolate(step.get("text", ""), values)
                    found = await self.engine.evaluate("function(a){return (document.body?.innerText||'').includes(a.text)}", {"text": text}, timeout=5)
                    end = time.monotonic() + min(30, step.get("timeout_ms", 8000) / 1000)
                    while not found and time.monotonic() < end:
                        await self.sleep(0.2)
                        found = await self.engine.evaluate("function(a){return (document.body?.innerText||'').includes(a.text)}", {"text": text}, timeout=5)
                    if not found:
                        raise RuntimeError("Nie znaleziono oczekiwanego tekstu.")
                elif kind == "click":
                    if not await self._selector(selector, step.get("timeout_ms", 5000)) and not step.get("fallback_text"):
                        raise RuntimeError("Selektor przycisku nie istnieje.")
                    if not await self._click(selector, _interpolate(step.get("fallback_text", ""), values)):
                        raise RuntimeError("Nie udało się kliknąć wskazanego elementu.")
                elif kind == "type":
                    text = _interpolate(step.get("text", step.get("value", "")), values)
                    if not await self._selector(selector, step.get("timeout_ms", 5000)):
                        raise RuntimeError("Pole formularza nie istnieje.")
                    typed = await self.engine.evaluate("""function(a){const e=document.querySelector(a.selector);if(!e)return false;if((e.tagName==='INPUT'&&(e.type||'').toLowerCase()==='password')||e.isContentEditable&&e.getAttribute('data-secret')==='true')return false;if(!('value' in e))return false;const proto=Object.getPrototypeOf(e),d=Object.getOwnPropertyDescriptor(proto,'value');if(d&&d.set)d.set.call(e,a.text);else e.value=a.text;e.dispatchEvent(new Event('input',{bubbles:true}));e.dispatchEvent(new Event('change',{bubbles:true}));return true;}""", {"selector": selector, "text": text}, timeout=8)
                    if not typed:
                        raise RuntimeError("Pole nie jest zwykłym polem tekstowym; pola haseł są zablokowane.")
                elif kind == "wait_for_human":
                    if self.human_pause is None:
                        raise RuntimeError("Ten tryb uruchomienia nie ma aktywnej sesji do przejęcia kontroli. Zaloguj się ręcznie w otwartej przeglądarce i uruchom przepis ponownie.")
                    value = self.human_pause()
                    if asyncio.iscoroutine(value):
                        await value
                    # Re-check the active URL and selector state after the human returns.
                    current_url = await self.engine.current_url()
                    if not _matches_domain(recipe["domain_pattern"], current_url):
                        raise RuntimeError("Po przejęciu kontroli aktywna karta nie znajduje się już w domenie przepisu.")
                elif kind == "extract_scope":
                    if not await self._selector(selector, step.get("timeout_ms", 5000)):
                        raise RuntimeError("Selektor zakresu ekstrakcji nie istnieje.")
                    added = await self._extract(selector, step.get("deduplicate", True))
                    if added == 0:
                        raise RuntimeError("Selektor istnieje, ale nie zwrócił nowych treści.")
                elif kind == "paginate_extract":
                    scope = _interpolate(step["scope"], values)
                    next_selector = _interpolate(step["next_selector"], values)
                    max_raw = step.get("max_pages", 5)
                    max_pages = max(1, min(20, int(_interpolate(max_raw, values) if isinstance(max_raw, str) else max_raw)))
                    pages = 0
                    for _page in range(max_pages):
                        if not await self._selector(scope, step.get("timeout_ms", 7000)):
                            raise RuntimeError(f"Brak selektora scope={scope} na stronie {pages + 1}.")
                        await self._extract(scope, step.get("deduplicate", True))
                        pages += 1
                        if pages >= max_pages:
                            break
                        if not await self._selector(next_selector, 1500):
                            break  # clean end of pagination
                        old_url = await self.engine.current_url()
                        old_sig = await self.engine.evaluate("function(){return (document.body?.innerText||'').slice(0,600)}", {}, timeout=5)
                        await self._delay(pacing)
                        if not await self._click(next_selector):
                            break
                        end = time.monotonic() + min(25, step.get("timeout_ms", 9000) / 1000)
                        changed = False
                        while time.monotonic() < end:
                            await self.sleep(0.2)
                            new_url = await self.engine.current_url()
                            new_sig = await self.engine.evaluate("function(){return (document.body?.innerText||'').slice(0,600)}", {}, timeout=5)
                            if new_url != old_url or new_sig != old_sig:
                                changed = True
                                break
                        if not changed:
                            raise RuntimeError("Kliknięto następną stronę, ale treść/URL nie uległy zmianie.")
                    self._last_pages_processed = pages
                elif kind == "save_output":
                    rel = _interpolate(step["output_file"], values)
                    fmt = step.get("format") or ("json" if rel.lower().endswith(".json") else "md")
                    target = self._output_path(rel, fmt)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if fmt == "json":
                        content = json.dumps({"recipe_id": recipe["id"], "source_url": await self.engine.current_url(), "items": self.results}, ensure_ascii=False, indent=2) + "\n"
                    else:
                        content = "# Wyniki przepisu: " + recipe["name"] + "\n\nŹródło: " + await self.engine.current_url() + "\n\n" + "\n\n---\n\n".join(item["text"] for item in self.results) + "\n"
                    temp = target.with_name(target.name + "." + uuid.uuid4().hex + ".tmp")
                    temp.write_text(content, encoding="utf-8")
                    temp.replace(target)
                    rel_saved = str(target.relative_to(self.workspace))
                    if rel_saved not in self.output_paths:
                        self.output_paths.append(rel_saved)
                else:
                    raise RuntimeError("Nieobsługiwany krok przepisu.")
                await self._delay(pacing)
            elapsed = int((time.monotonic() - started) * 1000)
            report = {"ok": True, "recipe_id": recipe["id"], "status": "success", "items_extracted": len(self.results), "output_files": list(self.output_paths), "duration_ms": elapsed, "engine": getattr(self.engine, "engine", "mock")}
            self.store.update_status(recipe["id"], "success")
            return report
        except Exception as exc:
            failed_step = current_step
            current_url = ""
            try:
                current_url = await self.engine.current_url()
            except Exception:
                pass
            report = {"ok": False, "recipe_id": recipe["id"], "status": "failed", "failed_step_index": failed_step, "step_type": recipe["steps"][failed_step]["type"] if 0 <= failed_step < len(recipe["steps"]) else "unknown", "selector": selector if 'selector' in locals() else "", "current_url": scrub_url(current_url), "error": str(exc)[:400], "suggestion": "Sprawdź wyłącznie wskazany selektor/krok w aktualnej stronie. Po poprawce zapisz zaktualizowany przepis; nie powtarzaj wcześniejszych kroków ręcznie.", "items_extracted": len(self.results)}
            self.store.update_status(recipe["id"], f"failed:{failed_step}")
            return report


class BrowserRecipeTool(BaseTool):
    """Single compact agent tool for saved browser procedures."""
    def __init__(self, root: Path, workspace: Path, app_port: int | None = None):
        super().__init__(
            name="browser_recipe",
            description="Zarządzaj zapisanymi przepisami przeglądarkowymi: list/get/save/run/delete. Run odtwarza kroki lokalnie przez aktualny CDP/BiDi, bez LLM pomiędzy stronami. Sekrety i logowanie obsługuj przez wait_for_human.",
            parameters={"type": "object", "properties": {
                "action": {"type": "string", "enum": ["list", "get", "save", "run", "delete"]},
                "recipe_id": {"type": "string"},
                "recipe": {"type": "object"},
                "params": {"type": "object"},
                "tab_index": {"type": "integer"},
            }, "required": ["action"]},
        )
        self._root = Path(root)
        self._workspace = Path(workspace)
        self._app_port = app_port
        self._pause_event = None
        self._resume_event = None
        self._emit = None

    def set_runtime_context(self, pause_event=None, resume_event=None, emit=None):
        self._pause_event, self._resume_event, self._emit = pause_event, resume_event, emit

    async def _human_pause(self):
        if self._pause_event is None or self._resume_event is None or self._emit is None:
            raise RuntimeError("Brak aktywnego kanału Przejmij kontrolę.")
        from app.nemo_session import ChatEvent
        self._emit(ChatEvent("status", {"state": "paused_for_user", "text": "⏸ Przepis czeka na ręczne logowanie. Użyj «Przejmij kontrolę», zaloguj się i oddaj kontrolę Nemo."}))
        self._pause_event.set()
        self._resume_event.clear()
        while self._pause_event.is_set():
            await self._resume_event.wait()
            if self._pause_event.is_set():
                self._resume_event.clear()
        self._emit(ChatEvent("status", {"state": "resumed_after_user", "text": "🤖 Kontrola wróciła do Nemo. Wznawiam przepis."}))

    async def execute(self, action: str, recipe_id: str = "", recipe: dict[str, Any] | None = None,
                      params: dict[str, Any] | None = None, tab_index: int | None = None, **_: Any) -> ToolResult:
        store = RecipeStore(self._root)
        try:
            if action == "list":
                return ToolResult(output=json.dumps(store.list(), ensure_ascii=False))
            if action == "get":
                return ToolResult(output=json.dumps(store.get(recipe_id), ensure_ascii=False, indent=2))
            if action == "save":
                saved = store.save(recipe or {})
                return ToolResult(output=json.dumps({"ok": True, "recipe": saved}, ensure_ascii=False))
            if action == "delete":
                return ToolResult(output=json.dumps({"ok": store.delete(recipe_id), "recipe_id": recipe_id}, ensure_ascii=False))
            if action == "run":
                runner = BrowserRecipeRunner(store, self._workspace, human_pause=self._human_pause)
                result = await runner.run(recipe_id, params=params, tab_index=tab_index)
                return ToolResult(output=json.dumps(result, ensure_ascii=False)) if result.get("ok") else ToolResult.fail(json.dumps(result, ensure_ascii=False))
            return ToolResult.fail("Nieznana akcja browser_recipe.")
        except Exception as exc:
            return ToolResult.fail(f"browser_recipe: {type(exc).__name__}: {str(exc)[:350]}")
