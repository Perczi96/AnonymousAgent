import asyncio
import json
from typing import Any
from urllib.parse import urlsplit

import httpx


def normalize_model_id(base_url: str, model: str) -> str:
    value = str(model or "").strip()
    try:
        host = (urlsplit(str(base_url or "").strip()).hostname or "").lower()
    except Exception:
        host = ""
    if host == "generativelanguage.googleapis.com" and value.startswith("models/"):
        return value[len("models/"):]
    return value


async def fetch_provider_models(base_url: str, api_key: str = "") -> list[str]:
    base = (base_url or "").strip().rstrip("/")
    if not base:
        return []
    url = base + "/models"
    headers = {"Accept": "application/json"}
    key = (api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url, headers=headers)
            resp.raise_for_status()
            data = resp.json()
    except Exception:
        return []
    models = []
    if isinstance(data, dict):
        items = data.get("data") or data.get("models") or []
        if isinstance(items, list):
            for it in items:
                if isinstance(it, str):
                    models.append(it)
                elif isinstance(it, dict):
                    mid = it.get("id") or it.get("name") or it.get("model")
                    if isinstance(mid, str) and mid.strip():
                        models.append(normalize_model_id(base, mid))
    elif isinstance(data, list):
        for it in data:
            if isinstance(it, str):
                models.append(it)
            elif isinstance(it, dict):
                mid = it.get("id") or it.get("name") or it.get("model")
                if isinstance(mid, str) and mid.strip():
                    models.append(normalize_model_id(base, mid))
    # de-dup preserve order
    seen = set()
    out = []
    for m in models:
        if m not in seen:
            seen.add(m)
            out.append(m)
    return out
