#!/usr/bin/env python3
"""
Precision Document Editor CLI (Linux Mint / OpenCV + Pillow + Tesseract)
Lokalna edycja skanów i wzorów dokumentów z zachowaniem gilosza, bez PyTorcha.
"""

import argparse
import json
import os
import subprocess
import sys
import time
from typing import Any

import cv2
import numpy as np
import pytesseract
from PIL import Image, ImageDraw, ImageFilter, ImageFont

LANCZOS = getattr(Image, "Resampling", Image).LANCZOS


# ---------------------------------------------------------------------------
# Czcionki (dynamiczne wykrywanie pod Linux Mint / Debian / Alpine)
# ---------------------------------------------------------------------------
def resolve_font(pattern: str, fallbacks: list[str], required: bool = True) -> str | None:
    try:
        out = subprocess.check_output(
            ["fc-match", "-f", "%{file}", pattern],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        if out and os.path.exists(out):
            return out
    except Exception:
        pass
    for path in fallbacks:
        expanded = os.path.expanduser(path)
        if os.path.exists(expanded):
            return expanded
    if required:
        raise FileNotFoundError(f"Nie znaleziono czcionki dla wzorca: {pattern}")
    return None


def get_default_fonts() -> dict[str, str | None]:
    sans = resolve_font(
        "Liberation Sans:style=Regular",
        [
            "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
            "/usr/share/fonts/liberation/LiberationSans-Regular.ttf",
        ],
    )
    mono = resolve_font(
        "Liberation Mono:style=Regular",
        [
            "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
            "/usr/share/fonts/liberation/LiberationMono-Regular.ttf",
        ],
    )
    ocrb = resolve_font(
        "OCR-B",
        [
            "~/.local/share/fonts/ocrb10.ttf",
            "~/.local/share/fonts/OCRB.ttf",
            "/usr/local/share/fonts/ocrb10.ttf",
            "/usr/share/fonts/truetype/ocrb/ocrb10.ttf",
        ],
        required=False,
    )
    # fc-match zwraca fallback nawet jak OCR-B nie istnieje — sprawdź nazwę pliku
    if ocrb and "ocr" not in os.path.basename(ocrb).lower():
        ocrb = None
    return {"sans": sans, "mono": mono, "ocrb": ocrb}


# ---------------------------------------------------------------------------
# Tryb --inspect: szybkie mapowanie boksów OCR nowego dokumentu
# ---------------------------------------------------------------------------
def inspect_document(image_path: str, lang: str = "ukr+eng+pol", min_conf: float = 20.0) -> None:
    img = Image.open(image_path).convert("RGB")
    w, h = img.size
    print(f"Obraz: {image_path} ({w}x{h})")
    data = pytesseract.image_to_data(
        img, lang=lang, config="--psm 6", output_type=pytesseract.Output.DICT
    )
    n = len(data["text"])
    print(f"{'BOX [x1, y1, x2, y2]':<28} {'CONF':>6}  TEXT")
    print("-" * 72)
    for i in range(n):
        text = data["text"][i].strip()
        try:
            conf = float(data["conf"][i])
        except ValueError:
            conf = -1.0
        if text and conf >= min_conf:
            x1 = data["left"][i]
            y1 = data["top"][i]
            x2 = x1 + data["width"][i]
            y2 = y1 + data["height"][i]
            print(f"[{x1:4d}, {y1:4d}, {x2:4d}, {y2:4d}]        {conf:5.1f}  {text}")


# ---------------------------------------------------------------------------
# 1. Chirurgiczne usuwanie starego tekstu (ochrona gilosza)
# ---------------------------------------------------------------------------
def erase_boxes_preserve_guilloche(
    img_bgr: np.ndarray,
    boxes: list[dict[str, Any]],
    default_thresh: int = 135,
    default_dilate: int = 1,
    default_radius: int = 3,
) -> np.ndarray:
    if not boxes:
        return img_bgr

    gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
    result = img_bgr.copy()

    # Grupuj po parametrach inpaintingu, żeby domyślne pola poszły jednym czystym przebiegiem
    grouped: dict[tuple[int, int], list[tuple[list[int], int]]] = {}
    for item in boxes:
        box = item["box"]
        thresh = int(item.get("ink_thresh", default_thresh))
        dilate_iter = int(item.get("dilate", default_dilate))
        radius = int(item.get("radius", default_radius))
        grouped.setdefault((dilate_iter, radius), []).append((box, thresh))

    for (dilate_iter, radius), entries in grouped.items():
        mask = np.zeros(gray.shape, dtype=np.uint8)
        cur_gray = cv2.cvtColor(result, cv2.COLOR_BGR2GRAY)
        for (x1, y1, x2, y2), thresh in entries:
            roi = cur_gray[y1:y2, x1:x2]
            mask[y1:y2, x1:x2] = np.maximum(
                mask[y1:y2, x1:x2], (roi < thresh).astype(np.uint8) * 255
            )
        if dilate_iter > 0:
            mask = cv2.dilate(mask, np.ones((3, 3), np.uint8), iterations=dilate_iter)
        result = cv2.inpaint(result, mask, radius, cv2.INPAINT_TELEA)

    return result


# ---------------------------------------------------------------------------
# 2. Renderowanie tekstu 1:1 (2x supersampling + condensed + Multiply)
# ---------------------------------------------------------------------------
def render_field_multiply(
    base_rgb: Image.Image,
    text: str,
    box: list[int],
    font_path: str,
    font_pt: int = 39,
    condensed: float = 0.88,
    stroke_2x: int = 1,
    ink_rgb: tuple[int, int, int] = (10, 10, 10),
    alpha: int = 248,
    blur_radius: float = 0.2,
    y_offset_min: int = 4,
    x_offset: int = 0,
) -> Image.Image:
    x1, y1, x2, y2 = box
    box_h = y2 - y1

    font_2x = ImageFont.truetype(font_path, font_pt * 2)
    # Wystarczająco szerokie płótno tymczasowe pod długie ciągi znaków
    tmp_w = max(2400, len(text) * font_pt * 3)
    tmp_h = max(400, font_pt * 6)
    tmp = Image.new("RGBA", (tmp_w, tmp_h), (0, 0, 0, 0))
    draw = ImageDraw.Draw(tmp)
    draw.text(
        (40, 40),
        text,
        font=font_2x,
        fill=(*ink_rgb, alpha),
        stroke_width=stroke_2x,
        stroke_fill=(*ink_rgb, alpha),
    )

    bbox = tmp.split()[3].getbbox()
    if not bbox:
        return base_rgb
    tight = tmp.crop(bbox)

    new_w = max(1, int(round(tight.width * 0.5 * condensed)))
    new_h = max(1, int(round(tight.height * 0.5)))
    scaled = tight.resize((new_w, new_h), LANCZOS)
    if blur_radius > 0:
        scaled = scaled.filter(ImageFilter.GaussianBlur(radius=blur_radius))

    paste_x = x1 + x_offset
    paste_y = y1 + max(y_offset_min, (box_h - new_h) // 2)

    base_arr = np.array(base_rgb, dtype=np.float32)
    layer = Image.new("RGBA", base_rgb.size, (0, 0, 0, 0))
    layer.paste(scaled, (paste_x, paste_y))
    layer_arr = np.array(layer, dtype=np.float32)

    a = layer_arr[:, :, 3:4] / 255.0
    fg = layer_arr[:, :, :3]
    multiplied = (base_arr * fg) / 255.0
    out = base_arr * (1.0 - a) + multiplied * a
    return Image.fromarray(np.clip(out, 0, 255).astype(np.uint8), "RGB")


# ---------------------------------------------------------------------------
# 3. Strefa MRZ (ICAO 9303 + auto-sumy kontrolne + czyszczenie kropki w '0')
# ---------------------------------------------------------------------------
def icao_check_digit(field: str) -> str:
    weights = (7, 3, 1)
    total = 0
    for i, ch in enumerate(field):
        if ch == "<":
            val = 0
        elif ch.isdigit():
            val = int(ch)
        else:
            val = ord(ch.upper()) - ord("A") + 10
        total += val * weights[i % 3]
    return str(total % 10)


def build_td3_mrz(spec: dict[str, str]) -> tuple[str, str]:
    country = spec["country"].upper()[:3].ljust(3, "<")
    surname = spec["surname"].upper().replace(" ", "<")
    given = spec["given"].upper().replace(" ", "<")
    line1 = f"P<{country}{surname}<<{given}"[:44].ljust(44, "<")

    doc9 = spec["doc_no"].upper()[:9].ljust(9, "<")
    cd_doc = icao_check_digit(doc9)
    nat = spec.get("nationality", country).upper()[:3].ljust(3, "<")
    dob = spec["dob_yymmdd"]
    cd_dob = icao_check_digit(dob)
    sex = spec["sex"].upper()[:1]
    exp = spec["exp_yymmdd"]
    cd_exp = icao_check_digit(exp)
    opt_raw = spec.get("optional_data", "").upper().replace("-", "")
    opt14 = opt_raw[:14].ljust(14, "<")
    cd_opt = icao_check_digit(opt14) if opt_raw else "<"

    composite = doc9 + cd_doc + dob + cd_dob + exp + cd_exp + opt14 + (
        cd_opt if cd_opt != "<" else "0"
    )
    cd_comp = icao_check_digit(composite)
    line2 = f"{doc9}{cd_doc}{nat}{dob}{cd_dob}{sex}{exp}{cd_exp}{opt14}{cd_opt}{cd_comp}"
    assert len(line1) == 44 and len(line2) == 44, "Błąd długości MRZ (musi być 44 znaki)"
    return line1, line2


def _render_mrz_char(
    ch: str,
    font: ImageFont.FreeTypeFont,
    ink_rgb: tuple[int, int, int],
    condensed: float,
    strip_zero_dot: bool,
) -> Image.Image:
    tile = Image.new("RGB", (120, 120), (255, 255, 255))
    draw = ImageDraw.Draw(tile)
    draw.text((20, 15), ch, font=font, fill=ink_rgb)

    arr = np.array(tile)
    gray = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)

    # Usuwa środkową kropkę z zera '0' w LiberationMono (zostawia tylko główny owal)
    if ch == "0" and strip_zero_dot:
        fg = (gray < 200).astype(np.uint8)
        num_labels, labels, stats, _ = cv2.connectedComponentsWithStats(fg, connectivity=8)
        if num_labels > 2:
            areas = stats[1:, cv2.CC_STAT_AREA]
            main_label = int(np.argmax(areas)) + 1
            for lbl in range(1, num_labels):
                if lbl != main_label:
                    arr[labels == lbl] = (255, 255, 255)

    # Przytnij tylko szerokość znaku, zachowując spójną linię bazową Y
    gray_clean = cv2.cvtColor(arr, cv2.COLOR_RGB2GRAY)
    cols = np.where(np.any(gray_clean < 245, axis=0))[0]
    rows = np.where(np.any(gray_clean < 245, axis=1))[0]
    if len(cols) == 0 or len(rows) == 0:
        return Image.new("RGB", (1, 1), (255, 255, 255))

    x_min, x_max = max(0, int(cols[0]) - 1), min(arr.shape[1], int(cols[-1]) + 2)
    crop = Image.fromarray(arr[:, x_min:x_max], "RGB")

    if abs(condensed - 1.0) > 1e-3:
        nw = max(1, int(round(crop.width * condensed)))
        crop = crop.resize((nw, crop.height), LANCZOS)
    return crop


def render_mrz_zone(
    base_rgb: Image.Image, mrz_cfg: dict[str, Any], fonts: dict[str, str | None]
) -> Image.Image:
    out = base_rgb.copy()
    draw = ImageDraw.Draw(out)

    # 1. Czyste białe tło w strefie MRZ
    bg_box = mrz_cfg["bg_box"]
    draw.rectangle(bg_box, fill=(255, 255, 255))

    # 2. Linie MRZ (bezpośrednio lub automatycznie z danych TD3)
    if "lines" in mrz_cfg:
        line1, line2 = mrz_cfg["lines"][0], mrz_cfg["lines"][1]
    elif "td3" in mrz_cfg:
        line1, line2 = build_td3_mrz(mrz_cfg["td3"])
    else:
        raise ValueError("Sekcja 'mrz' wymaga klucza 'lines' albo 'td3'.")

    use_ocrb = bool(fonts.get("ocrb")) and not mrz_cfg.get("force_mono", False)
    font_path = mrz_cfg.get("font_path") or (fonts["ocrb"] if use_ocrb else fonts["mono"])
    font_pt = int(mrz_cfg.get("font_pt", 40))
    condensed = float(mrz_cfg.get("condensed", 1.0 if use_ocrb else 0.86))
    strip_zero_dot = bool(mrz_cfg.get("strip_zero_dot", not use_ocrb))
    ink_rgb = tuple(mrz_cfg.get("ink_rgb", [18, 18, 18]))
    x_start = int(mrz_cfg.get("x_start", 76))
    x_end = int(mrz_cfg.get("x_end", 1340))
    y_lines = mrz_cfg.get("y_lines", [808, 882])
    blur_radius = float(mrz_cfg.get("blur", 0.25))

    font = ImageFont.truetype(font_path, font_pt)

    # Oblicz wspólny pionowy offset linii bazowej na podstawie znaku 'P'
    ref_tile = Image.new("L", (120, 120), 255)
    ImageDraw.Draw(ref_tile).text((20, 15), "P", font=font, fill=0)
    ref_rows = np.where(np.any(np.array(ref_tile) < 245, axis=1))[0]
    top_trim = int(ref_rows[0]) if len(ref_rows) > 0 else 15
    bot_trim = int(ref_rows[-1]) + 4 if len(ref_rows) > 0 else 90

    mrz_layer = Image.new("RGB", out.size, (255, 255, 255))
    for line, y_pos in zip([line1, line2], y_lines):
        step = (x_end - x_start) / len(line)
        for i, ch in enumerate(line):
            glyph = _render_mrz_char(ch, font, ink_rgb, condensed, strip_zero_dot)
            glyph_band = glyph.crop((0, top_trim, glyph.width, min(glyph.height, bot_trim)))
            cell_x = int(round(x_start + i * step))
            # Wyśrodkuj znak w jego kolumnie
            paste_x = cell_x + max(0, int((step - glyph_band.width) // 2))
            mrz_layer.paste(glyph_band, (paste_x, int(y_pos)))

    if blur_radius > 0:
        # Rozmyj tylko wycinek ze strefy MRZ
        x1, y1, x2, y2 = bg_box
        sub = mrz_layer.crop((x1, y1, x2, y2)).filter(ImageFilter.GaussianBlur(radius=blur_radius))
        out.paste(sub, (x1, y1))
    else:
        x1, y1, x2, y2 = bg_box
        out.paste(mrz_layer.crop((x1, y1, x2, y2)), (x1, y1))

    print(f"MRZ L1: {line1}")
    print(f"MRZ L2: {line2}")
    return out


# ---------------------------------------------------------------------------
# 4. Podmiana portretu (FLOODFILL_FIXED_RANGE + 100% maska + grawer B&W)
# ---------------------------------------------------------------------------
def replace_portrait(base_rgb: Image.Image, cfg: dict[str, Any]) -> Image.Image:
    portrait_path = os.path.expanduser(cfg["path"])
    if not os.path.exists(portrait_path):
        raise FileNotFoundError(f"Nie znaleziono zdjęcia portretowego: {portrait_path}")

    px1, py1, px2, py2 = cfg["box"]
    pw, ph = px2 - px1, py2 - py1
    tol = int(cfg.get("bg_tolerance", 18))
    remove_bg = bool(cfg.get("remove_bg", True))
    bw_engraving = bool(cfg.get("bw_engraving", True))

    portrait_rgb = Image.open(portrait_path).convert("RGB")
    p_arr = np.array(portrait_rgb)
    h_p, w_p = p_arr.shape[:2]

    if remove_bg:
        p_bgr = cv2.cvtColor(p_arr, cv2.COLOR_RGB2BGR)
        ff_mask = np.zeros((h_p + 2, w_p + 2), np.uint8)
        flags = cv2.FLOODFILL_MASK_ONLY | cv2.FLOODFILL_FIXED_RANGE | (255 << 8)
        seeds = [
            (1, 1),
            (w_p - 2, 1),
            (w_p // 2, 1),
            (1, h_p // 3),
            (w_p - 2, h_p // 3),
        ]
        for sx, sy in seeds:
            if ff_mask[sy + 1, sx + 1] == 0:
                cv2.floodFill(
                    p_bgr.copy(), ff_mask, (sx, sy), 0, (tol, tol, tol), (tol, tol, tol), flags
                )
        person_mask = 255 - ff_mask[1:-1, 1:-1]

        contours, _ = cv2.findContours(person_mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        solid_mask = np.zeros((h_p, w_p), dtype=np.uint8)
        if contours:
            largest = max(contours, key=cv2.contourArea)
            cv2.drawContours(solid_mask, [largest], -1, 255, thickness=-1)
        else:
            solid_mask[:] = 255

        alpha_soft = cv2.erode(
            solid_mask, np.ones((3, 3), np.uint8), iterations=1, borderType=cv2.BORDER_REPLICATE
        )
        alpha_soft = cv2.GaussianBlur(alpha_soft, (5, 5), 1.2, borderType=cv2.BORDER_REPLICATE)
    else:
        alpha_soft = np.full((h_p, w_p), 255, dtype=np.uint8)

    rgba = np.zeros((h_p, w_p, 4), dtype=np.uint8)
    if bw_engraving:
        gray = cv2.cvtColor(p_arr, cv2.COLOR_RGB2GRAY).astype(np.float32)
        gray = np.clip(gray * 0.94 + 12.0, 20.0, 240.0).astype(np.uint8)
        rgba[:, :, 0] = gray
        rgba[:, :, 1] = gray
        rgba[:, :, 2] = gray
    else:
        rgba[:, :, :3] = p_arr
    rgba[:, :, 3] = alpha_soft
    portrait_rgba = Image.fromarray(rgba, "RGBA")

    # Skalowanie do szerokości boksa z równym docięciem dołu
    scale = pw / w_p
    new_h = int(round(h_p * scale))
    portrait_resized = portrait_rgba.resize((pw, new_h), LANCZOS)
    if new_h > ph:
        portrait_resized = portrait_resized.crop((0, 0, pw, ph))
        paste_y_rel = 0
    else:
        paste_y_rel = ph - new_h

    canvas_new = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    canvas_new.paste(portrait_resized, (0, paste_y_rel))
    new_alpha_box = np.array(canvas_new.split()[3])

    # Czyszczenie wystających resztek starego portretu wyłącznie poza nową postacią
    old_region = np.array(base_rgb.crop((px1, py1, px2, py2)).convert("RGB"))
    old_gray = cv2.cvtColor(old_region, cv2.COLOR_RGB2GRAY)
    outside_new = (new_alpha_box < 40).astype(np.uint8) * 255
    old_thresh = int(cfg.get("old_cleanup_thresh", 175))
    cleanup_mask = cv2.bitwise_and((old_gray < old_thresh).astype(np.uint8) * 255, outside_new)
    cleanup_mask = cv2.dilate(cleanup_mask, np.ones((5, 5), np.uint8), iterations=1)

    cleaned_bgr = cv2.inpaint(
        cv2.cvtColor(old_region, cv2.COLOR_RGB2BGR), cleanup_mask, 5, cv2.INPAINT_TELEA
    )
    cleaned_rgba = Image.fromarray(cv2.cvtColor(cleaned_bgr, cv2.COLOR_BGR2RGB)).convert("RGBA")

    final_crop = Image.alpha_composite(cleaned_rgba, canvas_new).convert("RGB")
    result = base_rgb.copy()
    result.paste(final_crop, (px1, py1))
    return result


# ---------------------------------------------------------------------------
# 5. Opcjonalna podmiana podpisu (Catmull-Rom + 2x supersampling + Multiply)
# ---------------------------------------------------------------------------
def _catmull_rom(pts: list[list[float]], n: int = 40) -> np.ndarray:
    arr = np.array(pts, dtype=np.float32)
    padded = np.vstack([arr[0], arr, arr[-1]])
    out = []
    for i in range(len(padded) - 3):
        p0, p1, p2, p3 = padded[i], padded[i + 1], padded[i + 2], padded[i + 3]
        t = np.linspace(0.0, 1.0, n, endpoint=False)[:, None]
        seg = 0.5 * (
            (2.0 * p1)
            + (-p0 + p2) * t
            + (2.0 * p0 - 5.0 * p1 + 4.0 * p2 - p3) * (t**2)
            + (-p0 + 3.0 * p1 - 3.0 * p2 + p3) * (t**3)
        )
        out.append(seg)
    out.append(arr[-1][None, :])
    return np.vstack(out)


def replace_signature(base_rgb: Image.Image, sig_cfg: dict[str, Any]) -> Image.Image:
    sx1, sy1, sx2, sy2 = sig_cfg["box"]
    rw, rh = sx2 - sx1, sy2 - sy1

    img_bgr = cv2.cvtColor(np.array(base_rgb), cv2.COLOR_RGB2BGR)
    if sig_cfg.get("erase_old", True):
        roi_gray = cv2.cvtColor(img_bgr[sy1:sy2, sx1:sx2], cv2.COLOR_BGR2GRAY)
        sig_mask = np.zeros((img_bgr.shape[0], img_bgr.shape[1]), dtype=np.uint8)
        thresh = int(sig_cfg.get("erase_thresh", 140))
        sig_mask[sy1:sy2, sx1:sx2] = (roi_gray < thresh).astype(np.uint8) * 255
        sig_mask = cv2.dilate(sig_mask, np.ones((3, 3), np.uint8), iterations=1)
        img_bgr = cv2.inpaint(img_bgr, sig_mask, 3, cv2.INPAINT_TELEA)

    pts = sig_cfg.get("points")
    if pts:
        curve = _catmull_rom(pts, n=40)
        scale = 2
        canvas = np.full((rh * scale, rw * scale, 3), 255, dtype=np.uint8)
        ink_rgb = sig_cfg.get("ink_rgb", [26, 22, 22])
        ink_bgr = (int(ink_rgb[2]), int(ink_rgb[1]), int(ink_rgb[0]))
        thickness = float(sig_cfg.get("thickness", 2.1))

        total = len(curve)
        for i in range(1, total):
            x, y = curve[i]
            dy = y - curve[i - 1][1]
            r = thickness + 1.0 * np.clip(dy / 1.4, -0.45, 1.0)
            if i > total * 0.85:
                taper = max(0.35, 1.0 - (i - total * 0.85) / (total * 0.15))
                r *= taper
            cv2.circle(
                canvas,
                (int(round(x * scale)), int(round(y * scale))),
                max(1, int(round(r * scale))),
                ink_bgr,
                -1,
                cv2.LINE_AA,
            )

        sig_layer = cv2.resize(canvas, (rw, rh), interpolation=cv2.INTER_AREA)
        sig_layer = cv2.GaussianBlur(sig_layer, (3, 3), 0.45)

        roi_f = img_bgr[sy1:sy2, sx1:sx2].astype(np.float32)
        sig_f = sig_layer.astype(np.float32) / 255.0
        img_bgr[sy1:sy2, sx1:sx2] = np.clip(roi_f * sig_f, 0, 255).astype(np.uint8)

    return Image.fromarray(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB), "RGB")


# ---------------------------------------------------------------------------
# 6. Zapis + opcjonalne metadane EXIF skanera płaskiego
# ---------------------------------------------------------------------------
def save_output(img_rgb: Image.Image, output_path: str, cfg: dict[str, Any]) -> None:
    quality = int(cfg.get("jpeg_quality", 95))
    scanner_cfg = cfg.get("scanner_exif")

    if not scanner_cfg or not scanner_cfg.get("enabled", True):
        img_rgb.save(output_path, "JPEG", quality=quality)
        return

    w, h = img_rgb.size
    dpi = int(scanner_cfg.get("dpi", 300))
    scan_dt = scanner_cfg.get("datetime", time.strftime("%Y:%m:%d %H:%M:%S"))

    exif = Image.Exif()
    exif[271] = scanner_cfg.get("make", "Canon")
    exif[272] = scanner_cfg.get("model", "CanoScan LiDE 400")
    exif[274] = 1
    exif[282] = float(dpi)
    exif[283] = float(dpi)
    exif[296] = 2
    exif[305] = scanner_cfg.get("software", "IJ Scan Utility")
    exif[306] = scan_dt

    exif_ifd = exif.get_ifd(0x8769)
    exif_ifd[36867] = scan_dt
    exif_ifd[36868] = scan_dt
    exif_ifd[40961] = 1
    exif_ifd[40962] = w
    exif_ifd[40963] = h

    img_rgb.save(output_path, "JPEG", quality=quality, dpi=(dpi, dpi), exif=exif.tobytes())

    if scanner_cfg.get("sync_mtime", True):
        try:
            ts = time.mktime(time.strptime(scan_dt, "%Y:%m:%d %H:%M:%S"))
            os.utime(output_path, (ts, ts))
        except ValueError:
            pass


# ---------------------------------------------------------------------------
# Główny pipeline
# ---------------------------------------------------------------------------
def run_pipeline(input_path: str, output_path: str, config_path: str) -> None:
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = json.load(f)

    fonts = get_default_fonts()
    img_bgr = cv2.imread(input_path)
    if img_bgr is None:
        raise FileNotFoundError(f"Nie udało się wczytać obrazu: {input_path}")

    text_defaults = cfg.get("text_defaults", {})
    fields = cfg.get("fields", [])
    extra_erase = cfg.get("erase_only", [])

    # 1. Jednoczesne chirurgiczne wymazanie pól tekstowych + opcjonalnych artefaktów (np. narożnik L)
    to_erase = []
    for fld in fields:
        if fld.get("erase", True):
            to_erase.append(
                {
                    "box": fld["box"],
                    "ink_thresh": fld.get("ink_thresh", text_defaults.get("ink_thresh", 135)),
                    "dilate": fld.get("dilate", text_defaults.get("dilate", 1)),
                    "radius": fld.get("radius", text_defaults.get("radius", 3)),
                }
            )
    for ex in extra_erase:
        to_erase.append(ex)

    img_bgr = erase_boxes_preserve_guilloche(img_bgr, to_erase)
    img_rgb = Image.fromarray(cv2.cvtColor(img_bgr, cv2.COLOR_BGR2RGB), "RGB")

    # 2. Podmiana portretu (jeśli podano)
    if cfg.get("portrait"):
        img_rgb = replace_portrait(img_rgb, cfg["portrait"])

    # 3. Renderowanie nowych pól tekstowych
    default_font = text_defaults.get("font_path") or fonts["sans"]
    for fld in fields:
        img_rgb = render_field_multiply(
            base_rgb=img_rgb,
            text=fld["text"],
            box=fld["box"],
            font_path=fld.get("font_path") or default_font,
            font_pt=int(fld.get("font_pt", text_defaults.get("font_pt", 39))),
            condensed=float(fld.get("condensed", text_defaults.get("condensed", 0.88))),
            stroke_2x=int(fld.get("stroke_2x", text_defaults.get("stroke_2x", 1))),
            ink_rgb=tuple(fld.get("ink_rgb", text_defaults.get("ink_rgb", [10, 10, 10]))),
            alpha=int(fld.get("alpha", text_defaults.get("alpha", 248))),
            blur_radius=float(fld.get("blur", text_defaults.get("blur", 0.2))),
            y_offset_min=int(fld.get("y_offset_min", text_defaults.get("y_offset_min", 4))),
            x_offset=int(fld.get("x_offset", 0)),
        )

    # 4. Strefa MRZ (jeśli podano)
    if cfg.get("mrz"):
        img_rgb = render_mrz_zone(img_rgb, cfg["mrz"], fonts)

    # 5. Podpis (jeśli podano)
    if cfg.get("signature"):
        img_rgb = replace_signature(img_rgb, cfg["signature"])

    # 6. Zapis końcowy + opcjonalny EXIF skanera
    save_output(img_rgb, output_path, cfg)
    print(f"OK: zapisano {output_path} ({os.path.getsize(output_path)} B)")


def main() -> None:
    parser = argparse.ArgumentParser(description="Precision Document Editor CLI (OpenCV + Pillow)")
    parser.add_argument("--input", "-i", required=True, help="Ścieżka do oryginalnego obrazu")
    parser.add_argument("--output", "-o", help="Ścieżka pliku wynikowego JPEG")
    parser.add_argument("--config", "-c", help="Plik JSON z definicją zmian")
    parser.add_argument(
        "--inspect",
        action="store_true",
        help="Tryb inspekcji: wypisuje boksy OCR [x1, y1, x2, y2] bez edycji obrazu",
    )
    parser.add_argument("--lang", default="ukr+eng+pol", help="Języki OCR dla --inspect")
    args = parser.parse_args()

    if args.inspect:
        inspect_document(args.input, lang=args.lang)
        return

    if not args.output or not args.config:
        parser.error("Bez --inspect wymagane są parametry --output oraz --config.")

    run_pipeline(args.input, args.output, args.config)


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"BŁĄD: {exc}", file=sys.stderr)
        sys.exit(1)