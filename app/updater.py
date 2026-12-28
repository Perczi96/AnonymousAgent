"""Opt-in, whitelist-only GitHub Releases updater. User data is never in scope."""
from __future__ import annotations
import hashlib, json, os, re, shutil, subprocess, sys, tempfile, threading, time, urllib.request, zipfile
from pathlib import Path, PurePosixPath
from typing import Any
from app.version import APP_VERSION, GITHUB_REPO, ROOT

CACHE_TTL = 6 * 60 * 60
HTTP_TIMEOUT = 4
MAX_ZIP_BYTES = 80 * 1024 * 1024
_ALLOWED_TOP = {"requirements.txt", "VERSION", "Start_Nemo_Windows.bat", "start_nemo_linux.sh", "start_nemo_desktop.sh", "CHANGELOG.md", "README.md", "README_PL.md", "LICENSE", "NOTICE"}
_CACHE: dict[str, Any] = {"checked_at_epoch": 0.0, "result": None}
_LOCK = threading.RLock()
_APPLY_LOCK = threading.Lock()
UPDATE_APPLIED = False
UPDATE_PROGRESS = {"stage":"idle","message":""}

def _set_progress(stage: str, message: str):
    UPDATE_PROGRESS.update(stage=stage, message=message)


def _repo() -> str:
    return (os.environ.get("NEMO_UPDATE_REPO", "").strip() or GITHUB_REPO).strip().strip("/")


def _semver(v: str):
    v = str(v or "").strip().lstrip("vV")
    m = re.fullmatch(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)(?:-([0-9A-Za-z.-]+))?(?:\+[0-9A-Za-z.-]+)?", v)
    if not m: return None
    core = tuple(int(x) for x in m.group(1,2,3))
    pre = m.group(4)
    return (core, pre)


def _is_newer(latest: str, current: str) -> bool:
    a, b = _semver(latest), _semver(current)
    if not a or not b: return False
    if a[0] != b[0]: return a[0] > b[0]
    if a[1] is None and b[1] is not None: return True
    if a[1] is not None and b[1] is None: return False
    if a[1] == b[1]: return False
    if a[1] is None: return False
    # SemVer prerelease lexical/numeric ordering
    aa, bb = a[1].split('.'), b[1].split('.')
    for x,y in zip(aa,bb):
        if x == y: continue
        if x.isdigit() and y.isdigit(): return int(x) > int(y)
        if x.isdigit(): return True
        if y.isdigit(): return False
        return x > y
    return len(aa) > len(bb)


from urllib.parse import quote, unquote, urlsplit

_INITIAL_GITHUB_HOSTS = {"github.com", "api.github.com", "codeload.github.com"}
_REDIRECT_ONLY_GITHUB_HOSTS = {"objects.githubusercontent.com", "release-assets.githubusercontent.com"}
_OFFICIAL_GITHUB_HOSTS = _INITIAL_GITHUB_HOSTS | _REDIRECT_ONLY_GITHUB_HOSTS


def _safe_tag(tag: str) -> str:
    return quote(str(tag or "").strip(), safe=".-_+A-Za-z0-9")


def _build_release_url(repo: str, tag: str) -> str:
    return f"https://github.com/{repo}/releases/tag/{_safe_tag(tag)}"


def _decode_path_fully(path: str) -> str:
    cur = path
    for _ in range(3):
        nxt = unquote(cur)
        if nxt == cur:
            break
        cur = nxt
    return cur


def _validate_github_zip_url(
    url: str,
    repo: str,
    tag: str,
    *,
    allow_redirect_hosts: bool = False,
) -> str:
    raw = str(url or "").strip()
    if not raw:
        raise ValueError("Brak adresu URL archiwum aktualizacji.")
    parsed = urlsplit(raw)
    host = (parsed.hostname or "").lower()
    allowed_hosts = _OFFICIAL_GITHUB_HOSTS if allow_redirect_hosts else _INITIAL_GITHUB_HOSTS
    if parsed.scheme != "https" or host not in allowed_hosts:
        raise ValueError("Niedozwolony host lub protokół aktualizacji (wymagany HTTPS na oficjalnych hostach GitHub).")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Nieprawidłowy port w URL aktualizacji.") from exc
    if port not in (None, 443):
        raise ValueError("Niedozwolony port w URL aktualizacji (dozwolony wyłącznie 443).")
    if parsed.username or parsed.password:
        raise ValueError("Niedozwolone dane uwierzytelniające w URL aktualizacji.")

    raw_path = parsed.path or ""
    decoded_path = _decode_path_fully(raw_path)
    for candidate_path in (raw_path, decoded_path):
        if "\x00" in candidate_path or "\\" in candidate_path:
            raise ValueError("Niedozwolone znaki w ścieżce URL aktualizacji.")
        segments = candidate_path.split("/")
        if any(seg == ".." for seg in segments):
            raise ValueError("Niedozwolona sekwencja '..' w ścieżce URL aktualizacji.")

    repo_l = repo.strip("/").lower()
    path_l = raw_path.lower()
    decoded_l = decoded_path.lower()
    raw_tag = str(tag or "").strip()
    safe_tag = _safe_tag(tag)
    tag_candidates = {t for t in (raw_tag, safe_tag) if t}
    if not tag_candidates:
        raise ValueError("Brak oczekiwanego tagu wydania dla weryfikacji URL aktualizacji.")

    if host == "api.github.com":
        prefix = f"/repos/{repo_l}/zipball/"
        if not path_l.startswith(prefix):
            ok = False
        else:
            ref_raw = raw_path[len(prefix):]
            ref_dec = decoded_path[len(prefix):] if decoded_l.startswith(prefix) else ""
            allowed_refs = set(tag_candidates) | {f"refs/tags/{t}" for t in tag_candidates}
            ok = ref_raw in allowed_refs or (bool(ref_dec) and ref_dec in allowed_refs)
    elif host == "github.com":
        archive_prefix = f"/{repo_l}/archive/"
        release_prefix = f"/{repo_l}/releases/download/"
        if path_l.startswith(archive_prefix):
            tail_raw = raw_path[len(archive_prefix):]
            tail_dec = decoded_path[len(archive_prefix):] if decoded_l.startswith(archive_prefix) else ""
            allowed_archives = {f"{t}.zip" for t in tag_candidates} | {f"refs/tags/{t}.zip" for t in tag_candidates}
            ok = tail_raw in allowed_archives or (bool(tail_dec) and tail_dec in allowed_archives)
        elif path_l.startswith(release_prefix):
            parts_raw = raw_path[len(release_prefix):].split("/")
            parts_dec = decoded_path[len(release_prefix):].split("/") if decoded_l.startswith(release_prefix) else []
            ok = (
                (len(parts_raw) == 2 and parts_raw[0] in tag_candidates and bool(parts_raw[1]))
                or (len(parts_dec) == 2 and parts_dec[0] in tag_candidates and bool(parts_dec[1]))
            )
        else:
            ok = False
    elif host == "codeload.github.com":
        repo_len = len(repo_l)
        def _codeload_ok(p: str) -> bool:
            if not p.lower().startswith(f"/{repo_l}/"):
                return False
            rest = p[repo_len + 2:]
            allowed_rests = set()
            for t in tag_candidates:
                allowed_rests.update({
                    f"zip/{t}",
                    f"zip/refs/tags/{t}",
                    f"legacy.zip/{t}",
                    f"legacy.zip/refs/tags/{t}",
                })
            return rest in allowed_rests
        ok = _codeload_ok(raw_path) or _codeload_ok(decoded_path)
    else:  # objects.githubusercontent.com / release-assets.githubusercontent.com (redirect only)
        ok = allow_redirect_hosts and (
            path_l.startswith("/github-production-release-asset-")
            or path_l.startswith("/github-production-repository-file-")
            or "/archive/" in path_l
        )
    if not ok:
        raise ValueError("URL archiwum aktualizacji nie pasuje do oczekiwanego repozytorium lub tagu.")
    return raw


def _extract_sha256(value: Any) -> str | None:
    raw = str(value or "").strip().lower()
    if raw.startswith("sha256:"):
        raw = raw[7:].strip()
    if re.fullmatch(r"[0-9a-f]{64}", raw):
        return raw
    return None


def _base_api(repo: str) -> str:
    return os.environ.get("NEMO_UPDATE_API_BASE", "https://api.github.com").rstrip("/")


def _safe_changelog(body: str) -> str:
    # Plain text only; frontend also renders through textContent.
    body = re.sub(r"<[^>]*>", "", str(body or ""))
    body = re.sub(r"\r\n?", "\n", body)
    return body[:8000]


def _status_base(status: str, checked: str = "") -> dict:
    return {"status": status, "current_version": APP_VERSION, "latest_version": APP_VERSION,
            "update_available": False, "release_name": "", "changelog": "", "release_url": "",
            "zip_url": "", "download_url": "", "zip_sha256": None, "published_at": "", "checked_at": checked or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def check_update(force: bool = False) -> dict:
    repo = _repo()
    now = time.time()
    with _LOCK:
        if not force and _CACHE.get("result") is not None and now - float(_CACHE.get("checked_at_epoch", 0)) < CACHE_TTL:
            return dict(_CACHE["result"])
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        result = _status_base("not_configured")
        with _LOCK: _CACHE.update(checked_at_epoch=now, result=result)
        return result
    try:
        url = f"{_base_api(repo)}/repos/{repo}/releases/latest"
        req = urllib.request.Request(url, headers={"User-Agent":"Nemo-Agent", "Accept":"application/vnd.github+json"})
        with urllib.request.urlopen(req, timeout=HTTP_TIMEOUT) as response:
            if response.status != 200: raise RuntimeError(f"GitHub HTTP {response.status}")
            release = json.loads(response.read(2_000_000).decode("utf-8"))
        tag = str(release.get("tag_name") or "").strip()
        latest = tag.lstrip("vV")
        if not _semver(latest): raise ValueError("Nieprawidłowy tag wersji release")
        # Prefer an attached ZIP asset, but a normal GitHub Release works without assets.
        zip_url = str(release.get("zipball_url") or "").strip()
        zip_sha256 = None
        assets = release.get("assets") or []
        for asset in assets:
            name = str(asset.get("name") or "").lower()
            candidate = str(asset.get("browser_download_url") or "").strip()
            if name.endswith(".zip") and candidate:
                zip_url = candidate
                zip_sha256 = _extract_sha256(asset.get("digest") or asset.get("sha256"))
                break
        if not zip_url:
            # Stable fallback for public repositories/releases with no source archive URL.
            zip_url = f"https://github.com/{repo}/archive/refs/tags/{_safe_tag(tag)}.zip"
        zip_url = _validate_github_zip_url(zip_url, repo, tag)
        release_url = _build_release_url(repo, tag)
        result = _status_base("ok")
        result.update(latest_version=latest, update_available=_is_newer(latest, APP_VERSION),
                     release_name=str(release.get("name") or tag)[:300], changelog=_safe_changelog(release.get("body") or ""),
                     release_url=release_url,
                     zip_url=zip_url, download_url=zip_url, zip_sha256=zip_sha256,
                     tag_name=tag,
                     published_at=str(release.get("published_at") or ""))
    except (TimeoutError, urllib.error.URLError, OSError) as e:
        result = _status_base("offline"); result["error"] = str(e)[:300]
    except Exception as e:
        result = _status_base("error"); result["error"] = str(e)[:300]
    with _LOCK: _CACHE.update(checked_at_epoch=time.time(), result=result)
    return dict(result)


def _safe_zip_name(name: str) -> str | None:
    # ZIP paths are POSIX-style; reject absolute, drive paths and traversal.
    n = name.replace("\\", "/")
    p = PurePosixPath(n)
    if n.startswith("/") or re.match(r"^[A-Za-z]:", n) or any(part in ("..", "") for part in p.parts):
        return None
    if not p.parts: return None
    return str(p)


def _release_root(names: list[str]) -> str:
    # GitHub ZIPs may include directory records or only file entries.
    for n in names:
        s=_safe_zip_name(n)
        if not s: continue
        if s.startswith("app/"): return ""
        marker="/app/"
        if marker in s: return s.split(marker,1)[0].rstrip("/") + "/"
        if s.endswith("/app"): return s[:-3].rstrip("/") + "/"
    return ""


def _allowed(rel: str) -> bool:
    rel=rel.strip("/")
    return rel.startswith("app/") or rel in _ALLOWED_TOP


def _restore_shell_exec_bits(path: Path) -> None:
    if os.name == "nt": return
    if path.is_file() and path.suffix.lower()==".sh":
        os.chmod(path,0o755)
    elif path.is_dir():
        for child in path.rglob("*.sh"):
            if child.is_file():os.chmod(child,0o755)


def _sha(path: Path) -> str | None:
    if not path.is_file(): return None
    h=hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda:f.read(1024*1024),b""): h.update(chunk)
    return h.hexdigest()


def _extract_whitelist(zip_path: Path, stage: Path) -> dict:
    with zipfile.ZipFile(zip_path) as z:
        infos=z.infolist()
        names=[i.filename for i in infos]
        root=_release_root(names)
        accepted=[]; blocked=[]; total_unpacked=0
        for info in infos:
            total_unpacked += max(0, int(info.file_size or 0))
            if total_unpacked > 160 * 1024 * 1024: raise ValueError("Rozmiar rozpakowanych plików przekracza limit 160 MB")
            safe=_safe_zip_name(info.filename)
            if not safe: blocked.append(info.filename); continue
            rel=safe[len(root):] if root and safe.startswith(root) else safe
            rel=rel.strip("/")
            if not rel or not _allowed(rel): continue
            # Disallow symlinks and special files (Unix mode in ZIP attributes).
            mode=(info.external_attr >> 16) & 0xFFFF
            if mode and (mode & 0o170000) not in (0, 0o100000, 0o040000):
                blocked.append(info.filename); continue
            if info.is_dir(): continue
            if rel.startswith("app/") and len(rel.split("/")) < 2: continue
            dest=stage/rel
            dest.parent.mkdir(parents=True,exist_ok=True)
            # Never extract ZIP entries with a path that resolves outside staging.
            if not dest.resolve().is_relative_to(stage.resolve()): blocked.append(info.filename); continue
            with z.open(info,"r") as src, dest.open("wb") as dst: shutil.copyfileobj(src,dst)
            accepted.append(rel)
    if not (stage/"app").is_dir() or not any(x.startswith("app/") for x in accepted):
        raise ValueError("ZIP release nie zawiera katalogu app/")
    if not (stage/"VERSION").is_file(): raise ValueError("ZIP release nie zawiera pliku VERSION")
    newv=(stage/"VERSION").read_text(encoding="utf-8").strip()
    if not _semver(newv): raise ValueError("VERSION w archiwum ma nieprawidłowy format")
    return {"version":newv,"accepted":accepted,"blocked":blocked}


def apply_update(release: dict | None = None, root: Path = ROOT) -> dict:
    global UPDATE_APPLIED
    if not _APPLY_LOCK.acquire(blocking=False): return {"ok":False,"error":"Aktualizacja już trwa."}
    temp_root=Path(tempfile.mkdtemp(prefix="nemo_update_"))
    backup=temp_root/"backup"; stage=temp_root/"stage"; zip_path=temp_root/"release.zip"
    root=Path(root).resolve()
    try:
        _set_progress("download", "Pobieranie…")
        rel=release or check_update(force=True)
        if rel.get("status")!="ok" or not rel.get("update_available") or not rel.get("zip_url"):
            return {"ok":False,"error":"Nie ma dostępnej aktualizacji do instalacji."}
        repo = _repo()
        tag = str(rel.get("tag_name") or ("v" + str(rel.get("latest_version") or ""))).strip()
        validated_zip_url = _validate_github_zip_url(str(rel["zip_url"]), repo, tag, allow_redirect_hosts=False)
        class _SafeGithubRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req_obj, fp, code, msg, headers, newurl):
                _validate_github_zip_url(newurl, repo, tag, allow_redirect_hosts=True)
                return super().redirect_request(req_obj, fp, code, msg, headers, newurl)
        opener = urllib.request.build_opener(_SafeGithubRedirect())
        req=urllib.request.Request(validated_zip_url,headers={"User-Agent":"Nemo-Agent"})
        with opener.open(req,timeout=HTTP_TIMEOUT) as response, zip_path.open("wb") as out:
            _validate_github_zip_url(response.geturl() or validated_zip_url, repo, tag, allow_redirect_hosts=True)
            total=0
            while True:
                chunk=response.read(1024*1024)
                if not chunk: break
                total+=len(chunk)
                if total>MAX_ZIP_BYTES: raise ValueError("Archiwum ZIP przekracza limit 80 MB")
                out.write(chunk)
        _set_progress("verify", "Weryfikacja…")
        expected_sha = _extract_sha256(rel.get("zip_sha256") or rel.get("sha256") or rel.get("asset_sha256"))
        if expected_sha:
            actual_sha = _sha(zip_path)
            if not actual_sha or actual_sha.lower() != expected_sha:
                raise ValueError("Suma kontrolna SHA-256 archiwum aktualizacji nie zgadza się.")
        if not zipfile.is_zipfile(zip_path): raise ValueError("Pobrany plik nie jest prawidłowym ZIP-em")
        stage.mkdir()
        info=_extract_whitelist(zip_path,stage)
        if not (stage/"app").is_dir(): raise ValueError("Brak app/ w release ZIP")
        # Snapshot only the update whitelist; never copy data/workspace/etc.
        backup.mkdir()
        if (root/"app").exists(): shutil.copytree(root/"app",backup/"app",symlinks=True)
        for name in _ALLOWED_TOP:
            p=root/name
            if p.is_file(): shutil.copy2(p,backup/name)
        old_req=_sha(root/"requirements.txt"); new_req=_sha(stage/"requirements.txt")
        try:
            _set_progress("files", "Aktualizacja plików…")
            # app directory is the only recursively replaced path in the whitelist.
            old_app=root/"app"
            if old_app.exists(): shutil.rmtree(old_app)
            shutil.copytree(stage/"app",old_app)
            _restore_shell_exec_bits(old_app)
            for name in _ALLOWED_TOP:
                src=stage/name
                if src.is_file():
                    target=root/name; shutil.copy2(src,target)
                    if os.name != "nt" and target.suffix.lower()==".sh": os.chmod(target,0o755)
            # Confirm VERSION and updater itself remain importable after copy.
            if (root/"VERSION").read_text(encoding="utf-8").strip()!=info["version"]: raise RuntimeError("Kontrola VERSION po kopiowaniu nie powiodła się")
            dependencies_changed=old_req!=new_req and new_req is not None
            pip_result=None
            if dependencies_changed:
                _set_progress("dependencies", "Zależności…")
                p=subprocess.run([sys.executable,"-m","pip","install","-r",str(root/"requirements.txt")],capture_output=True,text=True,timeout=180)
                pip_result={"ok":p.returncode==0,"output":(p.stdout+"\n"+p.stderr)[-3000:]}
                if p.returncode: raise RuntimeError("Instalacja zależności zakończyła się błędem: "+pip_result["output"][-500:])
        except Exception:
            # Roll back app + update-whitelisted files, not any user directories.
            if (root/"app").exists(): shutil.rmtree(root/"app",ignore_errors=True)
            if (backup/"app").exists():
                shutil.copytree(backup/"app",root/"app",symlinks=True)
                _restore_shell_exec_bits(root/"app")
            for name in _ALLOWED_TOP:
                saved=backup/name
                target=root/name
                if saved.exists():
                    shutil.copy2(saved,target)
                    if os.name != "nt" and target.suffix.lower()==".sh": os.chmod(target,0o755)
                elif target.exists():
                    try: target.unlink()
                    except Exception: pass
            raise
        UPDATE_APPLIED=True
        _set_progress("done", "Gotowe!")
        return {"ok":True,"version":info["version"],"dependencies_changed":dependencies_changed,"pip":pip_result,"blocked_zip_entries":info["blocked"],"message":"Aktualizacja plików zakończona. Uruchom ponownie Nemo."}
    except Exception as e:
        _set_progress("error", "Błąd aktualizacji: "+str(e)[:500])
        return {"ok":False,"error":str(e)[:1200]}
    finally:
        shutil.rmtree(temp_root,ignore_errors=True)
        _APPLY_LOCK.release()
