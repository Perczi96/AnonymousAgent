"""Image encoding and vision message helpers.

See NOTICE for GNU GPL-3.0-or-later license and historical attribution.
"""

from __future__ import annotations

import base64
import io
import logging
import mimetypes
import re
from functools import lru_cache
from pathlib import Path
from typing import Any

from app.core.schema import Message, Role

logger = logging.getLogger(__name__)

IMAGE_SUFFIXES = (".png", ".jpg", ".jpeg", ".gif", ".webp")
MAX_SIDE = 1568
MAX_PIXELS = 2_000_000
MAX_BYTES = 4 * 1024 * 1024
_IMAGE_CONTEXT_RE = re.compile(
    r"image|vision|multimodal|multi-modal|image_url|input_image",
    re.IGNORECASE,
)
_NO_IMAGES_RE = re.compile(
    r"does not support|doesn'?t support|not supported|unsupported|cannot accept|"
    r"invalid type for 'messages\[\d+\]\.content'|content must be a string|expected a string|"
    r"content type",
    re.IGNORECASE,
)


def is_image(path: str | Path) -> bool:
    return Path(path).suffix.lower() in IMAGE_SUFFIXES


def says_no_images(message: str) -> bool:
    text = message or ""
    return bool(_IMAGE_CONTEXT_RE.search(text) and _NO_IMAGES_RE.search(text))


def model_takes_images(model: str) -> bool | None:
    name = (model or "").lower().rsplit("/", 1)[-1].strip()
    if not name:
        return None
    if name.startswith("deepseek") or "/deepseek" in (model or "").lower():
        if name in ("deepseek-flash",) or name.startswith("deepseek-v4-flash"):
            return True
        return any(mark in name for mark in ("v4.1", "vision", "ocr"))
    if name.startswith("qwen"):
        if "-vl" in name or name.startswith("qwen3.8"):
            return True
        return None
    return None


def _has_alpha(im: Any) -> bool:
    try:
        if im.mode == "P":
            return "transparency" in im.info
        low = im.getchannel("A").getextrema()[0]
        return bool(low < 255)
    except Exception:
        return False


@lru_cache(maxsize=64)
def _encoded(path: str, mtime_ns: int, size: int) -> tuple[str, str] | None:
    data = Path(path).read_bytes()
    media = mimetypes.guess_type(path)[0] or "image/jpeg"
    try:
        from PIL import Image, ImageOps

        with Image.open(io.BytesIO(data)) as opened:
            im = ImageOps.exif_transpose(opened)
            w, h = im.size
            animated = getattr(opened, "is_animated", False)
            if (
                max(w, h) > MAX_SIDE
                or w * h > MAX_PIXELS
                or len(data) > 1024 * 1024
                or (media == "image/gif" and not animated)
            ):
                scale = min(1.0, MAX_SIDE / max(w, h), (MAX_PIXELS / (w * h)) ** 0.5)
                if scale < 1.0:
                    im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))))
                if media == "image/png" and im.mode in ("RGBA", "LA", "P") and _has_alpha(im):
                    out = io.BytesIO()
                    im.save(out, format="PNG", optimize=True)
                    data, media = out.getvalue(), "image/png"
                else:
                    out = io.BytesIO()
                    im.convert("RGB").save(out, format="JPEG", quality=85, optimize=True)
                    data, media = out.getvalue(), "image/jpeg"
    except Exception as exc:
        logger.debug("image %s not scaled (%s); sent as is", path, exc)
    if len(data) > MAX_BYTES:
        return None
    return media, base64.b64encode(data).decode("ascii")


def image_data_url(path: str) -> str | None:
    try:
        st = Path(path).stat()
    except OSError:
        return None
    encoded = _encoded(path, st.st_mtime_ns, st.st_size)
    if encoded is None:
        return None
    media, b64 = encoded
    return f"data:{media};base64,{b64}"


def has_images(messages: list[Message]) -> bool:
    return any(m.role == Role.USER and m.images for m in messages)


def missing_note(names: list[str]) -> str:
    shown = ", ".join(names[:5]) + (" …" if len(names) > 5 else "")
    return (
        f"\n\n[{len(names)} attached image{'s' if len(names) != 1 else ''} ({shown}) cannot "
        "be shown to you: this model does not take images. Say so plainly rather than "
        "describing what you cannot see; the files are in the workspace.]"
    )


def content_parts(message: Message) -> str | list[dict[str, object]]:
    if not message.images:
        return message.content or ""
    parts: list[dict[str, object]] = []
    dropped: list[str] = []
    for path in message.images:
        url = image_data_url(path)
        if url is None:
            dropped.append(Path(path).name)
            continue
        parts.append({"type": "image_url", "image_url": {"url": url, "detail": "auto"}})
    text = message.content or ""
    if dropped:
        text += (
            f"\n\n[{len(dropped)} attached image{'s' if len(dropped) != 1 else ''} could not be "
            f"included: {', '.join(dropped)}; missing or too large.]"
        )
    if not parts:
        return text
    return [{"type": "text", "text": text}, *parts]


def without_images(messages: list[Message]) -> list[Message]:
    out: list[Message] = []
    for m in messages:
        if m.role == Role.USER and m.images:
            names = [Path(p).name for p in m.images]
            out.append(
                m.model_copy(
                    update={"images": None, "content": (m.content or "") + missing_note(names)}
                )
            )
        else:
            out.append(m)
    return out


__all__ = [
    "IMAGE_SUFFIXES",
    "content_parts",
    "has_images",
    "image_data_url",
    "is_image",
    "missing_note",
    "model_takes_images",
    "says_no_images",
    "without_images",
]
