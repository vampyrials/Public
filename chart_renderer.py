from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import io
import logging
import math
import re
import time
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageChops, ImageDraw, ImageEnhance, ImageFilter, ImageFont

logger = logging.getLogger("hex-oracle")

GECKOTERMINAL_OHLCV_URL = (
    "https://api.geckoterminal.com/api/v2/networks/{network}/pools/{pool}/ohlcv/{timeframe}"
)
GECKOTERMINAL_TRADES_URL = (
    "https://api.geckoterminal.com/api/v2/networks/{network}/pools/{pool}/trades"
)
_VALID_EVM_POOL_RE = re.compile(r"^0x(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_VALID_SOL_POOL_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

# Pure Black & White Monochrome Liquid Metal / Chrome / Mercury Palette (0% color saturation)
BG = (5, 5, 7)               # #050507 pure obsidian canvas
STUDIO_TOP = (12, 13, 16)    # #0C0D10 brushed carbon zenith
STUDIO_BOT = (4, 4, 6)       # #040406 matte onyx floor
PLOT_BG = (6, 6, 8)          # #060608 dark obsidian chart well
PANEL = (13, 14, 17)         # #0D0E11 forged dark-chrome plate
PANEL_ALT = (19, 21, 25)     # #131519 raised chrome row sheen
BORDER = (58, 62, 70)        # #3A3E46 gunmetal bezel
BORDER_HI = (232, 236, 242)  # #E8ECF2 mirror-chrome edge
GRID = (26, 28, 34)          # #1A1C22 subtle hairline divider
TEXT_HI = (246, 248, 252)    # #F6F8FC pure chrome-white
TEXT_MID = (172, 178, 188)   # #ACB2BC brushed silver
TEXT_DIM = (104, 110, 120)   # #686E78 smoked pewter
X_BLUE = (200, 206, 216)     # #C8CED8 satin chrome
EMA_COL = (180, 186, 196)    # #B4BAC4 mercury silver
EMERALD = (236, 240, 246)    # #ECF0F6 brushed liquid-chrome white (up / positive)
EMERALD_DIM = (84, 88, 98)   # #545862 muted silver
CRIMSON = (146, 152, 164)    # #9298A4 brushed pewter-chrome (down / negative)
CRIMSON_DIM = (42, 46, 54)   # #2A2E36 smoked gunmetal
GOLD = (206, 210, 218)       # #CED2DA satin platinum (ENTRY line)
INDIGO = (164, 170, 180)     # #A4AAB4 pewter silver
CYAN = X_BLUE                # unified liquid-chrome accent

_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}

_BOLD_FONT_PATHS = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]
_REG_FONT_PATHS = [
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
]
_MONO_FONT_PATHS = [
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/SFNSMono.ttf",
    "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeMonoBold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
]


def _get_font(kind: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (kind, int(size))
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    paths = _BOLD_FONT_PATHS if kind == "bold" else (_MONO_FONT_PATHS if kind == "mono" else _REG_FONT_PATHS)
    for p in paths:
        if Path(p).exists():
            try:
                f = ImageFont.truetype(p, size=int(size))
                _FONT_CACHE[key] = f
                return f
            except Exception:
                continue
    try:
        f = ImageFont.load_default(size=int(size))
    except TypeError:
        f = ImageFont.load_default()
    _FONT_CACHE[key] = f
    return f


_CJK_FONT_PATHS = [
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Medium.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
]
_CJK_FONT_PATH_CACHE: str | None = None
_CJK_FONT_CHECKED: bool = False


def _get_cjk_font_path() -> str | None:
    global _CJK_FONT_PATH_CACHE, _CJK_FONT_CHECKED
    if not _CJK_FONT_CHECKED:
        _CJK_FONT_CHECKED = True
        for p in _CJK_FONT_PATHS:
            if Path(p).exists():
                _CJK_FONT_PATH_CACHE = p
                break
    return _CJK_FONT_PATH_CACHE


def _has_cjk(text: str) -> bool:
    return any(0x4E00 <= ord(ch) <= 0x9FFF for ch in str(text or ""))


def _get_symbol_font(text: str, size: int, fallback: ImageFont.FreeTypeFont | ImageFont.ImageFont) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    if _has_cjk(text):
        cjk_p = _get_cjk_font_path()
        if cjk_p:
            key = ("cjk", int(size))
            if key in _FONT_CACHE:
                return _FONT_CACHE[key]
            try:
                f = ImageFont.truetype(cjk_p, size=int(size))
                _FONT_CACHE[key] = f
                return f
            except Exception:
                pass
    return fallback


def _normalize_glyphs(text: str) -> str:
    return (
        str(text or "")
        .replace("\u2264", "<=")
        .replace("\u2265", ">=")
        .replace("\u20ae", "T")
    )


def _is_bidi_or_fmt_cp(cp: int) -> bool:
    return (
        (0x200B <= cp <= 0x200F)
        or (0x202A <= cp <= 0x202E)
        or (0x2066 <= cp <= 0x2069)
        or cp == 0xFEFF
        or (0x2200 <= cp <= 0x22FF)
    )


def _clean_symbol_text(text: str, max_len: int) -> str:
    allow_cjk = _get_cjk_font_path() is not None
    out_chars: list[str] = []
    for ch in _normalize_glyphs(text):
        cp = ord(ch)
        if _is_bidi_or_fmt_cp(cp):
            continue
        if (0x0020 <= cp <= 0x007E) or (0x00A0 <= cp <= 0x052F) or (0x2000 <= cp <= 0x21FF) or (allow_cjk and 0x4E00 <= cp <= 0x9FFF):
            out_chars.append(ch)
    cleaned = " ".join("".join(out_chars).split()).strip().lstrip("$")
    return cleaned[:max_len] if cleaned else "TOKEN"


def _fit_text_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: float,
) -> str:
    if not text or draw.textlength(text, font=font) <= max_width:
        return text
    out = text
    while len(out) > 2 and draw.textlength(out + "…", font=font) > max_width:
        out = out[:-1]
    return (out + "…") if len(out) < len(text) else out


def _fmt_compact_usd(val: float, high_precision: bool = False) -> str:
    if not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0.0:
        val = 0.0
    if val >= 1_000_000_000:
        return f"${val / 1_000_000_000:.2f}B"
    if val >= 100_000_000:
        return f"${val / 1_000_000:.0f}M"
    if val >= 10_000_000:
        return f"${val / 1_000_000:.1f}M"
    if val >= 1_000_000:
        return f"${val / 1_000_000:.2f}M"
    if val >= 100_000:
        return f"${val / 1_000:.1f}K" if high_precision else f"${val / 1_000:.0f}K"
    if val >= 1_000:
        return f"${val / 1_000:.2f}K" if high_precision else f"${val / 1_000:.1f}K"
    if high_precision and val < 100:
        return f"${val:.1f}"
    return f"${val:.0f}"


def _nice_ticks(lo: float, hi: float, count: int = 5, use_log: bool = False) -> list[float]:
    """Computes clean, human-readable rounded price/MC ticks like TradingView/Rick."""
    if hi <= lo or lo <= 0.0:
        return [lo] if lo > 0 else []
    if use_log:
        log_lo, log_hi = math.log10(lo), math.log10(hi)
        raw = [10.0 ** (log_lo + (log_hi - log_lo) * i / (count + 1)) for i in range(1, count + 1)]
        nice: list[float] = []
        for v in raw:
            mag = 10.0 ** math.floor(math.log10(max(v, 1e-9)))
            step = mag * (0.5 if v / mag < 2.0 else (1.0 if v / mag < 5.0 else 2.5))
            rv = round(v / step) * step
            if lo * 1.02 <= rv <= hi * 0.98 and (not nice or abs(rv - nice[-1]) / max(nice[-1], 1e-9) > 0.08):
                nice.append(rv)
        return nice or raw
    span = hi - lo
    raw_step = span / max(1, count - 1)
    mag = 10.0 ** math.floor(math.log10(max(raw_step, 1e-9)))
    norm = raw_step / mag
    if norm <= 1.0:
        step = 1.0 * mag
    elif norm <= 2.0:
        step = 2.0 * mag
    elif norm <= 2.5:
        step = 2.5 * mag
    elif norm <= 5.0:
        step = 5.0 * mag
    else:
        step = 10.0 * mag
    first = math.ceil(lo / step) * step
    ticks: list[float] = []
    cur = first
    while cur <= hi and len(ticks) < 8:
        if cur > lo:
            ticks.append(cur)
        cur += step
    return ticks


def _draw_dashed_hline(
    draw: ImageDraw.ImageDraw,
    x0: int,
    x1: int,
    y: int,
    color: tuple[int, int, int],
    dash: int = 12,
    gap: int = 10,
    width: int = 2,
) -> None:
    x = x0
    while x < x1:
        draw.line([(x, y), (min(x + dash, x1), y)], fill=color, width=width)
        x += dash + gap


def _clamp_c(v: float) -> int:
    return max(0, min(255, int(round(v))))


def _tint_rgb(rgb: tuple[int, int, int], factor: float) -> tuple[int, int, int]:
    if factor > 1.0:
        t = min(1.0, factor - 1.0)
        return (
            _clamp_c(rgb[0] + (255 - rgb[0]) * t),
            _clamp_c(rgb[1] + (255 - rgb[1]) * t),
            _clamp_c(rgb[2] + (255 - rgb[2]) * t),
        )
    return (_clamp_c(rgb[0] * factor), _clamp_c(rgb[1] * factor), _clamp_c(rgb[2] * factor))


def _lerp_rgb(c1: tuple[int, int, int], c2: tuple[int, int, int], t: float) -> tuple[int, int, int]:
    u = max(0.0, min(1.0, t))
    return (
        _clamp_c(c1[0] + (c2[0] - c1[0]) * u),
        _clamp_c(c1[1] + (c2[1] - c1[1]) * u),
        _clamp_c(c1[2] + (c2[2] - c1[2]) * u),
    )


def _lerp_rgba(
    c1: tuple[int, int, int, int],
    c2: tuple[int, int, int, int],
    t: float,
) -> tuple[int, int, int, int]:
    u = max(0.0, min(1.0, t))
    return (
        _clamp_c(c1[0] + (c2[0] - c1[0]) * u),
        _clamp_c(c1[1] + (c2[1] - c1[1]) * u),
        _clamp_c(c1[2] + (c2[2] - c1[2]) * u),
        _clamp_c(c1[3] + (c2[3] - c1[3]) * u),
    )


def _rounded_mask(w: int, h: int, radius: int) -> Image.Image:
    mask = Image.new("L", (w, h), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle([0, 0, w - 1, h - 1], radius=min(radius, w // 2, h // 2), fill=255)
    return mask


def _vertical_grad_rgba(
    w: int,
    h: int,
    top_rgba: tuple[int, int, int, int],
    bot_rgba: tuple[int, int, int, int],
) -> Image.Image:
    strip = Image.new("RGBA", (1, max(2, h)))
    pix = [_lerp_rgba(top_rgba, bot_rgba, i / max(1, h - 1)) for i in range(max(2, h))]
    strip.putdata(pix)
    return strip.resize((max(1, w), max(1, h)), Image.Resampling.BILINEAR)


def _horizontal_grad_rgba(
    w: int,
    h: int,
    left_rgba: tuple[int, int, int, int],
    right_rgba: tuple[int, int, int, int],
) -> Image.Image:
    strip = Image.new("RGBA", (max(2, w), 1))
    pix = [_lerp_rgba(left_rgba, right_rgba, i / max(1, w - 1)) for i in range(max(2, w))]
    strip.putdata(pix)
    return strip.resize((max(1, w), max(1, h)), Image.Resampling.BILINEAR)


def _paste_glow(
    canvas: Image.Image,
    cx: float,
    cy: float,
    rx: float,
    ry: float,
    rgb: tuple[int, int, int],
    alpha: int,
    blur: int = 18,
    scale: int = 4,
) -> None:
    """Fast cropped 1/4-scale Gaussian radial glow composited cleanly onto RGBA canvas."""
    if alpha <= 0 or rx <= 1 or ry <= 1:
        return
    pad = blur * 2 + 8
    x0 = max(0, int(cx - rx - pad))
    y0 = max(0, int(cy - ry - pad))
    x1 = min(canvas.width, int(cx + rx + pad))
    y1 = min(canvas.height, int(cy + ry + pad))
    bw, bh = x1 - x0, y1 - y0
    if bw < 4 or bh < 4:
        return
    sw, sh = max(2, bw // scale), max(2, bh // scale)
    patch = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    pd = ImageDraw.Draw(patch)
    ex0 = (cx - rx - x0) / scale
    ey0 = (cy - ry - y0) / scale
    ex1 = (cx + rx - x0) / scale
    ey1 = (cy + ry - y0) / scale
    pd.ellipse([ex0, ey0, ex1, ey1], fill=(rgb[0], rgb[1], rgb[2], _clamp_c(alpha)))
    patch = patch.filter(ImageFilter.GaussianBlur(radius=max(1.0, blur / scale)))
    patch = patch.resize((bw, bh), Image.Resampling.BILINEAR)
    canvas.alpha_composite(patch, (x0, y0))


def _paste_shadow_rect(
    canvas: Image.Image,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    radius: int,
    alpha: int,
    blur: int = 18,
    scale: int = 4,
) -> None:
    """Fast cropped 1/4-scale rounded shadow composited onto RGBA canvas."""
    if alpha <= 0 or x1 <= x0 or y1 <= y0:
        return
    pad = blur * 2 + 8
    cx0 = max(0, x0 - pad)
    cy0 = max(0, y0 - pad)
    cx1 = min(canvas.width, x1 + pad)
    cy1 = min(canvas.height, y1 + pad)
    bw, bh = cx1 - cx0, cy1 - cy0
    if bw < 4 or bh < 4:
        return
    sw, sh = max(2, bw // scale), max(2, bh // scale)
    patch = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
    pd = ImageDraw.Draw(patch)
    pd.rounded_rectangle(
        [(x0 - cx0) / scale, (y0 - cy0) / scale, (x1 - cx0) / scale, (y1 - cy0) / scale],
        radius=max(1.0, radius / scale),
        fill=(0, 2, 8, _clamp_c(alpha)),
    )
    patch = patch.filter(ImageFilter.GaussianBlur(radius=max(1.0, blur / scale)))
    patch = patch.resize((bw, bh), Image.Resampling.BILINEAR)
    canvas.alpha_composite(patch, (cx0, cy0))


_BG_CACHE: dict[tuple[Any, ...], Image.Image] = {}
_FRESNEL_CACHE: dict[str, Image.Image] = {}


def _get_fresnel_map(accent: tuple[int, int, int] | None = None) -> Image.Image:
    """Cached 64x64 pure monochrome Liquid Chrome / Mercury specular rim map (0% color saturation)."""
    _ = accent
    hit = _FRESNEL_CACHE.get("chrome_mono")
    if hit is not None:
        return hit
    n = 64
    gunmetal = (44, 47, 54)
    mercury = (166, 172, 182)
    chrome_hi = (250, 252, 255)
    pix: list[tuple[int, int, int, int]] = []
    for y in range(n):
        ny = y / (n - 1)
        for x in range(n):
            nx = x / (n - 1)
            d_tl = max(0.0, 1.0 - math.hypot(nx, ny) * 1.28)
            d_br = max(0.0, 1.0 - math.hypot(1.0 - nx, 1.0 - ny) * 1.34)
            spec = min(1.0, (d_tl ** 1.65) * 1.15 + (d_br ** 1.85) * 0.88)
            diag = nx * 0.65 + (1.0 - ny) * 0.35
            band = max(0.0, 1.0 - abs(diag - 0.50) * 3.4)
            base_rgb = _lerp_rgb(gunmetal, mercury, band * 0.68)
            rgb = _lerp_rgb(base_rgb, chrome_hi, spec)
            alpha = _clamp_c(72 + spec * 172 + band * 30)
            pix.append((rgb[0], rgb[1], rgb[2], alpha))
    img = Image.new("RGBA", (n, n))
    img.putdata(pix)
    _FRESNEL_CACHE["chrome_mono"] = img
    return img


def _draw_fresnel_rim(
    canvas: Image.Image,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    radius: int,
    *,
    border_w: int = 2,
    meniscus_w: int = 6,
    accent: tuple[int, int, int] | None = None,
    intensity: float = 1.0,
) -> None:
    """Crisp directional 360° Fresnel glass border + soft inner meniscus refraction glow."""
    cw, ch = x1 - x0, y1 - y0
    if cw < 12 or ch < 12:
        return
    r = min(radius, cw // 2, ch // 2)
    fmap = _get_fresnel_map(accent).resize((cw, ch), Image.Resampling.BICUBIC)
    if abs(intensity - 1.0) > 0.02:
        r_ch, g_ch, b_ch, a_ch = fmap.split()
        a_ch = a_ch.point(lambda p: _clamp_c(p * intensity))
        fmap = Image.merge("RGBA", (r_ch, g_ch, b_ch, a_ch))

    outer = _rounded_mask(cw, ch, r)
    # Soft inner meniscus glow ring
    if meniscus_w > border_w and cw > meniscus_w * 2 + 4 and ch > meniscus_w * 2 + 4:
        inner_m = Image.new("L", (cw, ch), 0)
        ImageDraw.Draw(inner_m).rounded_rectangle(
            [meniscus_w, meniscus_w, cw - 1 - meniscus_w, ch - 1 - meniscus_w],
            radius=max(1, r - meniscus_w),
            fill=255,
        )
        m_ring = ImageChops.subtract(outer, inner_m).filter(ImageFilter.GaussianBlur(radius=1.5))
        m_ring = m_ring.point(lambda p: int(p * 0.36))
        m_layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
        m_layer.paste(fmap, (0, 0), m_ring)
        canvas.alpha_composite(m_layer, (x0, y0))

    # Razor-sharp outer directional specular rim
    inner_b = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(inner_b).rounded_rectangle(
        [border_w, border_w, cw - 1 - border_w, ch - 1 - border_w],
        radius=max(1, r - border_w),
        fill=255,
    )
    b_ring = ImageChops.subtract(outer, inner_b)
    b_layer = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    b_layer.paste(fmap, (0, 0), b_ring)
    canvas.alpha_composite(b_layer, (x0, y0))

    # Crisp 1px upper specular glint catching overhead studio light
    span_inset = max(r, 14)
    if cw - span_inset * 2 > 16:
        gd = ImageDraw.Draw(canvas, "RGBA")
        gd.line(
            [(x0 + span_inset, y0 + 2), (x1 - span_inset, y0 + 2)],
            fill=(255, 255, 255, _clamp_c(125 * intensity)),
            width=1,
        )


def _catmull_pts(ctrl: list[tuple[float, float]], steps: int = 10) -> list[tuple[float, float]]:
    """Smooth spline interpolation for silky organic aurora silk ribbons."""
    if len(ctrl) < 3:
        return ctrl
    ext = [ctrl[0]] + ctrl + [ctrl[-1]]
    out: list[tuple[float, float]] = []
    for i in range(1, len(ext) - 2):
        p0, p1, p2, p3 = ext[i - 1], ext[i], ext[i + 1], ext[i + 2]
        for s in range(steps):
            t = s / steps
            t2, t3 = t * t, t * t * t
            x = 0.5 * (
                (2 * p1[0])
                + (-p0[0] + p2[0]) * t
                + (2 * p0[0] - 5 * p1[0] + 4 * p2[0] - p3[0]) * t2
                + (-p0[0] + 3 * p1[0] - 3 * p2[0] + p3[0]) * t3
            )
            y = 0.5 * (
                (2 * p1[1])
                + (-p0[1] + p2[1]) * t
                + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * t2
                + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * t3
            )
            out.append((x, y))
    out.append(ctrl[-1])
    return out


def _make_liquid_bg(
    w: int,
    h: int,
    theme_key: str,
    primary: tuple[int, int, int] = X_BLUE,
    secondary: tuple[int, int, int] = EMERALD,
    tertiary: tuple[int, int, int] = INDIGO,
) -> Image.Image:
    """Pure monochrome obsidian & brushed liquid-chrome/mercury backdrop (zero color tint)."""
    _ = (primary, secondary, tertiary)
    key = ("mono_chrome_v1", w, h, theme_key)
    cached = _BG_CACHE.get(key)
    if cached is not None:
        return cached.copy()

    sw, sh = max(64, w // 4), max(64, h // 4)
    base = _vertical_grad_rgba(sw, sh, (*STUDIO_TOP, 255), (*STUDIO_BOT, 255))

    for fx, fy, frx, fry, rgb, alpha in (
        (0.18, 0.14, 0.44, 0.48, (72, 76, 84), 30),
        (0.84, 0.86, 0.38, 0.42, (52, 56, 64), 24),
    ):
        layer = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer)
        cx, cy = fx * sw, fy * sh
        rx, ry = frx * sw, fry * sh
        ld.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=(*rgb, alpha))
        layer = layer.filter(ImageFilter.GaussianBlur(radius=max(12.0, min(sw, sh) * 0.16)))
        base.alpha_composite(layer)

    # 2 sweeping pure liquid-mercury ribbons (monochrome silver/chrome)
    mercury_ribbons = [
        (
            [(-0.08, 0.68), (0.24, 0.28), (0.56, 0.48), (0.86, 0.18), (1.08, 0.32)],
            (200, 206, 216),
            max(12, int(sh * 0.11)),
            24,
            max(12, int(sh * 0.065)),
        ),
        (
            [(-0.06, 0.22), (0.30, 0.60), (0.64, 0.34), (1.06, 0.72)],
            (176, 182, 192),
            max(10, int(sh * 0.09)),
            18,
            max(11, int(sh * 0.06)),
        ),
    ]
    for ctrl_norm, col, rw, alpha, blur_r in mercury_ribbons:
        pts = _catmull_pts([(px * sw, py * sh) for px, py in ctrl_norm], steps=10)
        rib = Image.new("RGBA", (sw, sh), (0, 0, 0, 0))
        rd = ImageDraw.Draw(rib)
        rd.line(pts, fill=(*col, alpha), width=rw, joint="curve")
        rd.line(pts, fill=(236, 240, 246, _clamp_c(alpha * 0.65)), width=max(2, rw // 6), joint="curve")
        rib = rib.filter(ImageFilter.GaussianBlur(radius=blur_r))
        base.alpha_composite(rib)

    bg = base.resize((w, h), Image.Resampling.BICUBIC)

    # Subtle brushed-titanium horizontal micro-grain
    grain = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grain)
    for y in range(0, h, 4):
        if (y // 4) % 3 == 0:
            gd.line([(0, y), (w, y)], fill=(224, 228, 236, 6), width=1)
        elif (y // 4) % 5 == 0:
            gd.line([(0, y), (w, y)], fill=(0, 0, 0, 8), width=1)
    bg.alpha_composite(grain)

    frame_l = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    ImageDraw.Draw(frame_l).rounded_rectangle([10, 10, w - 11, h - 11], radius=18, outline=(212, 218, 228, 30), width=2)
    bg.alpha_composite(frame_l)

    if len(_BG_CACHE) >= 16:
        _BG_CACHE.pop(next(iter(_BG_CACHE)), None)
    _BG_CACHE[key] = bg
    return bg.copy()


def _draw_liquid_glass_card(
    canvas: Image.Image,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    *,
    radius: int = 16,
    accent: tuple[int, int, int] | None = None,
    tint_alpha: int = 232,
    blur_radius: int = 16,
    refract: bool = False,
    shadow: bool = True,
) -> None:
    """Forged Dark Chrome Plate: pure monochrome carbon-titanium surface with crisp chrome bezel."""
    _ = (refract, accent)
    x0 = max(0, min(canvas.width - 2, int(x0)))
    y0 = max(0, min(canvas.height - 2, int(y0)))
    x1 = max(x0 + 16, min(canvas.width, int(x1)))
    y1 = max(y0 + 16, min(canvas.height, int(y1)))
    cw, ch = x1 - x0, y1 - y0
    r = min(min(radius, 16), cw // 2, ch // 2)

    if shadow:
        _paste_shadow_rect(canvas, x0 + 3, y0 + 10, x1 - 2, y1 + 14, r, alpha=132, blur=18, scale=4)
        _paste_shadow_rect(canvas, x0 + 1, y0 + 3, x1 - 1, y1 + 5, r, alpha=90, blur=6, scale=4)

    bg_crop = canvas.crop((x0, y0, x1, y1)).convert("RGBA")
    bw_s, bh_s = max(8, cw // 4), max(8, ch // 4)
    plate = (
        bg_crop.resize((bw_s, bh_s), Image.Resampling.BILINEAR)
        .filter(ImageFilter.GaussianBlur(radius=max(1.5, blur_radius / 5.0)))
        .resize((cw, ch), Image.Resampling.BICUBIC)
    )

    top_a = max(218, min(238, tint_alpha if tint_alpha >= 200 else 232))
    bot_a = min(248, top_a + 12)
    glaze = _vertical_grad_rgba(cw, ch, (17, 18, 22, top_a), (9, 10, 12, bot_a))
    plate.alpha_composite(glaze)

    # Tight monochrome chrome specular reflection across upper-left edge
    gl_sw, gl_sh = max(8, cw // 4), max(8, ch // 4)
    glare = Image.new("RGBA", (gl_sw, gl_sh), (0, 0, 0, 0))
    ImageDraw.Draw(glare).polygon(
        [(0, 0), (int(gl_sw * 0.56), 0), (0, int(gl_sh * 0.48))],
        fill=(236, 240, 246, 18),
    )
    glare = glare.filter(ImageFilter.GaussianBlur(radius=max(2.5, min(gl_sw, gl_sh) * 0.14)))
    plate.alpha_composite(glare.resize((cw, ch), Image.Resampling.BILINEAR))

    outer_mask = _rounded_mask(cw, ch, r)
    clipped = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    clipped.paste(plate, (0, 0), outer_mask)
    canvas.alpha_composite(clipped, (x0, y0))

    _draw_fresnel_rim(canvas, x0, y0, x1, y1, r, border_w=2, meniscus_w=2, accent=None, intensity=0.90)


def _draw_liquid_recess(
    canvas: Image.Image,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    *,
    radius: int = 12,
    dark_alpha: int = 232,
) -> None:
    """Machined dark obsidian recessed well with inner dark shadow bevel and subtle silver lip."""
    x0 = max(0, min(canvas.width - 2, int(x0)))
    y0 = max(0, min(canvas.height - 2, int(y0)))
    x1 = max(x0 + 8, min(canvas.width, int(x1)))
    y1 = max(y0 + 6, min(canvas.height, int(y1)))
    cw, ch = x1 - x0, y1 - y0
    r = min(min(radius, 14), cw // 2, ch // 2)

    well = _vertical_grad_rgba(cw, ch, (7, 8, 11, max(216, dark_alpha)), (10, 12, 16, max(212, dark_alpha - 4)))
    sh_h = min(14, ch // 3)
    if sh_h >= 4:
        well.alpha_composite(_vertical_grad_rgba(cw, sh_h, (0, 0, 0, 128), (0, 0, 0, 0)), (0, 0))
    mask = _rounded_mask(cw, ch, r)
    clipped = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    clipped.paste(well, (0, 0), mask)
    canvas.alpha_composite(clipped, (x0, y0))

    rim = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    rd = ImageDraw.Draw(rim)
    rd.rounded_rectangle([0, 0, cw - 1, ch - 1], radius=r, outline=(66, 74, 90, 96), width=1)
    if cw > 12 and ch > 10:
        rd.rounded_rectangle([1, 1, cw - 2, ch - 2], radius=max(1, r - 1), outline=(0, 0, 0, 165), width=1)
    if cw > r * 2 + 16:
        rd.line([(r + 6, ch - 1), (cw - r - 6, ch - 1)], fill=(208, 210, 214, 48), width=1)
    canvas.alpha_composite(rim, (x0, y0))


def _draw_liquid_pill(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    accent: tuple[int, int, int],
    *,
    style: str = "frosted",
    height: int = 40,
    pad_x: int = 18,
    radius: int | None = None,
    text_color: tuple[int, int, int] | None = None,
    fixed_w: int = 0,
    shadow: bool = True,
) -> int:
    """Machined monochrome chrome plaque ('frosted' gunmetal or 'jewel' brushed chrome-white / smoked dark)."""
    tw = int(draw.textlength(text, font=font))
    pw = max(fixed_w, tw + pad_x * 2)
    r = min(8, height // 3) if radius is None else min(min(radius, 8), pw // 2, height // 2)
    x_cl = max(0, min(canvas.width - pw, int(x)))
    y_cl = max(0, min(canvas.height - height, int(y)))

    if shadow:
        _paste_shadow_rect(canvas, x_cl + 1, y_cl + 4, x_cl + pw - 1, y_cl + height + 6, r, alpha=110, blur=6, scale=2)

    mask = _rounded_mask(pw, height, r)
    if style == "jewel":
        lum = 0.299 * accent[0] + 0.587 * accent[1] + 0.114 * accent[2]
        if lum >= 175:
            top_c = (244, 246, 250, 252)
            bot_c = (202, 208, 218, 255)
            body = _vertical_grad_rgba(pw, height, top_c, bot_c)
            clipped = Image.new("RGBA", (pw, height), (0, 0, 0, 0))
            clipped.paste(body, (0, 0), mask)
            canvas.alpha_composite(clipped, (x_cl, y_cl))
            pd = ImageDraw.Draw(canvas)
            pd.rounded_rectangle([x_cl, y_cl, x_cl + pw - 1, y_cl + height - 1], radius=r, outline=(255, 255, 255, 190), width=1)
            fg = (6, 7, 9)
        else:
            top_c = (34, 37, 44, 248)
            bot_c = (20, 22, 27, 252)
            body = _vertical_grad_rgba(pw, height, top_c, bot_c)
            clipped = Image.new("RGBA", (pw, height), (0, 0, 0, 0))
            clipped.paste(body, (0, 0), mask)
            canvas.alpha_composite(clipped, (x_cl, y_cl))
            pd = ImageDraw.Draw(canvas)
            pd.rounded_rectangle([x_cl, y_cl, x_cl + pw - 1, y_cl + height - 1], radius=r, outline=(196, 202, 212, 210), width=2)
            fg = (246, 248, 252)
    else:
        body = _vertical_grad_rgba(pw, height, (24, 26, 32, 236), (14, 15, 19, 242))
        clipped = Image.new("RGBA", (pw, height), (0, 0, 0, 0))
        clipped.paste(body, (0, 0), mask)
        canvas.alpha_composite(clipped, (x_cl, y_cl))
        _draw_fresnel_rim(canvas, x_cl, y_cl, x_cl + pw, y_cl + height, r, border_w=1, meniscus_w=1, accent=None, intensity=0.82)
        fg = text_color if text_color is not None else TEXT_HI

    d_now = ImageDraw.Draw(canvas)
    bbox = d_now.textbbox((0, 0), text, font=font)
    th = bbox[3] - bbox[1]
    tx = x_cl + (pw - tw) // 2
    ty = y_cl + (height - th) // 2 - bbox[1]
    d_now.text((tx, ty), text, font=font, fill=(*fg, 255))
    return pw


def _draw_liquid_bar(
    canvas: Image.Image,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    frac: float,
    color: tuple[int, int, int],
    *,
    min_px: int = 12,
    glow: bool = True,
) -> None:
    """Machined dark channel filled with brushed metallic bar and crisp specular edge."""
    _ = glow
    tw, th = x1 - x0, y1 - y0
    if tw < 8 or th < 4:
        return
    r = min(6, th // 2)
    _draw_liquid_recess(canvas, x0, y0, x1, y1, radius=r, dark_alpha=228)
    f = max(0.0, min(1.0, float(frac)))
    if f <= 0.0:
        return
    fw = max(min(tw, max(th, min_px)), int(round(f * tw)))
    mask = _rounded_mask(fw, th, r)
    tube = _vertical_grad_rgba(fw, th, (*_tint_rgb(color, 1.12), 245), (*_tint_rgb(color, 0.72), 255))
    td = ImageDraw.Draw(tube)
    inset = max(2, r // 2)
    if fw > inset * 2 + 4:
        td.line([(inset, 1), (fw - inset, 1)], fill=(255, 255, 255, 110), width=1)
    td.rounded_rectangle([0, 0, fw - 1, th - 1], radius=r, outline=(255, 255, 255, 42), width=1)
    clipped = Image.new("RGBA", (fw, th), (0, 0, 0, 0))
    clipped.paste(tube, (0, 0), mask)
    canvas.alpha_composite(clipped, (x0, y0))


def _draw_liquid_dual_bar(
    canvas: Image.Image,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    left_frac: float,
    left_col: tuple[int, int, int],
    right_col: tuple[int, int, int],
) -> None:
    """Brushed dual metallic ratio bar (jade vs rose-crimson) with crisp silver divider seam."""
    tw, th = x1 - x0, y1 - y0
    if tw < 16 or th < 6:
        return
    r = min(6, th // 2)
    _draw_liquid_recess(canvas, x0, y0, x1, y1, radius=r, dark_alpha=228)
    lf = max(0.0, min(1.0, float(left_frac)))
    split = int(round(lf * tw))
    strip = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    if split > 0:
        l_img = _vertical_grad_rgba(split, th, (*_tint_rgb(left_col, 1.12), 246), (*_tint_rgb(left_col, 0.72), 255))
        strip.paste(l_img, (0, 0))
    if split < tw:
        r_img = _vertical_grad_rgba(tw - split, th, (*_tint_rgb(right_col, 1.10), 246), (*_tint_rgb(right_col, 0.70), 255))
        strip.paste(r_img, (split, 0))
    sd = ImageDraw.Draw(strip)
    if tw > r * 2 + 8:
        sd.line([(r, 1), (tw - r, 1)], fill=(255, 255, 255, 92), width=1)
    if 6 <= split <= tw - 6:
        sd.rectangle([split - 1, 0, split + 1, th], fill=(228, 234, 244, 230))
    mask = _rounded_mask(tw, th, r)
    clipped = Image.new("RGBA", (tw, th), (0, 0, 0, 0))
    clipped.paste(strip, (0, 0), mask)
    canvas.alpha_composite(clipped, (x0, y0))


def _draw_liquid_bead(
    canvas: Image.Image,
    cx: float,
    cy: float,
    r: int,
    halo_rgb: tuple[int, int, int] = EMERALD,
) -> None:
    """Liquid-chrome spherical mercury drop indicator with restrained specular glint."""
    _paste_glow(canvas, cx, cy + r * 0.35, r * 1.2, r * 1.0, (0, 0, 0), alpha=155, blur=6, scale=2)
    d = r * 2
    sph = Image.new("RGBA", (d, d), (0, 0, 0, 0))
    sd = ImageDraw.Draw(sph)
    sd.ellipse([0, 0, d - 1, d - 1], fill=(108, 118, 134, 255))
    sd.ellipse([1, 1, d - 2, d - 2], fill=(*_lerp_rgb(halo_rgb, (218, 226, 238), 0.78), 255))
    sd.ellipse([3, 3, d - 4, d - 4], fill=(238, 242, 248, 250))
    sd.arc([2, 2, d - 3, d - 3], start=20, end=160, fill=(76, 84, 98, 210), width=max(2, r // 4))
    hr = max(2, r // 3)
    sd.ellipse([r - hr - r // 3, r - hr - r // 3, r + hr - r // 3, r + hr - r // 3], fill=(255, 255, 255, 255))
    sd.ellipse([0, 0, d - 1, d - 1], outline=(232, 238, 246, 220), width=1)
    canvas.alpha_composite(sph, (int(cx - r), int(cy - r)))


def _draw_liquid_candle(
    canvas: Image.Image,
    draw: ImageDraw.ImageDraw,
    x0: int,
    top_y: int,
    x1: int,
    bot_y: int,
    cx: int,
    yh: int,
    yl: int,
    color: tuple[int, int, int],
    *,
    wick_w: int = 3,
    is_latest: bool = False,
    is_up: bool = True,
) -> None:
    """Pure monochrome liquid-chrome candlestick: solid brushed-white UP vs dark chrome-outlined DOWN."""
    _ = color
    bw = x1 - x0
    bh = bot_y - top_y
    if bw < 2 or bh < 2:
        return
    rad = min(2, max(1, bw // 12))
    if is_up:
        if is_latest:
            _paste_glow(canvas, cx, (top_y + bot_y) * 0.5, max(18, bw * 1.0), max(24, bh * 0.6), (230, 234, 242), alpha=22, blur=10, scale=2)
        draw.line([(cx, yh), (cx, yl)], fill=(220, 226, 236, 245), width=wick_w)
        mask = _rounded_mask(bw, bh, rad)
        vgrad = _vertical_grad_rgba(bw, bh, (248, 250, 253, 252), (204, 210, 220, 255))
        clipped = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        clipped.paste(vgrad, (0, 0), mask)
        canvas.alpha_composite(clipped, (x0, top_y))
        if bw >= 6:
            draw.line([(x0 + rad, top_y + 1), (x1 - rad - 1, top_y + 1)], fill=(255, 255, 255, 190), width=1)
    else:
        draw.line([(cx, yh), (cx, yl)], fill=(156, 160, 166, 235), width=wick_w)
        mask = _rounded_mask(bw, bh, rad)
        vgrad = _vertical_grad_rgba(bw, bh, (26, 28, 34, 248), (15, 17, 21, 255))
        clipped = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        clipped.paste(vgrad, (0, 0), mask)
        canvas.alpha_composite(clipped, (x0, top_y))
        draw.rounded_rectangle([x0, top_y, x1 - 1, bot_y - 1], radius=rad, outline=(158, 162, 168, 235), width=2)


def _draw_area_and_ema(
    canvas: Image.Image,
    close_pts: list[tuple[int, int]],
    ema_pts: list[tuple[int, int]],
    plot_b: int,
    accent_col: tuple[int, int, int],
) -> None:
    """Ultra-subtle brushed area fade under close curve + inlaid liquid-silver EMA(7) wire."""
    if len(close_pts) >= 2:
        min_x = max(0, min(p[0] for p in close_pts))
        max_x = min(canvas.width, max(p[0] for p in close_pts) + 1)
        min_y = max(0, min(p[1] for p in close_pts))
        bw, bh = max(2, max_x - min_x), max(2, plot_b - min_y)
        mask = Image.new("L", (bw, bh), 0)
        md = ImageDraw.Draw(mask)
        poly = [(p[0] - min_x, p[1] - min_y) for p in close_pts] + [(close_pts[-1][0] - min_x, bh), (close_pts[0][0] - min_x, bh)]
        md.polygon(poly, fill=255)
        grad = _vertical_grad_rgba(bw, bh, (*accent_col, 24), (*accent_col, 0))
        area = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        area.paste(grad, (0, 0), mask)
        canvas.alpha_composite(area, (min_x, min_y))
    if len(ema_pts) >= 2:
        min_x = max(0, min(p[0] for p in ema_pts) - 12)
        min_y = max(0, min(p[1] for p in ema_pts) - 12)
        max_x = min(canvas.width, max(p[0] for p in ema_pts) + 12)
        max_y = min(canvas.height, max(p[1] for p in ema_pts) + 12)
        bw, bh = max(4, max_x - min_x), max(4, max_y - min_y)
        glow_l = Image.new("RGBA", (bw, bh), (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow_l)
        loc = [(p[0] - min_x, p[1] - min_y) for p in ema_pts]
        gd.line(loc, fill=(*EMA_COL, 38), width=7, joint="curve")
        glow_l = glow_l.filter(ImageFilter.GaussianBlur(radius=3))
        canvas.alpha_composite(glow_l, (min_x, min_y))
        ed = ImageDraw.Draw(canvas)
        ed.line(ema_pts, fill=(*EMA_COL, 215), width=3, joint="curve")


def _finalize_ss(img_hi: Image.Image, target_w: int, target_h: int) -> bytes:
    if img_hi.mode == "RGBA":
        base_opaque = Image.new("RGBA", img_hi.size, (*BG, 255))
        img_hi = Image.alpha_composite(base_opaque, img_hi).convert("RGB")
    elif img_hi.mode != "RGB":
        img_hi = img_hi.convert("RGB")
    out = img_hi.resize((target_w, target_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


def _parse_ohlcv_rows(raw_rows: Any) -> list[list[float]]:
    if not isinstance(raw_rows, list):
        return []
    by_ts: dict[float, list[float]] = {}
    for row in reversed(raw_rows):
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            vals = [float(x) for x in row[:6]]
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in vals):
            continue
        ts, o, h, l, c, v = vals
        if o <= 0.0 or h <= 0.0 or l <= 0.0 or c <= 0.0:
            continue
        by_ts[ts] = [ts, o, max(h, o, c), min(l, o, c), c, max(0.0, v)]
    return [by_ts[k] for k in sorted(by_ts.keys())]


_OHLCV_CACHE: dict[str, tuple[float, list[list[float]], str]] = {}
_OHLCV_INFLIGHT: dict[str, asyncio.Task[Any]] = {}

_GECKO_NETWORK_SLUGS = {
    "ethereum": "eth", "eth": "eth",
    "base": "base",
    "bsc": "bsc", "bnb": "bsc",
    "xlayer": "x-layer", "x-layer": "x-layer", "x_layer": "x-layer",
    "ink": "ink",
    "solana": "solana", "sol": "solana",
}
_CHART_NETWORK_LABELS = {
    "solana": "SOL", "sol": "SOL",
    "base": "BASE",
    "ethereum": "ETH", "eth": "ETH",
    "bsc": "BSC", "bnb": "BSC",
    "xlayer": "XLAYER", "x-layer": "XLAYER",
    "ink": "INK",
}
_CHAIN_COLORS = {
    "bsc": (212, 216, 224),
    "bnb": (212, 216, 224),
    "base": (204, 210, 218),
    "ethereum": (196, 202, 212),
    "eth": (196, 202, 212),
    "xlayer": (222, 226, 232),
    "x-layer": (222, 226, 232),
    "ink": (192, 198, 208),
    "solana": (220, 224, 232),
    "sol": (220, 224, 232),
}


def _chain_pill_style(network: str) -> tuple[str, tuple[int, int, int]]:
    k = str(network or "solana").strip().lower()
    return _CHART_NETWORK_LABELS.get(k, k[:4].upper() or "SOL"), _CHAIN_COLORS.get(k, EMERALD)


def _draw_chain_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    network: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    height: int = 44,
    canvas: Image.Image | None = None,
) -> int:
    lbl, col = _chain_pill_style(network)
    tw = int(draw.textlength(lbl, font=font))
    pw = max(int(height * 1.98), tw + int(height * 0.78))
    rad = min(10, height // 3)
    if canvas is not None:
        return _draw_liquid_pill(
            canvas,
            draw,
            x,
            y,
            lbl,
            font,
            col,
            style="frosted",
            height=height,
            radius=rad,
            fixed_w=pw,
            shadow=height >= 36,
        )
    bg_tint = (col[0] // 6 + 14, col[1] // 6 + 18, col[2] // 6 + 26)
    draw.rounded_rectangle([x, y, x + pw, y + height], radius=rad, fill=bg_tint, outline=col, width=2)
    bbox = draw.textbbox((0, 0), lbl, font=font)
    th = bbox[3] - bbox[1]
    draw.text((x + (pw - tw) // 2, y + (height - th) // 2 - bbox[1]), lbl, font=font, fill=col)
    return pw


def _draw_pill_badge(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    *,
    fill: tuple[int, int, int],
    text_color: tuple[int, int, int],
    outline: tuple[int, int, int] | None = None,
    height: int = 42,
    pad_x: int = 20,
    radius: int = 10,
) -> int:
    tw = int(draw.textlength(text, font=font))
    pw = tw + pad_x * 2
    draw.rounded_rectangle(
        [x, y, x + pw, y + height],
        radius=radius,
        fill=fill,
        outline=outline,
        width=2 if outline is not None else 0,
    )
    bbox = draw.textbbox((0, 0), text, font=font)
    th = bbox[3] - bbox[1]
    draw.text((x + pad_x, y + (height - th) // 2 - bbox[1]), text, font=font, fill=text_color)
    return pw


def _draw_accent_card(
    draw: ImageDraw.ImageDraw,
    x0: int,
    y0: int,
    x1: int,
    y1: int,
    accent: tuple[int, int, int],
    *,
    radius: int = 20,
    bar_h: int = 5,
    fill: tuple[int, int, int] = PANEL,
) -> None:
    draw.rounded_rectangle([x0, y0, x1, y1], radius=radius, fill=fill, outline=BORDER, width=2)
    inset = max(radius, 18)
    if (x1 - x0) > inset * 2 + 20:
        draw.rounded_rectangle([x0 + inset, y0 + 2, x1 - inset, y0 + 2 + bar_h], radius=bar_h // 2, fill=accent)


def _compute_ema_series(values: list[float], period: int = 7) -> list[float]:
    if not values or period <= 1:
        return list(values)
    alpha = 2.0 / (period + 1.0)
    out: list[float] = [values[0]]
    for v in values[1:]:
        out.append(alpha * v + (1.0 - alpha) * out[-1])
    return out


def _gecko_network_slug(network: str) -> str:
    return _GECKO_NETWORK_SLUGS.get(str(network or "").strip().lower(), "")


_TF_UNIT_SECONDS: dict[str, float] = {
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
    "d": 86400.0,
    "w": 604800.0,
}
_TF_OVERRIDE_MAP: dict[str, tuple[str, int, str]] = {
    "30s": ("trades_30s", 30, "30s"),
    "1m": ("minute", 1, "1m"),
    "3m": ("minute", 3, "3m"),
    "5m": ("minute", 5, "5m"),
    "15m": ("minute", 15, "15m"),
    "30m": ("minute", 30, "30m"),
    "1h": ("hour", 1, "1h"),
    "4h": ("hour", 4, "4h"),
    "1d": ("day", 1, "1d"),
}


def _tf_to_seconds(tf_label: str) -> float:
    """Parses any '<N><s|m|h|d|w>' timeframe label into seconds (fallback 3600s)."""
    s = str(tf_label or "").strip().lower()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([smhdw])$", s)
    if m:
        val = float(m.group(1))
        unit = m.group(2)
        if val > 0.0 and unit in _TF_UNIT_SECONDS:
            return val * _TF_UNIT_SECONDS[unit]
    return 3600.0


def _format_time_axis_label(ts_val: float, span_sec: float, tf_label: str) -> str:
    """Formats UTC X-axis tick labels cleanly for any timeframe span."""
    dt = datetime.fromtimestamp(ts_val, tz=timezone.utc)
    if 0.0 < span_sec < 1200.0 or (span_sec <= 0.0 and str(tf_label or "").strip().lower() == "30s"):
        return dt.strftime("%H:%M:%S")
    if span_sec <= 28.0 * 3600.0:
        return dt.strftime("%H:%M")
    if span_sec <= 10.0 * 86400.0:
        return dt.strftime("%d %b %H:%M")
    return dt.strftime("%d %b")


def select_adaptive_timeframe(cur_mcap: float, age_min: float = 0.0) -> tuple[str, int, str]:
    """
    Adaptive timeframe selector (memes capped at <= 1h):
    - Ultra-lowcaps (<$80K MC, or <$150K & <45m old): 30s (built from live GeckoTerminal /trades).
    - Lowcaps ($80K-$200K MC): 1m (<90m) or 5m (>=90m).
    - Midcap/large memes (>=$200K MC): 1m (<45m), 5m (45-180m), 15m (3h-24h), or 1h (>=24h).
    - Legacy cur_mcap<=0: age-based fallback.
    """
    mc = float(cur_mcap or 0.0)
    age = float(age_min or 0.0)
    if mc > 0.0:
        if mc < 80_000.0 or (mc < 150_000.0 and 0.0 < age < 45.0):
            return ("trades_30s", 30, "30s")
        if mc < 200_000.0:
            return ("minute", 1, "1m") if (age <= 0.0 or age < 90.0) else ("minute", 5, "5m")
        if 0.0 < age < 45.0:
            return ("minute", 1, "1m")
        if 45.0 <= age < 180.0:
            return ("minute", 5, "5m")
        if age >= 1440.0:
            return ("hour", 1, "1h")
        if mc <= 1_000_000.0:
            return ("minute", 15, "15m")
        return ("minute", 15, "15m")
    if age <= 0.0 or age < 60.0:
        return ("minute", 1, "1m")
    if age < 360.0:
        return ("minute", 5, "5m")
    if age < 1440.0:
        return ("minute", 15, "15m")
    return ("hour", 1, "1h")


def build_30s_candles_from_trades(raw_trades: Any, base_token_address: str = "") -> list[list[float]]:
    """Aggregates free GeckoTerminal /trades swaps into exact 30-second OHLCV candles."""
    if not isinstance(raw_trades, list) or not raw_trades:
        return []
    base_low = str(base_token_address or "").strip().lower()
    parsed: list[tuple[float, int, int, float, float]] = []
    for idx_tr, item in enumerate(raw_trades):
        if not isinstance(item, dict):
            continue
        attrs = item.get("attributes") if isinstance(item.get("attributes"), dict) else item
        if not isinstance(attrs, dict) or attrs.get("is_anomalous") is True:
            continue
        ts_raw = attrs.get("block_timestamp")
        if not isinstance(ts_raw, str) or not ts_raw.strip():
            continue
        try:
            ts_f = datetime.fromisoformat(ts_raw.strip().replace("Z", "+00:00")).timestamp()
        except Exception:
            continue
        if not math.isfinite(ts_f) or ts_f <= 0.0:
            continue
        to_addr = str(attrs.get("to_token_address") or "").strip().lower()
        from_addr = str(attrs.get("from_token_address") or "").strip().lower()
        px_raw: Any = None
        if base_low:
            if to_addr == base_low:
                px_raw = attrs.get("price_to_in_usd")
            elif from_addr == base_low:
                px_raw = attrs.get("price_from_in_usd")
            else:
                continue
        else:
            kind = str(attrs.get("kind") or "").strip().lower()
            px_raw = attrs.get("price_to_in_usd") if kind == "buy" else attrs.get("price_from_in_usd")
        try:
            px = float(px_raw)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(px) or px <= 0.0:
            continue
        try:
            vol = float(attrs.get("volume_in_usd") or 0.0)
        except (TypeError, ValueError):
            vol = 0.0
        if not math.isfinite(vol) or vol < 0.0:
            vol = 0.0
        try:
            blk = int(attrs.get("block_number") or 0)
        except (TypeError, ValueError):
            blk = 0
        parsed.append((ts_f, blk, -idx_tr, px, vol))
    if not parsed:
        return []
    parsed.sort(key=lambda t: (t[0], t[1], t[2]))
    buckets: dict[int, list[float]] = {}
    for ts_f, _blk, _neg_idx, px, vol in parsed:
        bkt = int(ts_f // 30) * 30
        cur = buckets.get(bkt)
        if cur is None:
            buckets[bkt] = [float(bkt), px, px, px, px, vol]
        else:
            if px > cur[2]:
                cur[2] = px
            if px < cur[3]:
                cur[3] = px
            cur[4] = px
            cur[5] += vol
    ordered = [buckets[k] for k in sorted(buckets.keys())][-60:]
    if len(ordered) < 4:
        return []
    closes_o = [c[4] for c in ordered]
    if max(closes_o) <= min(closes_o) * (1.0 + 1e-9):
        return []
    return ordered


async def fetch_elysium_ohlcv(
    client: httpx.AsyncClient,
    pool_address: str,
    age_min: float = 0.0,
    network: str = "solana",
    allow_fallback: bool = False,
    cur_mcap: float = 0.0,
    base_token_address: str = "",
    tf_override: str = "",
) -> tuple[list[list[float]], str]:
    """
    Fetches real OHLCV candles from GeckoTerminal ($0) with adaptive MC/age timeframes:
    - Ultra-lowcaps (<$80K or <$150K & <45m): 30s candles built from live /trades (1m fallback).
    - Midcap memes ($200K-$1M): 15m candles (or 1h when >=24h old).
    - Optional tf_override ('30s','1m','5m','15m','30m','1h','4h','1d') with clean fallback cascade.
    """
    net = _gecko_network_slug(network)
    if not net:
        return [], ""
    if net == "solana":
        pool = pool_address.strip()
        if not _VALID_SOL_POOL_RE.match(pool):
            return [], ""
    else:
        pool = pool_address.strip().lower()
        if not _VALID_EVM_POOL_RE.match(pool):
            return [], ""

    ov_key = str(tf_override or "").strip().lower()
    if ov_key in _TF_OVERRIDE_MAP:
        tf_kind, agg, tf_label = _TF_OVERRIDE_MAP[ov_key]
    else:
        tf_kind, agg, tf_label = select_adaptive_timeframe(cur_mcap, age_min)
    cache_k = f"{net}:{pool}:{tf_kind}:{agg}:{base_token_address.lower()[:10]}"
    now_m = time.monotonic()
    hit = _OHLCV_CACHE.get(cache_k)
    if hit and (now_m - hit[0]) <= 20.0:
        return [list(c) for c in hit[1]], hit[2]

    inflight = _OHLCV_INFLIGHT.get(cache_k)
    if inflight is not None and not inflight.done():
        try:
            c_rows, t_lbl = await asyncio.shield(inflight)
            return [list(c) for c in c_rows], t_lbl
        except Exception:
            return [], ""

    async def _fetch_ohlcv() -> tuple[list[list[float]], str]:
        from web_intel import gt_rate_limit_wait

        eff_tf = tf_label
        candles: list[list[float]] = []

        async def _gt_get(url: str, *, params: dict[str, Any] | None = None, headers: dict[str, str] | None = None, timeout: float = 2.6) -> httpx.Response:
            eff_hdrs = dict(headers or {})
            eff_hdrs.setdefault("Accept", "application/json;version=20230302")
            await gt_rate_limit_wait(1.6)
            resp = await client.get(url, params=params, headers=eff_hdrs, timeout=timeout)
            if resp.status_code == 429:
                await asyncio.sleep(1.2)
                await gt_rate_limit_wait(1.6)
                resp = await client.get(url, params=params, headers=eff_hdrs, timeout=timeout)
            return resp

        base_tok_p = str(base_token_address or "").strip()
        if net != "solana":
            base_tok_p = base_tok_p.lower()

        async def _gt_get_ohlcv(kind: str, agg_v: int, timeout: float = 2.4) -> list[list[float]]:
            url_o = GECKOTERMINAL_OHLCV_URL.format(network=net, pool=pool, timeframe=kind)
            q_params: dict[str, Any] = {"aggregate": agg_v, "limit": 60, "currency": "usd"}
            if base_tok_p:
                q_params["token"] = base_tok_p
            ro = await _gt_get(url_o, params=q_params, timeout=timeout)
            if ro.status_code in (400, 422) and "token" in q_params:
                q_params.pop("token", None)
                ro = await _gt_get(url_o, params=q_params, timeout=timeout)
            if ro.status_code == 200:
                raw_o = (((ro.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                return _parse_ohlcv_rows(raw_o)
            return []

        try:
            cascade: list[tuple[str, int, str]] = [
                ("day", 1, "1d"),
                ("hour", 4, "4h"),
                ("hour", 1, "1h"),
                ("minute", 15, "15m"),
                ("minute", 5, "5m"),
                ("minute", 1, "1m"),
                ("trades_30s", 30, "30s"),
            ]
            if tf_kind == "trades_30s":
                rt = await _gt_get(GECKOTERMINAL_TRADES_URL.format(network=net, pool=pool), timeout=2.6)
                if rt.status_code == 200:
                    raw_tr = (rt.json() or {}).get("data") or []
                    candles = build_30s_candles_from_trades(raw_tr, base_token_address)
                if len(candles) < 6:
                    c_fb = await _gt_get_ohlcv("minute", 1, timeout=2.4)
                    if len(c_fb) >= 4:
                        candles = c_fb
                        eff_tf = "1m"
            else:
                candles = await _gt_get_ohlcv(tf_kind, agg, timeout=2.6)
                if len(candles) < 6:
                    start_idx = next(
                        (idx for idx, (ck, ca_v, _cl) in enumerate(cascade) if ck == tf_kind and ca_v == agg),
                        len(cascade),
                    )
                    allow_steps = cascade[start_idx + 1 :] if (allow_fallback or tf_kind in ("day", "hour") or agg >= 5) else []
                    best_short: tuple[list[list[float]], str] = (candles, eff_tf) if len(candles) >= 4 else ([], "")
                    for fb_k, fb_a, fb_l in allow_steps:
                        if fb_k == "trades_30s":
                            rt_fb = await _gt_get(GECKOTERMINAL_TRADES_URL.format(network=net, pool=pool), timeout=2.4)
                            c2 = build_30s_candles_from_trades((rt_fb.json() or {}).get("data") or [], base_token_address) if rt_fb.status_code == 200 else []
                        else:
                            c2 = await _gt_get_ohlcv(fb_k, fb_a, timeout=2.2)
                        if len(c2) >= 6:
                            candles = c2
                            eff_tf = fb_l
                            break
                        if len(c2) >= 4 and len(c2) > len(best_short[0]):
                            best_short = (c2, fb_l)
                    else:
                        if best_short[0]:
                            candles, eff_tf = best_short
            if len(candles) < 4:
                return [], ""
            out_c = candles[-60:]
            if len(_OHLCV_CACHE) > 250:
                for old_k in list(_OHLCV_CACHE.keys())[:80]:
                    _OHLCV_CACHE.pop(old_k, None)
            _OHLCV_CACHE[cache_k] = (time.monotonic(), out_c, eff_tf)
            return out_c, eff_tf
        except Exception as exc:
            logger.debug("GeckoTerminal OHLCV unavailable for %s: %s", pool[:10], exc)
            return [], ""

    task = asyncio.create_task(_fetch_ohlcv())
    _OHLCV_INFLIGHT[cache_k] = task
    task.add_done_callback(
        lambda t: _OHLCV_INFLIGHT.pop(cache_k, None) if _OHLCV_INFLIGHT.get(cache_k) is t else None
    )
    c_rows, t_lbl = await asyncio.shield(task)
    return [list(c) for c in c_rows], t_lbl


def _rects_overlap(a: tuple[int, int, int, int] | None, b: tuple[int, int, int, int] | None, pad: int = 8) -> bool:
    if a is None or b is None:
        return False
    return not (a[2] + pad < b[0] or b[2] + pad < a[0] or a[3] + pad < b[1] or b[3] + pad < a[1])


def _fmt_age_short(age_min: float | None) -> str:
    if age_min is None or not math.isfinite(age_min) or age_min < 0:
        return ""
    if age_min < 120:
        return f"{int(round(age_min))}m"
    h = age_min / 60.0
    return f"{h:.1f}h" if h < 48 else f"{h / 24.0:.0f}d"


def render_token_chart_png(
    symbol: str,
    tf_label: str,
    candles: list[list[float]],
    cur_mcap: float,
    cur_price: float,
    entry_mcap: float = 0.0,
    tier: str = "",
    pc_h1: float | None = None,
    buys_pct: int | None = None,
    network: str = "solana",
    liq_usd: float = 0.0,
    vol_h1: float = 0.0,
    age_min: float | None = None,
    whale_entry_ts: float = 0.0,
    whale_entry_mcap: float = 0.0,
) -> bytes | None:
    """
    Rick & BasedBot-style Candlestick Chart (1920x960 supersampled -> 960x480 crisp PNG):
    - X Terminal Dark (#000000 canvas, #16181C subtle header, #2F3336 hairlines).
    - Thick filled candle bodies (7-36px wide, NO 14px toothpick cap!), crisp 1.5px wicks, min 4px body height.
    - Continuity stitching for 1-trade O==C candles (within 15%) so bodies fill cleanly.
    - Auto-log Y-axis when span >= 2.8x + outlier-wick clipping so 1 spike never crushes candle bodies!
    - Header shows ONLY $TICKER · CHAIN · TF · MC · Liq · Age (zero 1h% / BUYS% clutter).
    """
    _ = (tier, pc_h1, buys_pct, vol_h1)
    if (
        not candles
        or len(candles) < 4
        or not math.isfinite(cur_mcap)
        or not math.isfinite(cur_price)
        or cur_mcap <= 0.0
        or cur_price <= 0.0
    ):
        return None
    if not math.isfinite(entry_mcap) or entry_mcap < 0.0:
        entry_mcap = 0.0
    if not math.isfinite(whale_entry_ts) or whale_entry_ts < 0.0:
        whale_entry_ts = 0.0
    if not math.isfinite(whale_entry_mcap) or whale_entry_mcap < 0.0:
        whale_entry_mcap = 0.0

    scale = cur_mcap / cur_price
    mc_candles: list[list[float]] = []
    for row in candles:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            ts_raw, o_raw, h_raw, l_raw, c_raw, v_raw = [float(row[i]) for i in range(6)]
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (ts_raw, o_raw, h_raw, l_raw, c_raw, v_raw)):
            continue
        if o_raw <= 0.0 or h_raw <= 0.0 or l_raw <= 0.0 or c_raw <= 0.0:
            continue
        o, h, l, c = o_raw * scale, max(h_raw, o_raw, c_raw) * scale, min(l_raw, o_raw, c_raw) * scale, c_raw * scale
        mc_candles.append([ts_raw, o, h, l, c, max(0.0, v_raw)])
    if len(mc_candles) < 4:
        return None

    last_c_mc = mc_candles[-1][4]
    if last_c_mc <= 0.0 or (cur_mcap / last_c_mc) > 10.0 or (last_c_mc / cur_mcap) > 10.0:
        return None
    if len({round(x[4], 12) for x in mc_candles}) <= 1:
        return None

    # Accurate live close alignment without warping historical candles
    if 0.80 <= (cur_mcap / last_c_mc) <= 1.25:
        ts_l, o_l, h_l, l_l, _c_l, v_l = mc_candles[-1]
        mc_candles[-1] = [ts_l, o_l, max(h_l, cur_mcap), min(l_l, cur_mcap), cur_mcap, v_l]
    elif 0.55 <= (cur_mcap / last_c_mc) <= 1.80:
        step_s = _tf_to_seconds(tf_label)
        mc_candles.append([mc_candles[-1][0] + step_s, last_c_mc, max(last_c_mc, cur_mcap), min(last_c_mc, cur_mcap), cur_mcap, 0.0])
    mc_candles = mc_candles[-60:]

    # Tight continuity stitching (only <=3% flat 1-trade bars) so real price gaps stay accurate
    for i in range(1, len(mc_candles)):
        prev_c = mc_candles[i - 1][4]
        _ts, o, h, l, c, v = mc_candles[i]
        if prev_c > 0.0 and abs(o - c) / max(c, 1e-9) < 0.008:
            if abs(prev_c - o) / max(prev_c, 1e-9) <= 0.03:
                o = prev_c
                h = max(h, o, c)
                l = min(l, o, c)
                mc_candles[i] = [_ts, o, h, l, c, v]

    # 2x supersampled pure monochrome Liquid Chrome canvas (1920x960 -> 960x480)
    W, H = 1920, 960
    is_green_now = (cur_mcap >= entry_mcap) if entry_mcap > 0.0 else (mc_candles[-1][4] >= mc_candles[-1][1])
    trend_col = EMERALD if is_green_now else CRIMSON
    img = _make_liquid_bg(W, H, "chart_mono")

    _draw_liquid_glass_card(img, 36, 26, W - 36, 134, radius=16, accent=None, tint_alpha=232, blur_radius=16)
    _draw_liquid_glass_card(img, 36, 156, W - 36, H - 30, radius=16, accent=None, tint_alpha=236, blur_radius=16)
    draw = ImageDraw.Draw(img)

    f_title = _get_font("bold", 52)
    f_sub = _get_font("reg", 27)
    f_mono_lg = _get_font("mono", 42)
    f_mono = _get_font("mono", 25)
    f_mono_sm = _get_font("mono", 22)
    f_micro = _get_font("bold", 18)

    # Right header: MCAP micro-kicker + tabular MC + jewel liquid delta capsule
    mc_str = _fmt_compact_usd(cur_mcap)
    entry_ratio = (cur_mcap / entry_mcap) if (entry_mcap > 0.0 and abs(cur_mcap - entry_mcap) / entry_mcap >= 0.05) else 0.0
    if entry_ratio >= 1.2:
        delta_txt, delta_acc, delta_fg = f"×{entry_ratio:.1f}", EMERALD, (6, 12, 20)
    elif entry_ratio >= 1.05:
        delta_txt, delta_acc, delta_fg = f"+{int(round((entry_ratio - 1.0) * 100))}%", EMERALD, (6, 12, 20)
    elif 0.0 < entry_ratio <= 0.95:
        delta_txt, delta_acc, delta_fg = f"{int(round((entry_ratio - 1.0) * 100))}%", CRIMSON, (255, 255, 255)
    else:
        delta_txt, delta_acc, delta_fg = "", PANEL, TEXT_MID

    right_edge = W - 70
    d_pill_w = (int(draw.textlength(delta_txt, font=f_mono)) + 38) if delta_txt else 0
    mc_w = int(draw.textlength(mc_str, font=f_mono_lg))
    gap_hdr = 18 if delta_txt else 0
    right_start = right_edge - d_pill_w - gap_hdr - mc_w
    mc_kicker = "MCAP"
    mk_w = int(draw.textlength(mc_kicker, font=f_micro))
    draw.text((right_start + mc_w - mk_w, 34), mc_kicker, font=f_micro, fill=TEXT_DIM)
    draw.text((right_start, 56), mc_str, font=f_mono_lg, fill=TEXT_HI)
    if delta_txt:
        _draw_liquid_pill(
            img,
            draw,
            right_edge - d_pill_w,
            58,
            delta_txt,
            f_mono,
            delta_acc,
            style="jewel",
            height=46,
            pad_x=19,
            text_color=delta_fg,
        )

    # Left header: frosted Liquid Glass CHAIN capsule -> $TICKER -> crisp metadata
    pill_x = 70
    pill_w = _draw_chain_pill(draw, pill_x, 57, network, f_mono_sm, height=44, canvas=img)
    sym_x = pill_x + pill_w + 22
    raw_sym = f"${_clean_symbol_text(str(symbol or 'TOKEN').upper(), 12)}"
    f_sym_t = _get_symbol_font(raw_sym, int(getattr(f_title, "size", 46)), f_title)
    sym_clean = _fit_text_width(draw, raw_sym, f_sym_t, max(200, right_start - sym_x - 24))
    draw = ImageDraw.Draw(img, "RGBA")
    draw.text((sym_x, 48), sym_clean, font=f_sym_t, fill=TEXT_HI)
    sym_w = int(draw.textlength(sym_clean, font=f_sym_t))
    sub_x = sym_x + sym_w + 24
    avail_sub_w = right_start - 28 - sub_x
    if avail_sub_w >= 80:
        bits = [tf_label]
        if liq_usd > 0.0:
            bits.append(f"Liq {_fmt_compact_usd(liq_usd)}")
        age_s = _fmt_age_short(age_min)
        if age_s:
            bits.append(age_s)
        sub_txt = _fit_text_width(draw, "  ·  ".join(bits), f_sub, avail_sub_w)
        draw.text((sub_x, 64), sub_txt, font=f_sub, fill=TEXT_MID)

    # Plot geometry inside recessed dark crystal well so aurora breathes through while candles pop
    plot_l, plot_r = 74, W - 238
    plot_t, plot_b = 198, H - 224
    vol_t, vol_b = H - 196, H - 96
    plot_w = plot_r - plot_l
    plot_h = plot_b - plot_t

    _draw_liquid_recess(img, 58, 178, plot_r + 12, vol_b + 8, radius=12, dark_alpha=234)
    draw = ImageDraw.Draw(img, "RGBA")
    draw.line([(62, vol_t - 12), (plot_r + 8, vol_t - 12)], fill=(204, 208, 214, 48), width=2)
    draw.text((plot_r + 26, vol_t + 2), "VOL", font=f_micro, fill=TEXT_DIM)

    # Outlier-wick protection: anchor Y scale to candle bodies + p5..p95 extremes so 1 spike never crushes bodies
    body_vals: list[float] = []
    for _ts, o, _h, _l, c, _v in mc_candles:
        body_vals.extend((o, c))
    body_vals.sort()
    b_lo = body_vals[0]
    b_hi = body_vals[-1]
    b_span = max(b_hi - b_lo, b_lo * 0.04)
    raw_lo = min(x[3] for x in mc_candles)
    raw_hi = max(x[2] for x in mc_candles)
    wick_lo_cap = max(raw_lo, b_lo - b_span * 1.4, b_lo * 0.55)
    wick_hi_cap = min(raw_hi, b_hi + b_span * 1.4, b_hi * 2.2)
    clipped_hi = raw_hi > wick_hi_cap * 1.005
    clipped_lo = raw_lo < wick_lo_cap * 0.995

    lo_val = wick_lo_cap
    hi_val = wick_hi_cap
    if lo_val * 0.72 <= cur_mcap <= hi_val * 1.35:
        lo_val = min(lo_val, cur_mcap)
        hi_val = max(hi_val, cur_mcap)
    if entry_mcap > 0.0 and lo_val * 0.70 <= entry_mcap <= hi_val * 1.35:
        lo_val = min(lo_val, entry_mcap)
        hi_val = max(hi_val, entry_mcap)

    if hi_val <= lo_val * 1.002:
        hi_val = lo_val * 1.05
        lo_val = lo_val * 0.95

    use_log = (hi_val / max(lo_val, 1e-9)) >= 2.8
    if use_log:
        l_min, l_max = math.log10(max(lo_val, 1e-9)), math.log10(max(hi_val, 1e-9))
        pad_l = (l_max - l_min) * 0.11
        y_min = 10.0 ** (l_min - pad_l)
        y_max = 10.0 ** (l_max + pad_l)

        def y_of(v: float) -> int:
            lv = math.log10(max(v, 1e-9))
            frac = (lv - math.log10(y_min)) / max(math.log10(y_max) - math.log10(y_min), 1e-9)
            return int(plot_b - max(0.0, min(1.0, frac)) * plot_h)
    else:
        pad_y = (hi_val - lo_val) * 0.11
        y_min = max(0.0, lo_val - pad_y)
        y_max = hi_val + pad_y

        def y_of(v: float) -> int:
            frac = (v - y_min) / max(y_max - y_min, 1e-9)
            return int(plot_b - max(0.0, min(1.0, frac)) * plot_h)

    tight_span = ((y_max - y_min) / max(y_max, 1e-9)) < 0.06
    yc = max(plot_t + 22, min(plot_b - 22, y_of(cur_mcap)))

    # Clean right-axis Y ticks ONLY (zero horizontal or vertical gridlines, zero EMA indicator!)
    ticks = _nice_ticks(y_min, y_max, count=5, use_log=use_log)
    for val in ticks:
        yy = y_of(val)
        if yy < plot_t + 10 or yy > plot_b - 10:
            continue
        if abs(yy - yc) >= 48:
            draw.text((plot_r + 26, yy - 13), _fmt_compact_usd(val, high_precision=tight_span), font=f_mono_sm, fill=TEXT_DIM)

    n = len(mc_candles)
    eff_slots = max(n, 10)
    slot_w = plot_w / eff_slots
    start_slot = eff_slots - n
    body_w = max(6, min(72, int(slot_w * 0.68), max(4, int(slot_w * 0.80))))
    if body_w % 2 == 1:
        body_w = max(4, body_w - 1)
    wick_w = 3
    min_body_h = 8

    time_indices = []
    for raw_i in (0, n // 4, n // 2, (3 * n) // 4, n - 1):
        if 0 <= raw_i < n and raw_i not in time_indices:
            time_indices.append(raw_i)

    # Pure monochrome raw price-action candles + volume bars
    max_vol = max((x[5] for x in mc_candles), default=1.0) or 1.0
    for i, (_ts, o, h, l, c, v) in enumerate(mc_candles):
        cx = int(plot_l + (start_slot + i + 0.5) * slot_w)
        is_up = c >= o

        yh = y_of(min(h, y_max))
        yl = y_of(max(l, y_min))
        y_o, y_c = y_of(o), y_of(c)
        top_y, bot_y = min(y_o, y_c), max(y_o, y_c)
        if (bot_y - top_y) < min_body_h:
            mid_y = (top_y + bot_y) // 2
            top_y = max(plot_t, min(plot_b - min_body_h, mid_y - min_body_h // 2))
            bot_y = min(plot_b, top_y + min_body_h)
        x0 = cx - body_w // 2
        x1 = cx + body_w // 2
        _draw_liquid_candle(
            img, draw, x0, top_y, x1, bot_y, cx, yh, yl,
            EMERALD if is_up else CRIMSON, wick_w=wick_w, is_latest=(i == n - 1), is_up=is_up,
        )

        vh = max(6, int((v / max_vol) * (vol_b - vol_t - 6)))
        v_top = vol_b - vh
        v_bot = vol_b - 2
        v_rad = min(2, max(1, body_w // 12))
        if is_up:
            draw.rounded_rectangle([x0, v_top, x1, v_bot], radius=v_rad, fill=(208, 214, 224, 165))
        else:
            draw.rounded_rectangle([x0, v_top, x1, v_bot], radius=v_rad, fill=(70, 76, 86, 170))
            if body_w >= 8:
                draw.line([(x0 + v_rad, v_top + 1), (x1 - v_rad, v_top + 1)], fill=(136, 142, 154, 130), width=1)

    # Draw ALL horizontal dashed lines FIRST so floating pills sit cleanly on top
    if entry_mcap > 0.0 and y_min <= entry_mcap <= y_max:
        ye_d = y_of(entry_mcap)
        if abs(ye_d - yc) >= 6:
            _draw_dashed_hline(draw, plot_l, plot_r, ye_d, (186, 192, 202), dash=12, gap=9, width=2)
    _draw_dashed_hline(draw, plot_l, plot_r, yc, (242, 246, 252), dash=6, gap=7, width=2)

    # ONLY Line 1 pill: Entry monochrome platinum plaque
    entry_rect: tuple[int, int, int, int] | None = None
    if entry_mcap > 0.0:
        if y_min <= entry_mcap <= y_max:
            ye = y_of(entry_mcap)
            lbl = f"ENTRY {_fmt_compact_usd(entry_mcap)}"
            box_top = max(plot_t + 6, min(plot_b - 44, ye - 46))
            epw = _draw_liquid_pill(img, draw, plot_l + 10, box_top, lbl, f_mono_sm, GOLD, style="frosted", height=36, pad_x=16, text_color=TEXT_HI)
            entry_rect = (plot_l + 10, box_top, plot_l + 10 + epw, box_top + 36)
        else:
            arrow = "▼" if entry_mcap < y_min else "▲"
            lbl = f"{arrow} ENTRY {_fmt_compact_usd(entry_mcap)}"
            box_top = (plot_b - 44) if entry_mcap < y_min else (plot_t + 8)
            epw = _draw_liquid_pill(img, draw, plot_l + 10, box_top, lbl, f_mono_sm, GOLD, style="frosted", height=36, pad_x=16, text_color=TEXT_HI)
            entry_rect = (plot_l + 10, box_top, plot_l + 10 + epw, box_top + 36)
        draw = ImageDraw.Draw(img, "RGBA")

    # Crisp monochrome Liquid Chrome ▲ marker on the whale entry candle (pure grayscale)
    whale_rect: tuple[int, int, int, int] | None = None
    if whale_entry_ts > 1_000_000_000 or whale_entry_mcap > 0.0:
        step_s = _tf_to_seconds(tf_label)
        whale_idx: int | None = None
        if whale_entry_ts > 1_000_000_000 and mc_candles[0][0] > 1_000_000_000:
            if (mc_candles[0][0] - step_s) <= whale_entry_ts <= (mc_candles[-1][0] + 2.0 * step_s):
                cand_i = 0
                for idx_c in range(n):
                    if mc_candles[idx_c][0] <= whale_entry_ts:
                        cand_i = idx_c
                    else:
                        break
                whale_idx = cand_i
        if whale_idx is None and whale_entry_mcap > 0.0:
            scan_lo = max(0, n - 16)
            for idx_c in range(n - 1, scan_lo - 1, -1):
                if mc_candles[idx_c][3] * 0.97 <= whale_entry_mcap <= mc_candles[idx_c][2] * 1.03:
                    whale_idx = idx_c
                    break
        if whale_idx is not None:
            cx_w = int(plot_l + (start_slot + whale_idx + 0.5) * slot_w)
            yl_w = y_of(max(mc_candles[whale_idx][3], y_min))
            tri_h = 22
            tri_hw = 13
            tip_y = max(plot_t + 10, min(plot_b - tri_h - 6, yl_w + 10))
            base_y = tip_y + tri_h
            # Subtle drop shadow
            draw.polygon(
                [(cx_w, tip_y + 3), (cx_w - tri_hw, base_y + 3), (cx_w + tri_hw, base_y + 3)],
                fill=(6, 7, 9, 200),
            )
            # Monochrome chrome body + left specular highlight facet
            draw.polygon(
                [(cx_w, tip_y), (cx_w - tri_hw, base_y), (cx_w + tri_hw, base_y)],
                fill=(236, 240, 246, 255),
                outline=(142, 146, 152, 235),
            )
            draw.polygon(
                [(cx_w, tip_y + 2), (cx_w - tri_hw + 3, base_y - 2), (cx_w, base_y - 2)],
                fill=(252, 253, 255, 255),
            )
            whale_rect = (cx_w - tri_hw - 4, tip_y - 4, cx_w + tri_hw + 4, base_y + 4)

    # Floating frosted Liquid Glass HI / LO capsules (collision-free)
    hi_idx = max(range(n), key=lambda idx: mc_candles[idx][2])
    lo_idx = min(range(n), key=lambda idx: mc_candles[idx][3])
    hi_c = mc_candles[hi_idx][2]
    lo_c = mc_candles[lo_idx][3]
    cx_hi = int(plot_l + (start_slot + hi_idx + 0.5) * slot_w)
    y_hi = max(plot_t + 6, min(plot_b - 6, y_of(hi_c)))
    hi_lbl = f"{'▲ ' if clipped_hi else ''}HI {_fmt_compact_usd(hi_c, high_precision=tight_span)}"
    hi_lw = int(draw.textlength(hi_lbl, font=f_mono_sm)) + 28
    if clipped_hi or y_hi < plot_t + 46:
        hi_lx = cx_hi - hi_lw - 14 if (cx_hi - hi_lw - 14 >= plot_l + 8) else min(plot_r - hi_lw - 8, cx_hi + 14)
        hi_ly = max(plot_t + 6, min(plot_b - 40, y_hi + 2))
    else:
        hi_lx = max(plot_l + 8, min(plot_r - hi_lw - 8, cx_hi - hi_lw // 2))
        hi_ly = max(plot_t + 6, y_hi - 42)
    hi_rect = (hi_lx, hi_ly, hi_lx + hi_lw, hi_ly + 34)
    if _rects_overlap(hi_rect, entry_rect) or _rects_overlap(hi_rect, whale_rect):
        for cand_hx in (
            min(plot_r - hi_lw - 10, (entry_rect[2] if entry_rect else plot_l) + 18),
            max(plot_l + 8, cx_hi - hi_lw - 18),
            min(plot_r - hi_lw - 10, cx_hi + 18),
        ):
            cr_h = (cand_hx, hi_ly, cand_hx + hi_lw, hi_ly + 34)
            if not _rects_overlap(cr_h, entry_rect) and not _rects_overlap(cr_h, whale_rect):
                hi_lx = cand_hx
                hi_rect = cr_h
                break
    _draw_liquid_pill(img, draw, hi_lx, hi_ly, hi_lbl, f_mono_sm, (168, 198, 240), style="frosted", height=34, pad_x=14, text_color=TEXT_HI)

    if hi_c > lo_c * 1.008:
        cx_lo = int(plot_l + (start_slot + lo_idx + 0.5) * slot_w)
        y_lo = max(plot_t + 6, min(plot_b - 6, y_of(lo_c)))
        lo_lbl = f"{'▼ ' if clipped_lo else ''}LO {_fmt_compact_usd(lo_c, high_precision=tight_span)}"
        lo_lw = int(draw.textlength(lo_lbl, font=f_mono_sm)) + 28
        lo_lx = max(plot_l + 8, min(plot_r - lo_lw - 8, cx_lo - lo_lw // 2))
        lo_ly = min(plot_b - 38, y_lo + 10)
        lo_rect = (lo_lx, lo_ly, lo_lx + lo_lw, lo_ly + 34)
        if _rects_overlap(lo_rect, entry_rect) or _rects_overlap(lo_rect, hi_rect) or _rects_overlap(lo_rect, whale_rect):
            for cand_lx in (
                min(plot_r - lo_lw - 8, cx_lo + 18),
                max(plot_l + 8, cx_lo - lo_lw - 18),
                max(plot_l + 8, (whale_rect[0] - lo_lw - 12) if whale_rect else plot_l + 8),
                min(plot_r - lo_lw - 8, (whale_rect[2] + 12) if whale_rect else plot_r - lo_lw - 8),
            ):
                cr_l = (cand_lx, lo_ly, cand_lx + lo_lw, lo_ly + 34)
                if not _rects_overlap(cr_l, entry_rect) and not _rects_overlap(cr_l, hi_rect) and not _rects_overlap(cr_l, whale_rect):
                    lo_lx = cand_lx
                    lo_rect = cr_l
                    break
        if not _rects_overlap(lo_rect, entry_rect) and not _rects_overlap(lo_rect, hi_rect) and not _rects_overlap(lo_rect, whale_rect):
            _draw_liquid_pill(img, draw, lo_lx, lo_ly, lo_lbl, f_mono_sm, (132, 156, 196), style="frosted", height=34, pad_x=14, text_color=TEXT_MID)

    # Adaptive UTC time axis across any timeframe (30s..1d)
    draw = ImageDraw.Draw(img)
    wm_txt = "HEX // ORACLE"
    wm_w = int(draw.textlength(wm_txt, font=f_mono_sm))
    wm_x = W - 66 - wm_w
    span_sec = (mc_candles[-1][0] - mc_candles[0][0]) if len(mc_candles) >= 2 else 0.0
    prev_tx_end = -1000
    for idx in time_indices:
        ts_val = mc_candles[idx][0]
        if ts_val <= 1_000_000_000:
            continue
        t_lbl = _format_time_axis_label(ts_val, span_sec, tf_label)
        cx = int(plot_l + (start_slot + idx + 0.5) * slot_w)
        tw = int(draw.textlength(t_lbl, font=f_mono_sm))
        tx = max(plot_l, min(plot_r - tw, cx - tw // 2))
        if tx < prev_tx_end + 36 and len(t_lbl) > 6:
            t_lbl = datetime.fromtimestamp(ts_val, tz=timezone.utc).strftime("%d %b")
            tw = int(draw.textlength(t_lbl, font=f_mono_sm))
            tx = max(plot_l, min(plot_r - tw, cx - tw // 2))
        if tx >= prev_tx_end + 36 and (tx + tw) <= wm_x - 36:
            draw.line([(cx, vol_b + 8), (cx, vol_b + 14)], fill=TEXT_DIM, width=2)
            draw.text((tx, vol_b + 24), t_lbl, font=f_mono_sm, fill=TEXT_DIM)
            prev_tx_end = tx + tw

    # ONLY Line 2 tag: sharp monochrome pointer tag (dashed line already drawn behind pills)
    pill_fg = (6, 7, 9) if is_green_now else (246, 248, 252)
    pill_txt = _fmt_compact_usd(cur_mcap, high_precision=tight_span)
    pill_tip = plot_r + 12
    pill_l, pill_r = plot_r + 28, W - 54
    p_w = pill_r - pill_l
    p_h = 44
    _paste_shadow_rect(img, pill_l, yc - p_h // 2 + 4, pill_r, yc + p_h // 2 + 6, 8, alpha=130, blur=6, scale=2)
    draw = ImageDraw.Draw(img, "RGBA")
    ptr_fill = (242, 246, 252, 252) if is_green_now else (196, 202, 212, 240)
    draw.polygon([(pill_tip, yc), (pill_l + 6, yc - p_h // 2 + 7), (pill_l + 6, yc + p_h // 2 - 7)], fill=ptr_fill)
    pt_fit = _fit_text_width(draw, pill_txt, f_mono_sm, p_w - 22)
    _draw_liquid_pill(
        img,
        draw,
        pill_l,
        yc - p_h // 2,
        pt_fit,
        f_mono_sm,
        trend_col,
        style="jewel",
        height=p_h,
        radius=8,
        text_color=pill_fg,
        fixed_w=p_w,
        shadow=False,
    )

    draw = ImageDraw.Draw(img)
    draw.text((wm_x, vol_b + 24), wm_txt, font=f_mono_sm, fill=TEXT_DIM)

    return _finalize_ss(img, 960, 480)


def render_token_splash_png(*args: Any, **kwargs: Any) -> bytes | None:
    """Retired in v7/v8 (real candlesticks only — returns None)."""
    _ = (args, kwargs)
    return None


def render_digest_card_png(
    date_str: str,
    digest: dict[str, Any],
    fomo_flow_24h: float = 0.0,
    active_whales_24h: int = 0,
    shadow_count: int = 0,
    devs_count: int = 0,
) -> bytes:
    """Liquid Glass Daily Report (1920x1160 -> 960x580 crisp PNG): optical KPI cards + Top-8 calls."""
    _ = (fomo_flow_24h, active_whales_24h, shadow_count, devs_count)
    W, H = 1920, 1160
    img = _make_liquid_bg(W, H, "digest", primary=X_BLUE, secondary=EMERALD, tertiary=INDIGO)
    draw = ImageDraw.Draw(img)

    f_title = _get_font("bold", 50)
    f_sub = _get_font("reg", 27)
    f_kpi_lbl = _get_font("bold", 21)
    f_kpi_val = _get_font("mono", 46)
    f_sym = _get_font("bold", 30)
    f_mono = _get_font("mono", 25)
    f_small = _get_font("reg", 23)

    draw.text((64, 46), "HEX // ORACLE", font=f_title, fill=TEXT_HI)
    bw = int(draw.textlength("HEX // ORACLE", font=f_title))
    draw.text((64 + bw + 28, 58), f"DAILY REPORT  ·  {date_str}", font=f_sub, fill=TEXT_MID)
    f_sum_p = _get_font("bold", 21)
    sum_pw = int(draw.textlength("24H SUMMARY", font=f_sum_p)) + 48
    _draw_liquid_pill(img, draw, W - 64 - sum_pw, 48, "24H SUMMARY", f_sum_p, X_BLUE, style="frosted", height=44, pad_x=24)

    total = int(digest.get("total_tokens") or 0)
    green = int(digest.get("green_count") or 0)
    rugs = int(digest.get("rugs") or 0)
    try:
        avg_peak = float(digest.get("avg_peak_mult") or 0.0)
    except (TypeError, ValueError):
        avg_peak = 0.0
    if not math.isfinite(avg_peak) or avg_peak < 0.0:
        avg_peak = 0.0
    pm_sum = digest.get("pm_summary") if isinstance(digest.get("pm_summary"), dict) else {}
    pm_w, pm_l, pm_o = int(pm_sum.get("wins") or 0), int(pm_sum.get("losses") or 0), int(pm_sum.get("open") or 0)
    pm_val = f"{pm_w}W/{pm_l}L" if (pm_w + pm_l) > 0 else (f"{pm_o} OPEN" if pm_o > 0 else "—")
    pm_col = EMERALD if pm_w > pm_l else (CRIMSON if pm_l > pm_w else TEXT_HI)

    kpis = [
        ("24H CALLS", str(total), TEXT_HI, X_BLUE),
        ("WIN / RUG", f"{green} / {rugs}", EMERALD if green >= rugs else CRIMSON, EMERALD if green >= rugs else CRIMSON),
        ("AVG PEAK", f"×{avg_peak:.1f}" if total else "—", TEXT_HI, GOLD),
        ("POLYMARKET 7D", pm_val, pm_col, pm_col if (pm_w + pm_l) > 0 else INDIGO),
    ]
    kw = (W - 128 - 72) // 4
    for idx, (lbl, val, col, acc) in enumerate(kpis):
        x0 = 64 + idx * (kw + 24)
        _draw_liquid_glass_card(img, x0, 128, x0 + kw, 276, radius=28, accent=acc, tint_alpha=152, blur_radius=24)
        draw = ImageDraw.Draw(img)
        draw.text((x0 + 32, 156), lbl, font=f_kpi_lbl, fill=TEXT_DIM)
        draw.text((x0 + 32, 194), _fit_text_width(draw, val, f_kpi_val, kw - 60), font=f_kpi_val, fill=col)
        if idx == 1 and (green + rugs) > 0:
            _draw_liquid_dual_bar(img, x0 + 32, 250, x0 + kw - 32, 262, green / max(1, green + rugs), EMERALD, CRIMSON)
            draw = ImageDraw.Draw(img)

    # Floating optical Liquid Glass Top 24H Calls slab
    _draw_liquid_glass_card(img, 54, 306, W - 54, H - 84, radius=32, accent=EMERALD, tint_alpha=158, blur_radius=26)
    draw = ImageDraw.Draw(img, "RGBA")
    draw.text((88, 336), "TOP 24H CALLS  ·  PEAK FROM ALERT", font=f_kpi_lbl, fill=TEXT_DIM)
    draw.line([(88, 372), (W - 88, 372)], fill=(216, 220, 226, 42), width=2)
    runners = [
        r for r in (digest.get("top_runners") or [])
        if str(r.get("chain_id") or r.get("chain") or "").lower() not in ("elysium", "ely", "")
    ][:8]

    if runners:
        max_m = max([max(0.0, float(r.get("peak_mult") or 1.0)) for r in runners] + [2.0])
        sqrt_max = math.sqrt(max_m)
        bar_x0, bar_max_w = 500, 620
        for i, item in enumerate(runners):
            yy = 392 + i * 82
            if i % 2 == 1:
                row_bg = Image.new("RGBA", (W - 156, 68), (0, 0, 0, 0))
                ImageDraw.Draw(row_bg).rounded_rectangle([0, 0, W - 157, 67], radius=20, fill=(255, 255, 255, 14), outline=(255, 255, 255, 28), width=1)
                img.alpha_composite(row_bg, (78, yy - 6))
                draw = ImageDraw.Draw(img)
            ch_item = str(item.get("chain_id") or item.get("chain") or "solana").lower()
            pm = max(0.0, float(item.get("peak_mult") or 1.0))
            em = max(0.0, float(item.get("entry_mcap") or 0.0))
            pk = max(0.0, float(item.get("peak_mcap") or 0.0))
            lm = max(0.0, float(item.get("last_mcap") or 0.0))
            is_rug = bool(item.get("is_rug"))
            bar_col = CRIMSON if is_rug else (EMERALD if pm >= 1.5 else X_BLUE)
            pill_fg = (255, 255, 255) if is_rug else (6, 12, 20)
            cpw = _draw_chain_pill(draw, 94, yy + 10, ch_item, _get_font("bold", 19), height=36, canvas=img)
            draw = ImageDraw.Draw(img, "RGBA")
            sym_raw_d = f"${_clean_symbol_text(str(item.get('symbol') or 'TOKEN'), 11)}"
            f_sym_d = _get_symbol_font(sym_raw_d, int(getattr(f_sym, "size", 28)), f_sym)
            sym_x_d = 94 + cpw + 16
            sym = _fit_text_width(draw, sym_raw_d, f_sym_d, max(140, bar_x0 - sym_x_d - 20))
            draw.text((sym_x_d, yy + 11), sym, font=f_sym_d, fill=TEXT_HI)

            frac = math.sqrt(min(pm, max_m)) / max(sqrt_max, 1e-9)
            _draw_liquid_bar(img, bar_x0, yy + 16, bar_x0 + bar_max_w, yy + 38, frac, bar_col, min_px=28)
            draw = ImageDraw.Draw(img)

            m_lbl = f"×{pm:.1f}" + (" RUG" if is_rug else "")
            _draw_liquid_pill(
                img,
                draw,
                bar_x0 + bar_max_w + 26,
                yy + 8,
                m_lbl,
                f_mono,
                bar_col,
                style="jewel",
                height=38,
                pad_x=18,
                text_color=pill_fg,
            )
            draw = ImageDraw.Draw(img)
            target_mc = lm if (is_rug and lm > 0.0) else pk
            mc_lbl = f"{_fmt_compact_usd(em)} → {_fmt_compact_usd(target_mc)}"
            mc_w = int(draw.textlength(mc_lbl, font=f_mono))
            draw.text((W - 94 - mc_w, yy + 14), mc_lbl, font=f_mono, fill=TEXT_MID)
    else:
        _draw_liquid_recess(img, 96, 408, W - 96, 980, radius=24, dark_alpha=150)
        draw = ImageDraw.Draw(img)
        ew = int(draw.textlength("No signals in the last 24h", font=f_sub))
        draw.text(((W - ew) // 2, 676), "No signals in the last 24h", font=f_sub, fill=TEXT_DIM)

    sol_cnt = int(((digest.get("solana") or {}).get("total_tokens")) or 0)
    evm_cnt = int(((digest.get("multichain") or digest.get("multichain_ext") or {}).get("total_tokens")) or 0)
    foot_l = f"SOL {sol_cnt}  ·  EVM {evm_cnt}  ·  ACTIVE CHAINS: SOL · BASE · BSC · ETH · XLAYER · INK"
    draw.text((64, H - 52), foot_l, font=f_small, fill=TEXT_DIM)
    frw = int(draw.textlength("HEX // ORACLE", font=f_mono))
    draw.text((W - 64 - frw, H - 54), "HEX // ORACLE", font=f_mono, fill=TEXT_DIM)

    return _finalize_ss(img, 960, 580)


def _clean_quote_text(text: str, max_len: int = 360) -> str:
    out_chars: list[str] = []
    for ch in _normalize_glyphs(text):
        cp = ord(ch)
        if _is_bidi_or_fmt_cp(cp):
            continue
        if (0x0020 <= cp <= 0x007E) or (0x00A0 <= cp <= 0x052F) or (0x2000 <= cp <= 0x21FF):
            out_chars.append(ch)
        elif ch in ("\n", "\r", "\t"):
            out_chars.append(" ")
    cleaned = " ".join("".join(out_chars).split()).strip()
    if len(cleaned) > max_len:
        cut = cleaned[:max_len].rfind(" ")
        cleaned = cleaned[: cut if cut >= max_len - 80 else max_len].rstrip() + "…"
    return cleaned


def _wrap_text_lines(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: float,
    max_lines: int = 5,
) -> tuple[list[str], bool]:
    words = text.split()
    if not words:
        return ([""], False)
    lines: list[str] = []
    cur = _fit_text_width(draw, words[0], font, max_width)
    overflow = False
    for w in words[1:]:
        cand = cur + " " + w
        if draw.textlength(cand, font=font) <= max_width:
            cur = cand
        else:
            lines.append(cur)
            if len(lines) >= max_lines:
                overflow = True
                break
            cur = _fit_text_width(draw, w, font, max_width)
    if not overflow:
        lines.append(cur)
    if overflow and lines:
        last_clean = lines[-1].rstrip("…").rstrip()
        lines[-1] = _fit_text_width(draw, last_clean + "…", font, max_width)
    return (lines[:max_lines], overflow)


def render_callout_quote_card(
    *,
    symbol: str,
    chain_label: str,
    source_label: str = "",
    quote_text: str = "",
    handle: str = "",
    entry_mcap: float = 0.0,
    cur_mcap: float | None = None,
    buy_usd: float = 0.0,
    liq_usd: float = 0.0,
    rep_score: int = 0,
    avg_mult: float = 0.0,
    calls_count: int = 0,
    is_pinned_vip: bool = False,
    is_flipper: bool = False,
    is_real_quote: bool = True,
    date_label: str = "",
    sparkline_prices: list[float] | None = None,
    zone_badge: str = "",
    conv_tag: str = "",
) -> bytes:
    """Liquid Glass callout quote slab (1920x1080 -> 960x540 crisp PNG)."""
    _ = (source_label, is_pinned_vip, rep_score, sparkline_prices, zone_badge, conv_tag)
    W, H = 1920, 1080
    now_mc = float(cur_mcap if (cur_mcap and cur_mcap > 0) else entry_mcap or 0.0)
    accent = CRIMSON if is_flipper else (EMERALD if now_mc >= entry_mcap else X_BLUE)
    img = _make_liquid_bg(W, H, "quote", primary=X_BLUE, secondary=accent, tertiary=INDIGO)
    _draw_liquid_glass_card(img, 76, 66, W - 76, H - 72, radius=38, accent=accent, tint_alpha=154, blur_radius=26)
    draw = ImageDraw.Draw(img)

    f_hdr = _get_font("mono", 28)
    f_q = _get_font("bold", 48)
    f_h = _get_font("bold", 38)
    f_meta = _get_font("mono", 26)

    sym_clean = _clean_symbol_text(symbol, 16)
    ch_clean = _clean_symbol_text(chain_label, 12).upper()
    h_clean = _clean_symbol_text(str(handle or "wallet").lstrip("@"), 24)
    date_s = date_label or datetime.now(timezone.utc).strftime("%b %d · %H:%M UTC").upper()
    cpw = _draw_chain_pill(draw, 132, 124, ch_clean.lower(), _get_font("bold", 20), height=38, canvas=img)
    draw = ImageDraw.Draw(img, "RGBA")
    dw = int(draw.textlength(date_s, font=f_hdr))
    f_sym_q = _get_symbol_font(f"${sym_clean}", 32, _get_font("bold", 32))
    sym_q_x = 132 + cpw + 18
    sym_q_fit = _fit_text_width(draw, f"${sym_clean}", f_sym_q, max(160, (W - 132 - dw) - sym_q_x - 28))
    draw.text((sym_q_x, 127), sym_q_fit, font=f_sym_q, fill=TEXT_HI)
    draw.text((W - 132 - dw, 130), date_s, font=f_hdr, fill=TEXT_DIM)
    draw.line([(132, 192), (W - 132, 192)], fill=(216, 220, 226, 44), width=2)

    clean_q = _clean_quote_text(re.sub(r"https?://\S+", "", str(quote_text or "")), max_len=520)
    q_txt = f'"{clean_q}"' if (is_real_quote and clean_q) else (clean_q or f"Signal on ${sym_clean}")
    lines, _ = _wrap_text_lines(draw, q_txt, f_q, W - 264, max_lines=7)
    qy = 250
    for ln in lines:
        draw.text((132, qy), ln, font=f_q, fill=TEXT_HI)
        qy += 70

    draw.line([(132, H - 252), (W - 132, H - 252)], fill=(216, 220, 226, 44), width=2)
    mc_lbl = f"{_fmt_compact_usd(entry_mcap)} → {_fmt_compact_usd(now_mc)}" if (entry_mcap > 0 and abs(now_mc - entry_mcap) / max(entry_mcap, 1) >= 0.05) else _fmt_compact_usd(now_mc)
    mc_acc = EMERALD if now_mc >= entry_mcap else CRIMSON
    mc_fg = (6, 12, 20) if now_mc >= entry_mcap else (255, 255, 255)
    mw = int(draw.textlength(mc_lbl, font=f_h)) + 52
    left_max_w = max(200, (W - 132 - mw) - 132 - 32)
    draw.text((132, H - 208), _fit_text_width(draw, f"@{h_clean}", f_h, left_max_w), font=f_h, fill=CRIMSON if is_flipper else TEXT_HI)
    bits = []
    if buy_usd >= 100:
        bits.append(f"IN {_fmt_compact_usd(buy_usd)}")
    if calls_count >= 3 and avg_mult > 0:
        bits.append(f"avg ×{avg_mult:.1f}")
    if liq_usd > 0:
        bits.append(f"Liq {_fmt_compact_usd(liq_usd)}")
    if bits:
        draw.text((132, H - 150), _fit_text_width(draw, "  ·  ".join(bits), f_meta, left_max_w), font=f_meta, fill=TEXT_MID)
    _draw_liquid_pill(img, draw, W - 132 - mw, H - 202, mc_lbl, f_h, mc_acc, style="jewel", height=64, pad_x=26, text_color=mc_fg)

    return _finalize_ss(img, 960, 540)


def render_live_traders_table(
    rows: list[dict[str, Any]],
    tab_title: str,
    total_tracked: int,
    pinned_count: int,
    updated_label: str = "",
    *,
    tab_kind: str = "",
    kpi_mid_label: str = "",
    kpi_mid_value: str = "",
) -> bytes:
    """Liquid Glass LIVE TRADERS board (1920x1160 -> 960x580 crisp PNG) — Proven / Active / Fade."""
    W, H = 1920, 1160
    title_up = _clean_symbol_text(tab_title or "PROVEN", 20).upper()
    kind = str(tab_kind or "").strip().lower()
    if kind not in ("top", "vip", "fade"):
        kind = "fade" if any(x in title_up for x in ("FADE", "FLIP", "TOXIC")) else ("vip" if ("ACTIVE" in title_up or "VIP" in title_up) else "top")
    tab_col = CRIMSON if kind == "fade" else (X_BLUE if kind == "vip" else EMERALD)

    img = _make_liquid_bg(W, H, f"traders_{kind}", primary=X_BLUE, secondary=tab_col, tertiary=INDIGO)
    draw = ImageDraw.Draw(img)

    f_title = _get_font("bold", 50)
    f_sub = _get_font("reg", 27)
    f_kpi_lbl = _get_font("bold", 21)
    f_kpi_val = _get_font("mono", 42)
    f_hdr = _get_font("bold", 22)
    f_row = _get_font("bold", 33)
    f_mono = _get_font("mono", 29)
    f_pill = _get_font("bold", 22)
    f_foot = _get_font("reg", 23)

    draw.text((64, 46), "HEX // ORACLE", font=f_title, fill=TEXT_HI)
    bw = int(draw.textlength("HEX // ORACLE", font=f_title))
    draw.text((64 + bw + 28, 58), "LIVE TRADERS", font=f_sub, fill=TEXT_MID)

    display_tab = {"top": "PROVEN", "vip": "ACTIVE", "fade": "FADE"}.get(kind, title_up)
    pw_tab = max(172, int(draw.textlength(display_tab, font=f_pill)) + 56)
    _draw_liquid_pill(img, draw, W - 64 - pw_tab, 46, display_tab, f_pill, tab_col, style="frosted", height=50, fixed_w=pw_tab)

    upd_s = updated_label or datetime.now(timezone.utc).strftime("%H:%M UTC")
    mid_lbl = (kpi_mid_label or ("FLAGGED" if kind == "fade" else ("ACTIVE" if kind == "vip" else "PROVEN"))).upper()
    mid_val = str(kpi_mid_value if kpi_mid_value != "" else (len(rows or []) if kind != "vip" else max(len(rows or []), int(pinned_count))))
    kw = (W - 128 - 48) // 3
    for idx, (kl, kv, kc, ka) in enumerate([
        ("TRACKED", str(int(total_tracked)), TEXT_HI, X_BLUE),
        (mid_lbl, mid_val, tab_col, tab_col),
        ("UPDATED", upd_s, TEXT_HI, INDIGO),
    ]):
        x0 = 64 + idx * (kw + 24)
        _draw_liquid_glass_card(img, x0, 126, x0 + kw, 244, radius=26, accent=ka, tint_alpha=152, blur_radius=24)
        draw = ImageDraw.Draw(img)
        draw.text((x0 + 32, 150), kl, font=f_kpi_lbl, fill=TEXT_DIM)
        draw.text((x0 + 32, 184), _fit_text_width(draw, kv, f_kpi_val, kw - 60), font=f_kpi_val, fill=kc)

    tx0, ty0, tx1, ty1 = 56, 274, W - 56, H - 80
    _draw_liquid_glass_card(img, tx0, ty0, tx1, ty1, radius=32, accent=tab_col, tint_alpha=158, blur_radius=26)
    draw = ImageDraw.Draw(img, "RGBA")
    c_idx, c_trd, c_m1, c_m2, c_sts = tx0 + 38, tx0 + 114, tx0 + 890, tx0 + 1250, tx1 - 38 - 178
    h1, h2 = ("7D PNL", "BOT AVG") if kind == "vip" else (("2X WR", "RUGS / FLIPS") if kind == "fade" else ("2X WR", "AVG PEAK"))
    draw.text((c_idx, ty0 + 28), "#", font=f_hdr, fill=TEXT_DIM)
    draw.text((c_trd, ty0 + 28), "WALLET", font=f_hdr, fill=TEXT_DIM)
    draw.text((c_m1, ty0 + 28), h1, font=f_hdr, fill=TEXT_DIM)
    draw.text((c_m2, ty0 + 28), h2, font=f_hdr, fill=TEXT_DIM)
    tier_hdr_w = int(draw.textlength("TIER", font=f_hdr))
    draw.text((c_sts + (178 - tier_hdr_w) // 2, ty0 + 28), "TIER", font=f_hdr, fill=TEXT_DIM)
    draw.line([(tx0 + 28, ty0 + 72), (tx1 - 28, ty0 + 72)], fill=(216, 220, 226, 42), width=2)

    shown = list(rows or [])[:8]
    if not shown:
        es = "Building verified track record across active chains"
        ew = int(draw.textlength(es, font=f_sub))
        draw.text(((W - ew) // 2, ty0 + 380), es, font=f_sub, fill=TEXT_DIM)
    else:
        row_h = 86
        y = ty0 + 92
        f_chain = _get_font("bold", 19)
        for i, r in enumerate(shown, 1):
            if i % 2 == 0:
                row_bg = Image.new("RGBA", (tx1 - tx0 - 44, row_h - 10), (0, 0, 0, 0))
                ImageDraw.Draw(row_bg).rounded_rectangle([0, 0, tx1 - tx0 - 45, row_h - 11], radius=20, fill=(255, 255, 255, 14), outline=(255, 255, 255, 28), width=1)
                img.alpha_composite(row_bg, (tx0 + 22, y - 5))
                draw = ImageDraw.Draw(img)
            h_s = _clean_symbol_text(str(r.get("handle") or "trader").lstrip("@"), 26)
            calls_v, w2 = int(r.get("calls") or 0), int(r.get("wins_2x") or 0)
            wr_pct = float(r.get("wr_pct") or 0.0)
            if wr_pct <= 0.0 and calls_v > 0 and w2 > 0:
                wr_pct = w2 * 100.0 / calls_v
            avg_v, rugs_v, flips_v = float(r.get("avg_mult") or 0.0), int(r.get("rugs") or 0), int(r.get("flips") or 0)
            pnl_v = float(r.get("pnl_7d") or r.get("pnl_30d") or 0.0)
            p_chain = str(r.get("primary_chain") or r.get("chain") or "").strip().lower()

            draw.text((c_idx, y + 18), str(i), font=f_mono, fill=TEXT_DIM)
            tx_cur = c_trd
            if p_chain and p_chain not in ("ely", "elysium"):
                cpw = _draw_chain_pill(draw, tx_cur, y + 20, p_chain, f_chain, height=30, canvas=img)
                tx_cur += cpw + 16
                draw = ImageDraw.Draw(img)
            draw.text((tx_cur, y + 16), _fit_text_width(draw, f"@{h_s}", f_row, c_m1 - tx_cur - 28), font=f_row, fill=TEXT_HI)

            if kind == "vip":
                m1_t = (f"{'+' if pnl_v > 0 else '-'}{_fmt_compact_usd(abs(pnl_v))}") if abs(pnl_v) >= 100 else "—"
                m1_c = EMERALD if pnl_v > 0 else (CRIMSON if pnl_v < 0 else TEXT_DIM)
                m2_t = f"×{avg_v:.1f} ({calls_v}c)" if (calls_v >= 1 and avg_v > 0) else (f"{calls_v}c" if calls_v else "watching")
                m2_c = TEXT_HI if avg_v >= 2.0 else TEXT_MID
                st_t, st_c = ("FADE", CRIMSON) if flips_v > 0 else ("ACTIVE", X_BLUE)
            elif kind == "fade":
                m1_t = f"{int(round(wr_pct))}% ({w2}/{calls_v})" if calls_v > 0 else "—"
                m1_c = CRIMSON if wr_pct < 20 else TEXT_MID
                m2_t = f"{flips_v}f · {rugs_v}r" if (flips_v and rugs_v) else (f"{flips_v}f" if flips_v else (f"{rugs_v}r" if rugs_v else "0w"))
                m2_c = CRIMSON
                st_t, st_c = "FADE", CRIMSON
            else:
                m1_t = f"{int(round(wr_pct))}% ({w2}/{calls_v})" if calls_v > 0 else "—"
                m1_c = EMERALD if wr_pct >= 35 else TEXT_HI
                m2_t = f"×{avg_v:.2f}" if avg_v > 0 else "—"
                m2_c = EMERALD if avg_v >= 2.2 else TEXT_HI
                st_t, st_c = "PROVEN", EMERALD
            row_st = str(r.get("status") or "").strip().upper()
            if row_st == "FADE":
                st_t, st_c = "FADE", CRIMSON
            elif row_st == "ACTIVE":
                st_t, st_c = "ACTIVE", X_BLUE
            elif row_st == "PROVEN":
                st_t, st_c = "PROVEN", EMERALD

            m1_y = y + (10 if (kind != "vip" and calls_v > 0) else 18)
            draw.text((c_m1, m1_y), _fit_text_width(draw, m1_t, f_mono, c_m2 - c_m1 - 24), font=f_mono, fill=m1_c)
            if kind != "vip" and calls_v > 0:
                _draw_liquid_bar(img, c_m1, y + 48, c_m1 + 196, y + 60, max(0.0, min(100.0, wr_pct)) / 100.0, m1_c, min_px=12, glow=False)
                draw = ImageDraw.Draw(img, "RGBA")
            draw.text((c_m2, y + 18), _fit_text_width(draw, m2_t, f_mono, c_sts - c_m2 - 24), font=f_mono, fill=m2_c)
            _draw_liquid_pill(img, draw, c_sts, y + 12, st_t, f_pill, st_c, style="frosted", height=46, fixed_w=178)
            draw = ImageDraw.Draw(img)
            y += row_h

    draw.text((64, H - 52), "Performance-Earned Tiers  ·  SOL · BASE · BSC · ETH · XLAYER · INK", font=f_foot, fill=TEXT_DIM)
    frw = int(draw.textlength("HEX // ORACLE", font=f_foot))
    draw.text((W - 64 - frw, H - 52), "HEX // ORACLE", font=f_foot, fill=TEXT_DIM)

    return _finalize_ss(img, 960, 580)


def render_market_pulse_png(
    *,
    slot_label: str,
    regime: dict[str, Any] | None = None,
    chain_vols: dict[str, Any] | None = None,
    hl_coin_bias: dict[str, dict[str, Any]] | None = None,
    hl_liq_magnets: list[dict[str, Any]] | None = None,
    bot_token_signals: list[dict[str, Any]] | None = None,
    bot_pm_signals: list[dict[str, Any]] | None = None,
    velocity_plays: list[dict[str, Any]] | None = None,
    dip_plays: list[dict[str, Any]] | None = None,
    top_carry: dict[str, Any] | None = None,
    top_carries: list[dict[str, Any]] | None = None,
    live_macro: dict[str, Any] | None = None,
    hot_narratives: list[tuple[str, int]] | None = None,
    pm_snapshots_count: int = 0,
    rotation_source: str = "DefiLlama",
) -> bytes:
    """
    Liquid Glass Market Pulse (1920x1200 -> 960x600 crisp PNG):
    - Flowing aurora silk wallpaper (sapphire, royal violet, luminous cyan & regime accent).
    - Floating Liquid Glass macro dock with refractive Fear & Greed crystal bead.
    - 3 floating optical bento glass slabs: Chain Rotation, HL Bias & Liq Bands, Top 24H Calls & Funding.
    """
    _ = (velocity_plays, dip_plays, bot_pm_signals)
    W, H = 1920, 1200
    reg_d = regime if isinstance(regime, dict) else {}
    reg_lbl = str(reg_d.get("label") or "NEUTRAL").upper()[:20]
    reg_key = str(reg_d.get("color_key") or "cyan").lower()
    rc = EMERALD if reg_key == "emerald" else (CRIMSON if reg_key == "crimson" else (GOLD if reg_key == "gold" else X_BLUE))

    img = _make_liquid_bg(W, H, f"pulse_{reg_key}", primary=X_BLUE, secondary=rc, tertiary=INDIGO)
    draw = ImageDraw.Draw(img)

    f_title = _get_font("bold", 48)
    f_sub = _get_font("reg", 26)
    f_sec = _get_font("bold", 21)
    f_lbl = _get_font("bold", 27)
    f_mono = _get_font("mono", 24)
    f_small = _get_font("reg", 23)
    f_badge_sm = _get_font("mono", 20)

    # Header
    draw.text((64, 40), "HEX // ORACLE", font=f_title, fill=TEXT_HI)
    bw = int(draw.textlength("HEX // ORACLE", font=f_title))
    draw.text((64 + bw + 28, 52), f"MARKET PULSE  ·  {slot_label}", font=f_sub, fill=TEXT_MID)
    rw = max(168, int(draw.textlength(reg_lbl, font=f_mono)) + 52)
    _draw_liquid_pill(img, draw, W - 60 - rw, 42, reg_lbl, f_mono, rc, style="frosted", height=48, fixed_w=rw)

    # Floating optical Liquid Glass Macro Ticker Dock
    _draw_liquid_glass_card(img, 52, 108, W - 52, 198, radius=30, accent=rc, tint_alpha=152, blur_radius=24)
    draw = ImageDraw.Draw(img)
    lm = live_macro if isinstance(live_macro, dict) else {}
    majors = lm.get("majors") if isinstance(lm.get("majors"), dict) else {}
    tx = 88
    for coin in ("BTC", "ETH", "SOL"):
        md = majors.get(coin)
        if not isinstance(md, dict) or float(md.get("mark_px") or 0.0) <= 0.0:
            continue
        px = float(md["mark_px"])
        px_s = f"${px:,.0f}" if px >= 1000 else f"${px:,.1f}"
        chg = float(md.get("chg_24h") or 0.0)
        draw.text((tx, 141), coin, font=f_lbl, fill=TEXT_DIM)
        tx += int(draw.textlength(coin, font=f_lbl)) + 12
        draw.text((tx, 143), px_s, font=f_mono, fill=TEXT_HI)
        tx += int(draw.textlength(px_s, font=f_mono)) + 10
        chg_s = f"{chg:+.1f}%"
        c_acc = EMERALD if chg >= 0 else CRIMSON
        bw_c = _draw_liquid_pill(img, draw, tx, 138, chg_s, f_badge_sm, c_acc, style="frosted", height=34, pad_x=13, shadow=False)
        draw = ImageDraw.Draw(img)
        tx += bw_c + 34
    btc_d = float(lm.get("btc_d") or 0.0)
    if btc_d > 0.0 and tx < W - 490:
        bd_s = f"BTC.D {btc_d:.1f}%"
        draw.text((tx, 143), bd_s, font=f_mono, fill=TEXT_MID)
        tx += int(draw.textlength(bd_s, font=f_mono)) + 34
    fng_v = lm.get("fng_value")
    if fng_v is not None:
        fv = max(0, min(100, int(fng_v)))
        fc = EMERALD if fv >= 60 else (CRIMSON if fv <= 35 else GOLD)
        fg_s = f"F&G {fv}"
        fg_w = int(draw.textlength(fg_s, font=f_mono))
        fg_x = W - 88 - fg_w
        draw.text((fg_x, 143), fg_s, font=f_mono, fill=fc)
        gx1 = fg_x - 22
        gx0 = gx1 - 180
        if gx0 > tx + 16:
            gy0, gy1 = 147, 163
            gtw, gth = gx1 - gx0, gy1 - gy0
            _draw_liquid_recess(img, gx0 - 2, gy0 - 2, gx1 + 2, gy1 + 2, radius=gth // 2 + 2, dark_alpha=172)
            tube = Image.new("RGBA", (gtw, gth), (0, 0, 0, 0))
            t_pix = []
            for yy_g in range(gth):
                shade = 1.26 - (yy_g / max(1, gth - 1)) * 0.64
                for xx_g in range(gtw):
                    pos = xx_g / max(1, gtw - 1)
                    base_c = _lerp_rgb((72, 76, 84), (162, 168, 178), pos * 2.0) if pos < 0.5 else _lerp_rgb((162, 168, 178), (240, 244, 250), (pos - 0.5) * 2.0)
                    t_pix.append((*_tint_rgb(base_c, shade), 246))
            tube.putdata(t_pix)
            td = ImageDraw.Draw(tube)
            td.rounded_rectangle([gth // 2, 2, gtw - gth // 2, 5], radius=2, fill=(255, 255, 255, 144))
            t_mask = _rounded_mask(gtw, gth, gth // 2)
            t_clip = Image.new("RGBA", (gtw, gth), (0, 0, 0, 0))
            t_clip.paste(tube, (0, 0), t_mask)
            img.alpha_composite(t_clip, (gx0, gy0))
            dot_x = gx0 + (fv / 100.0) * gtw
            _draw_liquid_bead(img, dot_x, (gy0 + gy1) * 0.5, 13, halo_rgb=fc)
            draw = ImageDraw.Draw(img)
    elif tx == 88:
        draw.text((88, 143), "Live macro syncing from Hyperliquid · CoinGecko · Alternative.me", font=f_small, fill=TEXT_DIM)

    pad, gap = 52, 30
    pw = (W - 2 * pad - gap) // 2
    y1, ph1 = 228, 382
    y2, ph2 = y1 + ph1 + gap, H - 84 - (y1 + ph1 + gap)
    px1, px2 = pad, pad + pw + gap

    # Panel 1 (Top Left): REAL Chain Rotation (DefiLlama 24h DEX vol + ±1d%)
    _draw_liquid_glass_card(img, px1, y1, px1 + pw, y1 + ph1, radius=32, accent=X_BLUE, tint_alpha=154, blur_radius=26)
    draw = ImageDraw.Draw(img)
    draw.text((px1 + 34, y1 + 28), f"CHAIN ROTATION · 24H DEX VOL ({rotation_source.upper()})", font=f_sec, fill=TEXT_DIM)
    raw_cv = chain_vols if isinstance(chain_vols, dict) else {}
    norm_cv: list[tuple[str, float, float | None, bool]] = []
    for cl in ("SOL", "BASE", "BSC", "ETH", "XLAYER", "INK"):
        item = raw_cv.get(cl)
        if isinstance(item, dict):
            v = max(0.0, float(item.get("vol_24h") or 0.0))
            d1 = float(item["change_1d"]) if item.get("change_1d") is not None else None
            ok = bool(item.get("ok", v > 0))
            norm_cv.append((cl, v, d1, ok))
        else:
            v = max(0.0, float(item or 0.0))
            norm_cv.append((cl, v, None, v > 0))
    norm_cv.sort(key=lambda x: x[1], reverse=True)
    tot_v = sum(x[1] for x in norm_cv)
    cc_map = {
        "SOL": (224, 228, 236),
        "BASE": (188, 194, 204),
        "BSC": (204, 210, 220),
        "ETH": (164, 170, 180),
        "XLAYER": (222, 226, 232),
        "INK": (192, 198, 208),
    }
    f_ch_sm = _get_font("bold", 17)
    for i, (cl, cv, d1, ok) in enumerate(norm_cv):
        yy = y1 + 80 + i * 48
        sh = (cv / tot_v) if tot_v > 0 else 0.0
        col = cc_map.get(cl, X_BLUE)
        _draw_chain_pill(draw, px1 + 34, yy, cl.lower(), f_ch_sm, height=30, canvas=img)
        bx0, bmw = px1 + 168, pw - 585
        _draw_liquid_bar(img, bx0, yy + 6, bx0 + bmw, yy + 24, sh if cv > 0 else 0.0, col, min_px=14)
        draw = ImageDraw.Draw(img, "RGBA")
        if ok and tot_v > 0:
            pct_s = "<1%" if (0.0 < sh < 0.005) else f"{int(round(sh * 100)):>2d}%"
            vol_s = f"{pct_s}  {_fmt_compact_usd(cv)}"
            badge_x = px1 + pw - 34
            if d1 is not None and math.isfinite(d1):
                ds = f"{d1:+.0f}%"
                dw_tot = int(draw.textlength(ds, font=f_badge_sm)) + 26
                badge_x = px1 + pw - 34 - dw_tot
                d_acc = EMERALD if d1 >= 0 else CRIMSON
                _draw_liquid_pill(img, draw, badge_x, yy, ds, f_badge_sm, d_acc, style="frosted", height=30, pad_x=13, shadow=False)
                draw = ImageDraw.Draw(img, "RGBA")
            vol_max_w = max(80, badge_x - (bx0 + bmw + 20) - 14)
            draw.text((bx0 + bmw + 20, yy + 3), _fit_text_width(draw, vol_s, f_mono, vol_max_w), font=f_mono, fill=TEXT_HI)
        else:
            draw.text((bx0 + bmw + 20, yy + 3), "N/A", font=f_mono, fill=TEXT_DIM)

    # Panel 2 (Bottom Left): HL Whale Positioning & Frosted Clustered Liq Bands
    _draw_liquid_glass_card(img, px1, y2, px1 + pw, y2 + ph2, radius=32, accent=INDIGO, tint_alpha=154, blur_radius=26)
    draw = ImageDraw.Draw(img)
    draw.text((px1 + 34, y2 + 28), "HL TOP-40 WHALE BIAS & LIQ BANDS", font=f_sec, fill=TEXT_DIM)
    hb = hl_coin_bias if isinstance(hl_coin_bias, dict) else {}
    hy = y2 + 78
    shown_hb = 0
    for coin in ("BTC", "ETH", "SOL"):
        rec = hb.get(coin)
        if not isinstance(rec, dict):
            continue
        lu, su = max(0.0, float(rec.get("long_usd") or 0.0)), max(0.0, float(rec.get("short_usd") or 0.0))
        tot = lu + su
        if tot <= 0:
            continue
        l_pct = lu / tot
        dom_s = f"{int(round(l_pct * 100))}% L" if lu >= su else f"{int(round((1 - l_pct) * 100))}% S"
        draw.text((px1 + 34, hy), f"{coin}", font=f_lbl, fill=TEXT_HI)
        draw.text((px1 + 148, hy + 2), f"{dom_s} · {_fmt_compact_usd(tot)}", font=f_mono, fill=EMERALD if lu >= su else CRIMSON)
        _draw_liquid_dual_bar(img, px1 + 34, hy + 40, px1 + pw - 34, hy + 56, l_pct, EMERALD, CRIMSON)
        draw = ImageDraw.Draw(img)
        hy += 76
        shown_hb += 1
    mags = [m for m in (hl_liq_magnets or []) if isinstance(m, dict)][:2]
    if mags:
        draw = ImageDraw.Draw(img, "RGBA")
        draw.line([(px1 + 34, hy + 6), (px1 + pw - 34, hy + 6)], fill=(216, 220, 226, 42), width=2)
        my = hy + 24
        for m in mags:
            c_m, s_m = str(m.get("coin") or "").upper(), str(m.get("side") or "").upper()
            px_m = float(m.get("liq_px") or 0.0)
            px_sm = _fmt_perp_px(px_m)
            s_acc = CRIMSON if s_m == "SHORT" else EMERALD
            strip_bg = Image.new("RGBA", (pw - 68, 44), (0, 0, 0, 0))
            ImageDraw.Draw(strip_bg).rounded_rectangle([0, 0, pw - 69, 43], radius=22, fill=(*s_acc, 20), outline=(255, 255, 255, 48), width=1)
            img.alpha_composite(strip_bg, (px1 + 34, my - 4))
            draw = ImageDraw.Draw(img, "RGBA")
            dist_lbl = f"{'+' if s_m == 'SHORT' else '-'}{float(m.get('dist_pct') or 0.0):.1f}%"
            dist_w = int(draw.textlength(dist_lbl, font=f_badge_sm)) + 26
            dist_x = px1 + pw - 42 - dist_w
            mag_txt = f"{c_m} {s_m}S  {_fmt_compact_usd(float(m.get('notional') or 0.0))} @ {px_sm}"
            draw.text(
                (px1 + 52, my + 5),
                _fit_text_width(draw, mag_txt, f_mono, max(120, dist_x - (px1 + 52) - 16)),
                font=f_mono,
                fill=_tint_rgb(s_acc, 1.24),
            )
            _draw_liquid_pill(img, draw, dist_x, my + 1, dist_lbl, f_badge_sm, s_acc, style="frosted", height=34, pad_x=13, shadow=False)
            draw = ImageDraw.Draw(img, "RGBA")
            my += 52
    elif shown_hb == 0:
        draw.text((px1 + 34, y2 + 120), "No HL whale snapshot cached yet", font=f_small, fill=TEXT_DIM)

    # Panel 3 (Right Full Height): ALL Top 24H Calls (up to 8) + Top 3 Real Funding Carries
    _draw_liquid_glass_card(img, px2, y1, px2 + pw, y2 + ph2, radius=32, accent=EMERALD, tint_alpha=156, blur_radius=26)
    draw = ImageDraw.Draw(img)
    draw.text((px2 + 34, y1 + 28), "TOP 24H CALLS (ALL VERIFIED)", font=f_sec, fill=TEXT_DIM)
    tok_sigs = [x for x in (bot_token_signals or []) if isinstance(x, dict)][:8]
    cy = y1 + 78
    if tok_sigs:
        max_pm = max([max(1.5, float(x.get("peak_mult") or 1.0)) for x in tok_sigs])
        sqrt_m = math.sqrt(max_pm)
        for i, it in enumerate(tok_sigs, 1):
            sym = _clean_symbol_text(str(it.get("symbol") or ""), 11)
            ch = str(it.get("chain") or "").lower()
            pm = float(it.get("peak_mult") or 0.0)
            if i % 2 == 0:
                row_bg = Image.new("RGBA", (pw - 44, 54), (0, 0, 0, 0))
                ImageDraw.Draw(row_bg).rounded_rectangle([0, 0, pw - 45, 53], radius=18, fill=(255, 255, 255, 15), outline=(255, 255, 255, 28), width=1)
                img.alpha_composite(row_bg, (px2 + 22, cy - 5))
                draw = ImageDraw.Draw(img)
            draw.text((px2 + 36, cy + 8), f"{i}.", font=f_mono, fill=TEXT_DIM)
            cpw = _draw_chain_pill(draw, px2 + 78, cy + 5, ch, f_ch_sm, height=32, canvas=img)
            draw = ImageDraw.Draw(img, "RGBA")
            bx0, bmw = px2 + 414, 248
            sym_x = px2 + 78 + cpw + 14
            f_sym_p3 = _get_symbol_font(f"${sym}", int(getattr(f_lbl, "size", 27)), f_lbl)
            draw.text((sym_x, cy + 5), _fit_text_width(draw, f"${sym}", f_sym_p3, max(120, bx0 - sym_x - 16)), font=f_sym_p3, fill=TEXT_HI)
            pcol = EMERALD if pm >= 2.0 else X_BLUE
            _draw_liquid_bar(img, bx0, cy + 13, bx0 + bmw, cy + 31, math.sqrt(max(0.0, pm)) / sqrt_m, pcol, min_px=16)
            draw = ImageDraw.Draw(img, "RGBA")
            rtxt = f"×{pm:.1f}"
            rw_t = int(draw.textlength(rtxt, font=f_mono)) + 30
            _draw_liquid_pill(img, draw, px2 + pw - 34 - rw_t, cy + 3, rtxt, f_mono, pcol, style="jewel", height=36, pad_x=15, text_color=(6, 12, 20))
            draw = ImageDraw.Draw(img)
            cy += 62
    else:
        draw.text((px2 + 34, y1 + 120), "No >=1.5× verified calls in last 24h", font=f_small, fill=TEXT_DIM)

    # Bottom right: Top 3 Real Funding Carries
    carries = [c for c in (top_carries or []) if isinstance(c, dict) and float(c.get("spread_apr") or 0.0) >= 15.0][:3]
    if not carries and isinstance(top_carry, dict) and float(top_carry.get("spread_apr") or 0.0) >= 15.0:
        carries = [top_carry]
    cry_y = y2 + ph2 - 220
    draw = ImageDraw.Draw(img, "RGBA")
    draw.line([(px2 + 34, cry_y), (px2 + pw - 34, cry_y)], fill=(216, 220, 226, 42), width=2)
    draw.text((px2 + 34, cry_y + 22), "TOP FUNDING CARRIES (NORMALIZED APR)", font=f_sec, fill=TEXT_DIM)
    if carries:
        ry = cry_y + 66
        for c in carries:
            cc = str(c.get("coin") or "").upper()
            apr = float(c.get("spread_apr") or 0.0)
            sv, lv = str(c.get("short_v") or ""), str(c.get("long_v") or "")
            atxt = f"{apr:.0f}% APR"
            aw = int(draw.textlength(atxt, font=f_badge_sm)) + 30
            apr_x = px2 + pw - 34 - aw
            cc_txt = f"${cc}"
            cc_w = int(draw.textlength(cc_txt, font=f_lbl))
            draw.text((px2 + 34, ry), cc_txt, font=f_lbl, fill=TEXT_HI)
            v_x = max(px2 + 180, px2 + 34 + cc_w + 18)
            v_max_w = max(80, apr_x - v_x - 16)
            draw.text((v_x, ry + 3), _fit_text_width(draw, f"S {sv} / L {lv}", f_mono, v_max_w), font=f_mono, fill=TEXT_DIM)
            a_col = EMERALD if apr >= 40 else GOLD
            _draw_liquid_pill(img, draw, apr_x, ry, atxt, f_badge_sm, a_col, style="frosted", height=34, pad_x=15, shadow=False)
            draw = ImageDraw.Draw(img, "RGBA")
            ry += 48
    else:
        draw.text((px2 + 34, cry_y + 80), "No cross-exchange carry >= 15% APR", font=f_small, fill=TEXT_DIM)

    # Footer
    fb = []
    if hot_narratives:
        fb.append("Narratives: " + " · ".join(f"{n} ({cnt})" for n, cnt in hot_narratives[:3]))
    if pm_snapshots_count > 0:
        fb.append(f"PM {int(pm_snapshots_count)} mkts")
    foot_l = "   |   ".join(fb) if fb else "ACTIVE CHAINS: SOL · BASE · BSC · ETH · XLAYER · INK"
    draw.text((64, H - 50), _fit_text_width(draw, foot_l, f_small, W - 360), font=f_small, fill=TEXT_DIM)
    frw = int(draw.textlength("HEX // ORACLE", font=f_mono))
    draw.text((W - 64 - frw, H - 52), "HEX // ORACLE", font=f_mono, fill=TEXT_DIM)

    return _finalize_ss(img, 960, 600)


def _fmt_perp_px(v: float) -> str:
    if not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0.0:
        return "$0"
    if v >= 1000.0:
        return f"${v:,.0f}"
    if v >= 10.0:
        return f"${v:.2f}"
    if v >= 1.0:
        return f"${v:.3f}"
    if v >= 0.01:
        return f"${v:.4f}"
    return f"${v:.6f}"


def _clean_mono_label(text: str, max_len: int = 80) -> str:
    """Strips emojis/non-BMP glyphs that render as □ while keeping ASCII, ±, ¢, ×, ·, —, …, →, ▲, ▼."""
    out_chars: list[str] = []
    for ch in _normalize_glyphs(text):
        cp = ord(ch)
        if _is_bidi_or_fmt_cp(cp):
            continue
        if (
            (0x0020 <= cp <= 0x007E)
            or cp in (0x00A2, 0x00B1, 0x00B7, 0x00D7, 0x2013, 0x2014, 0x2018, 0x2019, 0x201C, 0x201D, 0x2026, 0x2192, 0x25B2, 0x25BC)
            or (0x0400 <= cp <= 0x04FF)
        ):
            out_chars.append(ch)
        elif ch in ("\n", "\r", "\t"):
            out_chars.append(" ")
    cleaned = " ".join("".join(out_chars).split()).strip()
    if len(cleaned) > max_len:
        cut = cleaned[:max_len].rfind(" ")
        cleaned = cleaned[: cut if cut >= max_len - 18 else max_len].rstrip() + "…"
    return cleaned


def render_hl_perp_card_png(
    coin: str,
    side: str,
    candles: list[list[float]],
    *,
    entry_px: float,
    cur_px: float = 0.0,
    liq_px: float = 0.0,
    tp_px: float = 0.0,
    sl_px: float = 0.0,
    notional_usd: float = 0.0,
    leverage: int = 1,
    equity_pct: float = 0.0,
    badge: str = "WHALE OPEN",
    funding_apr: float | None = None,
    oi_pct: float | None = None,
    bias_text: str = "",
    liq_magnet_px: float = 0.0,
    tf_label: str = "15m",
) -> bytes | None:
    """Pure monochrome Liquid Chrome Hyperliquid perp chart (1920x960 -> 960x480 PNG)."""
    if (
        not candles
        or len(candles) < 4
        or not isinstance(entry_px, (int, float))
        or not math.isfinite(entry_px)
        or entry_px <= 0.0
    ):
        return None

    parsed: list[list[float]] = []
    for row in candles:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            ts_r, o_r, h_r, l_r, c_r, v_r = [float(row[i]) for i in range(6)]
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (ts_r, o_r, h_r, l_r, c_r, v_r)):
            continue
        if o_r <= 0.0 or h_r <= 0.0 or l_r <= 0.0 or c_r <= 0.0:
            continue
        parsed.append([ts_r, o_r, max(h_r, o_r, c_r), min(l_r, o_r, c_r), c_r, max(0.0, v_r)])
    if len(parsed) < 4:
        return None
    parsed = parsed[-60:]

    cur_v = float(cur_px) if (isinstance(cur_px, (int, float)) and math.isfinite(cur_px) and cur_px > 0.0) else parsed[-1][4]
    tf_clean = _clean_mono_label(str(tf_label or "1h"), 10) or "1h"
    last_c_hl = parsed[-1][4]
    if last_c_hl > 0.0 and cur_v > 0.0:
        hl_ratio = cur_v / last_c_hl
        if 0.85 <= hl_ratio <= 1.18:
            ts_l, o_l, h_l, l_l, _c_l, v_l = parsed[-1]
            parsed[-1] = [ts_l, o_l, max(h_l, cur_v), min(l_l, cur_v), cur_v, v_l]
        elif 0.60 <= hl_ratio <= 1.65:
            parsed.append([parsed[-1][0] + _tf_to_seconds(tf_clean), last_c_hl, max(last_c_hl, cur_v), min(last_c_hl, cur_v), cur_v, 0.0])
    parsed = parsed[-60:]

    entry_v = float(entry_px)
    liq_v = float(liq_px) if (isinstance(liq_px, (int, float)) and math.isfinite(liq_px) and liq_px > 0.0) else 0.0
    tp_v = float(tp_px) if (isinstance(tp_px, (int, float)) and math.isfinite(tp_px) and tp_px > 0.0) else 0.0
    sl_v = float(sl_px) if (isinstance(sl_px, (int, float)) and math.isfinite(sl_px) and sl_px > 0.0) else 0.0
    mag_v = float(liq_magnet_px) if (isinstance(liq_magnet_px, (int, float)) and math.isfinite(liq_magnet_px) and liq_magnet_px > 0.0) else 0.0
    notional_v = float(notional_usd) if (isinstance(notional_usd, (int, float)) and math.isfinite(notional_usd) and notional_usd > 0.0) else 0.0
    eq_v = float(equity_pct) if (isinstance(equity_pct, (int, float)) and math.isfinite(equity_pct) and equity_pct > 0.0) else 0.0

    is_long = not str(side or "").strip().upper().startswith("S")
    side_up = "LONG" if is_long else "SHORT"
    try:
        lev_i = max(1, int(leverage or 1))
    except (TypeError, ValueError):
        lev_i = 1
    raw_coin_s = str(coin or "PERP").strip()
    is_hip3_stock = ":" in raw_coin_s
    if is_hip3_stock:
        _dex_p, sym_p = raw_coin_s.split(":", 1)
        coin_clean = _clean_symbol_text(sym_p.upper(), 12)
        hl_pill_txt = "HL · STOCK"
    else:
        coin_clean = _clean_symbol_text(raw_coin_s.upper(), 12)
        hl_pill_txt = "HL"
    badge_clean = _clean_mono_label(str(badge or "WHALE OPEN").upper(), 24)

    W, H = 1920, 960
    img = _make_liquid_bg(W, H, "chart_mono")
    _draw_liquid_glass_card(img, 36, 26, W - 36, 134, radius=16, accent=None, tint_alpha=232, blur_radius=16)
    _draw_liquid_glass_card(img, 36, 156, W - 36, H - 30, radius=16, accent=None, tint_alpha=236, blur_radius=16)
    draw = ImageDraw.Draw(img)

    f_title = _get_font("bold", 50)
    f_mono_lg = _get_font("mono", 42)
    f_mono = _get_font("mono", 24)
    f_mono_sm = _get_font("mono", 21)
    f_badge = _get_font("bold", 20)
    f_micro = _get_font("bold", 18)

    # Header right: POS SIZE / TOTAL SIZE micro-kicker + notional USD + optional ~XX% EQ pill
    right_edge = W - 70
    right_start = right_edge
    eq_txt = f"~{int(round(eq_v))}% EQ" if eq_v >= 10.0 else ""
    eq_pw = (int(draw.textlength(eq_txt, font=f_mono_sm)) + 32) if eq_txt else 0
    if eq_pw:
        right_start -= eq_pw
        _draw_liquid_pill(
            img, draw, right_start, 60, eq_txt, f_mono_sm, (186, 190, 196),
            style="frosted", height=42, pad_x=16, text_color=TEXT_HI,
        )
        draw = ImageDraw.Draw(img)
    if notional_v > 0.0:
        not_txt = _fmt_compact_usd(notional_v)
        not_w = int(draw.textlength(not_txt, font=f_mono_lg))
        gap_r = 18 if eq_pw else 0
        right_start = right_start - gap_r - not_w
        size_kicker = "TOTAL SIZE" if any(k in badge_clean for k in ("CLUSTER", "SYNC")) else "POS SIZE"
        sk_w = int(draw.textlength(size_kicker, font=f_micro))
        draw.text((right_start + not_w - sk_w, 34), size_kicker, font=f_micro, fill=TEXT_DIM)
        draw.text((right_start, 56), not_txt, font=f_mono_lg, fill=TEXT_HI)

    # Header left: frosted HL / HL · STOCK capsule + $COIN + monochrome side capsule + badge · TF
    px = 70
    hl_w = _draw_liquid_pill(
        img, draw, px, 57, hl_pill_txt, f_mono_sm, (196, 200, 206),
        style="frosted", height=44, pad_x=18, text_color=TEXT_HI,
    )
    draw = ImageDraw.Draw(img)
    sym_x = px + hl_w + 20
    sym_txt = _fit_text_width(draw, f"${coin_clean}", f_title, max(180, right_start - sym_x - 240))
    draw.text((sym_x, 49), sym_txt, font=f_title, fill=TEXT_HI)
    sym_w = int(draw.textlength(sym_txt, font=f_title))

    side_x = sym_x + sym_w + 22
    side_txt = f"{side_up} {lev_i}x"
    side_acc = (238, 240, 244) if is_long else (66, 70, 76)
    side_w = _draw_liquid_pill(
        img, draw, side_x, 58, side_txt, f_mono_sm, side_acc,
        style="jewel", height=42, pad_x=18,
    )
    draw = ImageDraw.Draw(img)

    badge_x = side_x + side_w + 20
    avail_badge = right_start - 24 - badge_x
    hdr_meta = f"{badge_clean}  ·  {tf_clean.upper()}" if badge_clean else tf_clean.upper()
    if avail_badge >= 80:
        b_fit = _fit_text_width(draw, hdr_meta, f_badge, avail_badge)
        draw.text((badge_x, 67), b_fit, font=f_badge, fill=TEXT_MID)

    # Main recessed plot & volume well (space reserved below for UTC X-axis + footer hairline)
    plot_l, plot_r = 74, W - 238
    plot_t, plot_b = 194, H - 246
    vol_t, vol_b = H - 218, H - 130
    plot_w = plot_r - plot_l
    plot_h = plot_b - plot_t

    _draw_liquid_recess(img, 58, 178, plot_r + 12, vol_b + 8, radius=12, dark_alpha=234)
    draw = ImageDraw.Draw(img, "RGBA")
    draw.line([(62, vol_t - 12), (plot_r + 8, vol_t - 12)], fill=(48, 52, 58, 255), width=2)
    draw.text((plot_r + 26, vol_t + 2), "VOL", font=f_micro, fill=TEXT_DIM)

    # Outlier-wick protection + auto-log Y scale when span >= 2.8x
    body_vals_hl: list[float] = []
    for _ts, o, _h, _l, c, _v in parsed:
        body_vals_hl.extend((o, c))
    body_vals_hl.sort()
    b_lo = body_vals_hl[0]
    b_hi = body_vals_hl[-1]
    b_span = max(b_hi - b_lo, b_lo * 0.03)
    raw_lo = min(x[3] for x in parsed)
    raw_hi = max(x[2] for x in parsed)
    c_lo = max(raw_lo, b_lo - b_span * 1.4, b_lo * 0.55)
    c_hi = min(raw_hi, b_hi + b_span * 1.4, b_hi * 2.2)
    c_span = max(c_hi - c_lo, c_lo * 0.03)
    band_lo = c_lo - c_span * 1.25
    band_hi = c_hi + c_span * 1.25
    lo_val = min(c_lo, cur_v) if (band_lo <= cur_v <= band_hi) else c_lo
    hi_val = max(c_hi, cur_v) if (band_lo <= cur_v <= band_hi) else c_hi
    for opt_px in (entry_v, liq_v, tp_v, sl_v, mag_v):
        if opt_px > 0.0 and band_lo <= opt_px <= band_hi:
            lo_val = min(lo_val, opt_px)
            hi_val = max(hi_val, opt_px)

    if hi_val <= lo_val * 1.001:
        lo_val *= 0.99
        hi_val *= 1.01
    use_log = (hi_val / max(lo_val, 1e-9)) >= 2.8
    if use_log:
        l_min, l_max = math.log10(max(lo_val, 1e-9)), math.log10(max(hi_val, 1e-9))
        pad_l = (l_max - l_min) * 0.12
        y_min = 10.0 ** (l_min - pad_l)
        y_max = 10.0 ** (l_max + pad_l)

        def y_of(v: float) -> int:
            lv = math.log10(max(v, 1e-9))
            frac = (lv - math.log10(y_min)) / max(math.log10(y_max) - math.log10(y_min), 1e-9)
            return int(round(plot_b - max(0.0, min(1.0, frac)) * plot_h))
    else:
        pad_y = (hi_val - lo_val) * 0.12
        y_min = max(1e-9, lo_val - pad_y)
        y_max = hi_val + pad_y

        def y_of(v: float) -> int:
            frac = (v - y_min) / max(y_max - y_min, 1e-9)
            return int(round(plot_b - max(0.0, min(1.0, frac)) * plot_h))

    yc = max(plot_t + 22, min(plot_b - 22, y_of(cur_v)))

    # Right-axis ticks (pure monochrome)
    for val in _nice_ticks(y_min, y_max, count=5, use_log=use_log):
        yy = y_of(val)
        if plot_t + 10 <= yy <= plot_b - 10 and abs(yy - yc) >= 48:
            draw.text((plot_r + 26, yy - 12), _fmt_perp_px(val), font=f_mono_sm, fill=TEXT_DIM)

    # Candles + volume bars (dynamic width for 12..60 candles)
    n = len(parsed)
    eff_slots = max(n, 10)
    slot_w = plot_w / eff_slots
    start_slot = eff_slots - n
    body_w = max(6, min(72, int(slot_w * 0.68), max(4, int(slot_w * 0.80))))
    if body_w % 2 == 1:
        body_w = max(4, body_w - 1)
    max_vol = max((x[5] for x in parsed), default=1.0) or 1.0

    for i, (_ts, o, h, l, c, v) in enumerate(parsed):
        cx = int(plot_l + (start_slot + i + 0.5) * slot_w)
        is_up = c >= o
        yh = y_of(min(h, y_max))
        yl = y_of(max(l, y_min))
        y_o, y_c = y_of(o), y_of(c)
        top_y, bot_y = min(y_o, y_c), max(y_o, y_c)
        if (bot_y - top_y) < 8:
            mid_y = (top_y + bot_y) // 2
            top_y = max(plot_t, min(plot_b - 8, mid_y - 4))
            bot_y = min(plot_b, top_y + 8)
        x0 = cx - body_w // 2
        x1 = cx + body_w // 2
        _draw_liquid_candle(
            img, draw, x0, top_y, x1, bot_y, cx, yh, yl,
            (236, 240, 244) if is_up else (148, 152, 158),
            wick_w=3, is_latest=(i == n - 1), is_up=is_up,
        )
        vh = max(6, int((v / max_vol) * (vol_b - vol_t - 6)))
        v_top = vol_b - vh
        v_bot = vol_b - 2
        v_rad = min(2, max(1, body_w // 12))
        if is_up:
            draw.rounded_rectangle([x0, v_top, x1, v_bot], radius=v_rad, fill=(208, 212, 218, 165))
        else:
            draw.rounded_rectangle([x0, v_top, x1, v_bot], radius=v_rad, fill=(72, 76, 82, 170))
            if body_w >= 8:
                draw.line([(x0 + v_rad, v_top + 1), (x1 - v_rad, v_top + 1)], fill=(138, 142, 148, 130), width=1)

    draw = ImageDraw.Draw(img, "RGBA")
    placed_rects: list[tuple[int, int, int, int]] = []

    def _pct_lbl(target_v: float, *, signed_pnl: bool = False) -> str:
        pct = (target_v - entry_v) / entry_v * 100.0
        if signed_pnl and not is_long:
            pct = -pct
        return f"{pct:+.0f}%" if abs(pct) >= 1.0 else f"{pct:+.1f}%"

    def _place_level_pill(
        lbl: str,
        x_pref: int,
        y_pref: int,
        accent: tuple[int, int, int],
        *,
        style: str = "frosted",
        text_color: tuple[int, int, int] = TEXT_HI,
        align_right: bool = False,
        force: bool = False,
    ) -> bool:
        nonlocal draw
        ph = 34
        pw = int(draw.textlength(lbl, font=f_mono_sm)) + 28
        px_p = (x_pref - pw) if align_right else x_pref
        px_p = max(plot_l + 8, min(plot_r - pw - 8, px_p))
        chosen_xy: tuple[int, int] | None = None
        cand_xs = [px_p]
        if not align_right:
            cand_xs.extend([min(plot_r - pw - 8, px_p + 180), plot_r - pw - 10])
        else:
            cand_xs.extend([max(plot_l + 8, px_p - 180), plot_l + 10])
        for cx_c in cand_xs:
            cy_0 = max(plot_t + 6, min(plot_b - ph - 6, y_pref))
            cr_0 = (cx_c, cy_0, cx_c + pw, cy_0 + ph)
            if not any(_rects_overlap(cr_0, ex, pad=6) for ex in placed_rects):
                chosen_xy = (cx_c, cy_0)
                break
        if chosen_xy is None:
            for dy in (-40, 40, -80, 80, -120, 120):
                cand_y = max(plot_t + 6, min(plot_b - ph - 6, y_pref + dy))
                cand_r = (px_p, cand_y, px_p + pw, cand_y + ph)
                if not any(_rects_overlap(cand_r, ex, pad=6) for ex in placed_rects):
                    chosen_xy = (px_p, cand_y)
                    break
        if chosen_xy is None:
            if not force:
                return False
            chosen_xy = (px_p, max(plot_t + 6, min(plot_b - ph - 6, y_pref)))
        real_w = _draw_liquid_pill(
            img, draw, chosen_xy[0], chosen_xy[1], lbl, f_mono_sm, accent,
            style=style, height=ph, pad_x=14, text_color=text_color,
        )
        draw = ImageDraw.Draw(img, "RGBA")
        placed_rects.append((chosen_xy[0], chosen_xy[1], chosen_xy[0] + real_w, chosen_xy[1] + ph))
        return True

    # Latest candle ▲ (LONG) or ▼ (SHORT) chrome marker
    cx_last = int(plot_l + (start_slot + n - 0.5) * slot_w)
    tri_h, tri_hw = 22, 13
    if is_long:
        yl_last = y_of(max(parsed[-1][3], y_min))
        tip_y = max(plot_t + 10, min(plot_b - tri_h - 6, yl_last + 10))
        base_y = tip_y + tri_h
        draw.polygon([(cx_last, tip_y + 3), (cx_last - tri_hw, base_y + 3), (cx_last + tri_hw, base_y + 3)], fill=(8, 9, 11, 200))
        draw.polygon([(cx_last, tip_y), (cx_last - tri_hw, base_y), (cx_last + tri_hw, base_y)], fill=(236, 238, 242, 255), outline=(140, 144, 150, 235))
        draw.polygon([(cx_last, tip_y + 2), (cx_last - tri_hw + 3, base_y - 2), (cx_last, base_y - 2)], fill=(252, 253, 254, 255))
        placed_rects.append((cx_last - tri_hw - 4, tip_y - 4, cx_last + tri_hw + 4, base_y + 4))
    else:
        yh_last = y_of(min(parsed[-1][2], y_max))
        tip_y = max(plot_t + tri_h + 6, min(plot_b - 10, yh_last - 10))
        base_y = tip_y - tri_h
        draw.polygon([(cx_last, tip_y + 3), (cx_last - tri_hw, base_y + 3), (cx_last + tri_hw, base_y + 3)], fill=(8, 9, 11, 200))
        draw.polygon([(cx_last, tip_y), (cx_last - tri_hw, base_y), (cx_last + tri_hw, base_y)], fill=(214, 218, 224, 255), outline=(120, 124, 130, 235))
        draw.polygon([(cx_last, tip_y - 2), (cx_last - tri_hw + 3, base_y + 2), (cx_last, base_y + 2)], fill=(246, 248, 250, 255))
        placed_rects.append((cx_last - tri_hw - 4, base_y - 4, cx_last + tri_hw + 4, tip_y + 4))

    # Draw ALL horizontal dashed lines FIRST so level plaques sit cleanly on top
    ye = y_of(entry_v)
    entry_in_range = y_min <= entry_v <= y_max
    if entry_in_range and abs(ye - yc) >= 6:
        _draw_dashed_hline(draw, plot_l, plot_r, ye, (206, 210, 216), dash=12, gap=9, width=2)
    if liq_v > 0.0 and y_min <= liq_v <= y_max:
        _draw_dashed_hline(draw, plot_l, plot_r, y_of(liq_v), (140, 144, 150), dash=8, gap=6, width=2)
    if tp_v > 0.0 and y_min <= tp_v <= y_max:
        _draw_dashed_hline(draw, plot_l, plot_r, y_of(tp_v), (226, 230, 234), dash=10, gap=8, width=2)
    if sl_v > 0.0 and y_min <= sl_v <= y_max:
        _draw_dashed_hline(draw, plot_l, plot_r, y_of(sl_v), (124, 128, 134), dash=6, gap=6, width=2)
    if mag_v > 0.0 and y_min <= mag_v <= y_max:
        _draw_dashed_hline(draw, plot_l, plot_r, y_of(mag_v), (164, 168, 174), dash=4, gap=8, width=2)
    _draw_dashed_hline(draw, plot_l, plot_r, yc, (242, 244, 248), dash=6, gap=7, width=2)

    # ENTRY plaque (edge arrow if outside tight Y band)
    if entry_in_range:
        _place_level_pill(f"ENTRY {_fmt_perp_px(entry_v)}", plot_l + 10, ye - 42, (206, 210, 216), style="frosted", text_color=TEXT_HI, force=True)
    else:
        e_arr = "▼" if entry_v < y_min else "▲"
        e_ey = (plot_b - 42) if entry_v < y_min else (plot_t + 8)
        _place_level_pill(f"{e_arr} ENTRY {_fmt_perp_px(entry_v)}", plot_l + 10, e_ey, (206, 210, 216), style="frosted", text_color=TEXT_HI, force=True)

    # LIQ plaque (or edge pill if out of range)
    if liq_v > 0.0:
        lp_s = _pct_lbl(liq_v, signed_pnl=True)
        if y_min <= liq_v <= y_max:
            _place_level_pill(f"LIQ {_fmt_perp_px(liq_v)} ({lp_s})", plot_l + 10, y_of(liq_v) - 17, (68, 72, 78), style="jewel", force=True)
        else:
            arrow = "▼" if liq_v < y_min else "▲"
            ey = (plot_b - 42) if liq_v < y_min else (plot_t + 8)
            _place_level_pill(f"{arrow} LIQ {_fmt_perp_px(liq_v)} ({lp_s})", plot_l + 10, ey, (68, 72, 78), style="jewel", force=True)

    # TP / SL plaques (collision-checked, signed PnL % for SHORTs)
    if tp_v > 0.0 and y_min <= tp_v <= y_max:
        _place_level_pill(f"TP {_fmt_perp_px(tp_v)} ({_pct_lbl(tp_v, signed_pnl=True)})", plot_l + 10, y_of(tp_v) - 40, (226, 230, 234), style="frosted", text_color=TEXT_HI)
    if sl_v > 0.0 and y_min <= sl_v <= y_max:
        _place_level_pill(f"SL {_fmt_perp_px(sl_v)} ({_pct_lbl(sl_v, signed_pnl=True)})", plot_l + 10, y_of(sl_v) + 8, (124, 128, 134), style="frosted", text_color=TEXT_MID)

    # MAGNET level pill if in range (collision-checked, right-aligned inside plot)
    if mag_v > 0.0 and y_min <= mag_v <= y_max:
        _place_level_pill(f"MAGNET {_fmt_perp_px(mag_v)}", plot_r - 12, y_of(mag_v) - 40, (164, 168, 174), style="frosted", text_color=TEXT_HI, align_right=True)

    # Live price right-axis pointer tag (dashed line already drawn behind pills)
    in_profit = (cur_v >= entry_v) if is_long else (cur_v <= entry_v)
    pill_tip = plot_r + 12
    pill_l, pill_r_ax = plot_r + 28, W - 54
    p_w, p_h = pill_r_ax - pill_l, 44
    _paste_shadow_rect(img, pill_l, yc - p_h // 2 + 4, pill_r_ax, yc + p_h // 2 + 6, 8, alpha=130, blur=6, scale=2)
    draw = ImageDraw.Draw(img, "RGBA")
    ptr_acc = (240, 242, 246) if in_profit else (72, 76, 82)
    ptr_fill = (242, 244, 248, 252) if in_profit else (142, 146, 152, 240)
    draw.polygon([(pill_tip, yc), (pill_l + 6, yc - p_h // 2 + 7), (pill_l + 6, yc + p_h // 2 - 7)], fill=ptr_fill)
    pt_fit = _fit_text_width(draw, _fmt_perp_px(cur_v), f_mono_sm, p_w - 22)
    _draw_liquid_pill(
        img, draw, pill_l, yc - p_h // 2, pt_fit, f_mono_sm, ptr_acc,
        style="jewel", height=p_h, radius=8, fixed_w=p_w, shadow=False,
    )

    # UTC X-axis timestamps below volume well + compact footer hairline
    draw = ImageDraw.Draw(img, "RGBA")
    span_sec_hl = (parsed[-1][0] - parsed[0][0]) if len(parsed) >= 2 else 0.0
    t_indices_hl: list[int] = []
    for raw_i in (0, n // 4, n // 2, (3 * n) // 4, n - 1):
        if 0 <= raw_i < n and raw_i not in t_indices_hl:
            t_indices_hl.append(raw_i)
    prev_tx_end = -1000
    for idx in t_indices_hl:
        ts_val = parsed[idx][0]
        if ts_val <= 1_000_000_000:
            continue
        t_lbl = _format_time_axis_label(ts_val, span_sec_hl, tf_clean)
        cx_t = int(plot_l + (start_slot + idx + 0.5) * slot_w)
        tw_t = int(draw.textlength(t_lbl, font=f_mono_sm))
        tx_t = max(plot_l, min(plot_r - tw_t, cx_t - tw_t // 2))
        if tx_t < prev_tx_end + 36 and len(t_lbl) > 6:
            t_lbl = datetime.fromtimestamp(ts_val, tz=timezone.utc).strftime("%d %b")
            tw_t = int(draw.textlength(t_lbl, font=f_mono_sm))
            tx_t = max(plot_l, min(plot_r - tw_t, cx_t - tw_t // 2))
        if tx_t >= prev_tx_end + 36 and (tx_t + tw_t) <= plot_r:
            draw.line([(cx_t, vol_b + 8), (cx_t, vol_b + 12)], fill=TEXT_DIM, width=2)
            draw.text((tx_t, vol_b + 12), t_lbl, font=f_mono_sm, fill=TEXT_DIM)
            prev_tx_end = tx_t + tw_t

    draw.line([(74, H - 84), (W - 66, H - 84)], fill=(48, 52, 58, 255), width=2)
    wm_txt = "HEX // ORACLE"
    wm_w = int(draw.textlength(wm_txt, font=f_mono_sm))
    wm_x = W - 66 - wm_w
    ctx_bits = [tf_clean.upper()]
    if funding_apr is not None and math.isfinite(funding_apr):
        ctx_bits.append(f"Fund {funding_apr:+.0f}% APR")
    if oi_pct is not None and math.isfinite(oi_pct):
        ctx_bits.append(f"OI {oi_pct:.1f}%")
    if bias_text:
        b_cl = _clean_mono_label(bias_text, 44)
        if b_cl:
            ctx_bits.append(b_cl)
    ctx_str = _fit_text_width(draw, "  ·  ".join(ctx_bits), f_mono_sm, max(120, wm_x - 36 - 74))
    draw.text((74, H - 68), ctx_str, font=f_mono_sm, fill=TEXT_DIM)
    draw.text((wm_x, H - 68), wm_txt, font=f_mono_sm, fill=TEXT_DIM)

    return _finalize_ss(img, 960, 480)


def render_pm_odds_card_png(
    question: str,
    outcome: str,
    history_pts: list[tuple[float, float]],
    *,
    entry_px: float,
    bet_usd: float = 0.0,
    badge: str = "NICHE SNIPER",
    trader_tag: str = "",
    fill_tag: str = "",
    ends_tag: str = "",
    liq_usd: float = 0.0,
    vol24_usd: float = 0.0,
    smart_yes_usd: float = 0.0,
    smart_no_usd: float = 0.0,
    interval_label: str = "24H",
) -> bytes | None:
    """Pure monochrome Liquid Chrome Polymarket odds curve (1920x960 -> 960x480 PNG)."""
    if (
        not history_pts
        or len(history_pts) < 4
        or not isinstance(entry_px, (int, float))
        or not math.isfinite(entry_px)
        or not (0.0 < entry_px < 1.0)
    ):
        return None

    pts: list[tuple[float, float]] = []
    for item in history_pts:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        try:
            ts_v, p_v = float(item[0]), float(item[1])
        except (TypeError, ValueError):
            continue
        if not math.isfinite(ts_v) or not math.isfinite(p_v) or not (0.0 <= p_v <= 1.0):
            continue
        if ts_v > 1e11:
            ts_v /= 1000.0
        pts.append((ts_v, p_v))
    if len(pts) < 4:
        return None
    if all(t > 0.0 for t, _ in pts):
        pts.sort(key=lambda pair: pair[0])

    cur_p = pts[-1][1]
    entry_v = float(entry_px)
    bet_v = float(bet_usd) if (isinstance(bet_usd, (int, float)) and math.isfinite(bet_usd) and bet_usd > 0.0) else 0.0
    liq_v = float(liq_usd) if (isinstance(liq_usd, (int, float)) and math.isfinite(liq_usd) and liq_usd > 0.0) else 0.0
    vol_v = float(vol24_usd) if (isinstance(vol24_usd, (int, float)) and math.isfinite(vol24_usd) and vol24_usd > 0.0) else 0.0
    sy_v = float(smart_yes_usd) if (isinstance(smart_yes_usd, (int, float)) and math.isfinite(smart_yes_usd) and smart_yes_usd > 0.0) else 0.0
    sn_v = float(smart_no_usd) if (isinstance(smart_no_usd, (int, float)) and math.isfinite(smart_no_usd) and smart_no_usd > 0.0) else 0.0

    outcome_up = _clean_mono_label(str(outcome or "YES").upper(), 12) or "YES"
    badge_clean = _clean_mono_label(str(badge or "NICHE SNIPER").upper(), 24) or "SIGNAL"
    q_clean = _clean_mono_label(str(question or ""), 180)
    iv_clean = _clean_mono_label(str(interval_label or "24H").upper(), 10) or "24H"
    entry_cents = max(0, min(100, int(round(entry_v * 100.0))))
    cur_cents = max(0, min(100, int(round(cur_p * 100.0))))
    mult_v = 1.0 / max(cur_p, 0.01)

    W, H = 1920, 960
    img = _make_liquid_bg(W, H, "chart_mono")
    _draw_liquid_glass_card(img, 36, 26, W - 36, 174, radius=16, accent=None, tint_alpha=232, blur_radius=16)
    _draw_liquid_glass_card(img, 36, 194, W - 36, H - 30, radius=16, accent=None, tint_alpha=236, blur_radius=16)
    draw = ImageDraw.Draw(img)

    f_q = _get_font("bold", 29)
    f_mono_lg = _get_font("mono", 44)
    f_mono = _get_font("mono", 24)
    f_mono_sm = _get_font("mono", 21)
    f_badge = _get_font("bold", 19)
    f_micro = _get_font("bold", 17)

    # Header right: LIVE ODDS micro-kicker + "YES 34¢" + payout pill "x2.94" + "BET $42K"
    right_edge = W - 70
    top_right_txt = f"{outcome_up} {cur_cents}¢"
    tr_w = int(draw.textlength(top_right_txt, font=f_mono_lg))
    mult_txt = f"x{mult_v:.2f}"
    mult_pw = int(draw.textlength(mult_txt, font=f_mono_sm)) + 32
    bet_txt = f"BET {_fmt_compact_usd(bet_v)}" if bet_v > 0.0 else ""
    bet_w = int(draw.textlength(bet_txt, font=f_mono)) if bet_txt else 0
    sub_right_w = mult_pw + ((16 + bet_w) if bet_w else 0)
    right_col_w = max(tr_w, sub_right_w, 220)
    right_col_x = right_edge - right_col_w

    odds_kicker = "LIVE ODDS"
    ok_w = int(draw.textlength(odds_kicker, font=f_micro))
    draw.text((right_edge - ok_w, 32), odds_kicker, font=f_micro, fill=TEXT_DIM)
    draw.text((right_edge - tr_w, 52), top_right_txt, font=f_mono_lg, fill=TEXT_HI)
    m_x = right_edge - mult_pw
    _draw_liquid_pill(
        img, draw, m_x, 110, mult_txt, f_mono_sm, (236, 238, 242),
        style="jewel", height=36, pad_x=16,
    )
    draw = ImageDraw.Draw(img)
    if bet_txt:
        draw.text((m_x - 16 - bet_w, 114), bet_txt, font=f_mono, fill=TEXT_MID)

    # Header left: frosted PM pill + badge pill + interval pill + 2-line wrapped question
    px = 70
    pm_w = _draw_liquid_pill(
        img, draw, px, 42, "PM", f_badge, (196, 200, 206),
        style="frosted", height=34, pad_x=16, text_color=TEXT_HI,
    )
    draw = ImageDraw.Draw(img)
    px2 = px + pm_w + 14
    b_w = _draw_liquid_pill(
        img, draw, px2, 42, badge_clean, f_badge, (176, 180, 186),
        style="frosted", height=34, pad_x=16, text_color=TEXT_HI,
    )
    draw = ImageDraw.Draw(img)
    px3 = px2 + b_w + 14
    iv_need = int(draw.textlength(iv_clean, font=f_badge)) + 28
    if px3 + iv_need < right_col_x - 24:
        _draw_liquid_pill(
            img, draw, px3, 42, iv_clean, f_badge, (148, 152, 158),
            style="frosted", height=34, pad_x=14, text_color=TEXT_MID,
        )
        draw = ImageDraw.Draw(img)

    q_max_w = max(320, right_col_x - 70 - 32)
    q_lines, _ = _wrap_text_lines(draw, q_clean, f_q, q_max_w, max_lines=2)
    qy = 92
    for ln in q_lines:
        draw.text((70, qy), ln, font=f_q, fill=TEXT_HI)
        qy += 38

    # Plot well
    plot_l, plot_r = 74, W - 220
    plot_t, plot_b = 216, H - 174
    plot_w = plot_r - plot_l
    plot_h = plot_b - plot_t
    _draw_liquid_recess(img, 58, 206, plot_r + 12, plot_b + 10, radius=12, dark_alpha=234)
    draw = ImageDraw.Draw(img)

    # Auto-scaled Y range in [0, 1] with min span 0.20, padded 12%
    p_vals = [p for _t, p in pts] + [entry_v]
    lo_raw, hi_raw = min(p_vals), max(p_vals)
    if (hi_raw - lo_raw) < 0.20:
        mid_p = (lo_raw + hi_raw) * 0.5
        lo_raw = mid_p - 0.10
        hi_raw = mid_p + 0.10
    pad_p = (hi_raw - lo_raw) * 0.12
    y_min = max(0.0, lo_raw - pad_p)
    y_max = min(1.0, hi_raw + pad_p)
    if (y_max - y_min) < 0.20:
        if y_min <= 0.0:
            y_max = min(1.0, 0.20)
        elif y_max >= 1.0:
            y_min = max(0.0, 0.80)

    def y_of(v: float) -> int:
        frac = (v - y_min) / max(y_max - y_min, 1e-9)
        return int(round(plot_b - max(0.0, min(1.0, frac)) * plot_h))

    ts_span = (pts[-1][0] - pts[0][0]) if (all(t > 0.0 for t, _ in pts)) else 0.0
    use_ts_x = ts_span > 0.0
    x_lo_pt, x_hi_pt = plot_l + 6, plot_r - 18
    span_x_px = max(1, x_hi_pt - x_lo_pt)
    xy_pts: list[tuple[int, int]] = []
    n = len(pts)
    for idx, (t_v, p_v) in enumerate(pts):
        fx = ((t_v - pts[0][0]) / ts_span) if use_ts_x else (idx / max(1, n - 1))
        xx = int(round(x_lo_pt + max(0.0, min(1.0, fx)) * span_x_px))
        yy = max(plot_t + 6, min(plot_b - 6, y_of(p_v)))
        xy_pts.append((xx, yy))

    # Subtle dashed 50¢ reference line if inside [y_min, y_max]
    yc = max(plot_t + 22, min(plot_b - 22, xy_pts[-1][1]))
    ye = y_of(entry_v)
    if y_min <= 0.50 <= y_max:
        y50 = y_of(0.50)
        _draw_dashed_hline(draw, plot_l, plot_r, y50, (96, 100, 106), dash=8, gap=10, width=2)
        if abs(y50 - ye) > 30:
            x50 = (plot_l + 10) if abs(y50 - yc) < 36 else (plot_r - 58)
            draw.text((x50, y50 - 28), "50¢", font=f_mono_sm, fill=TEXT_DIM)

    # Monochrome translucent polygon fill under curve + crisp chrome polyline
    fill_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    fd = ImageDraw.Draw(fill_layer)
    poly_pts = list(xy_pts) + [(xy_pts[-1][0], plot_b), (xy_pts[0][0], plot_b)]
    fd.polygon(poly_pts, fill=(216, 220, 228, 38))
    img.alpha_composite(fill_layer)

    draw = ImageDraw.Draw(img, "RGBA")
    draw.line(xy_pts, fill=(242, 246, 252, 255), width=5, joint="curve")

    # Dashed ENTRY & live lines drawn BEFORE ENTRY plaque so lines never cut across text
    if abs(ye - yc) >= 6:
        _draw_dashed_hline(draw, plot_l, plot_r, ye, (192, 196, 202), dash=12, gap=9, width=2)
    _draw_dashed_hline(draw, plot_l, plot_r, yc, (240, 242, 246), dash=6, gap=7, width=2)
    e_lbl = f"ENTRY {entry_cents}¢"
    e_top = (ye - 44) if (ye - 44 >= plot_t + 6) else min(plot_b - 42, ye + 10)
    _draw_liquid_pill(
        img, draw, plot_l + 10, e_top, e_lbl, f_mono_sm, (196, 200, 206),
        style="frosted", height=34, pad_x=14, text_color=TEXT_HI,
    )
    draw = ImageDraw.Draw(img, "RGBA")

    # Chrome ▲/▼ marker on latest point (flip above when near bottom border)
    lx_pt, ly_pt = xy_pts[-1]
    tri_h, tri_hw = 22, 13
    if ly_pt > plot_b - 42:
        tip_y = max(plot_t + tri_h + 6, ly_pt - 10)
        base_y = tip_y - tri_h
    else:
        tip_y = max(plot_t + 8, min(plot_b - tri_h - 6, ly_pt + 10))
        base_y = tip_y + tri_h
    draw.polygon([(lx_pt, tip_y + 3), (lx_pt - tri_hw, base_y + 3), (lx_pt + tri_hw, base_y + 3)], fill=(8, 9, 11, 200))
    draw.polygon([(lx_pt, tip_y), (lx_pt - tri_hw, base_y), (lx_pt + tri_hw, base_y)], fill=(236, 238, 242, 255), outline=(140, 144, 150, 235))
    draw.polygon([(lx_pt, tip_y + (2 if base_y > tip_y else -2)), (lx_pt - tri_hw + 3, base_y + (-2 if base_y > tip_y else 2)), (lx_pt, base_y + (-2 if base_y > tip_y else 2))], fill=(252, 253, 254, 255))

    # Right-axis cent ticks + live odds pointer tag
    span_p = y_max - y_min
    step_p = 0.05 if span_p <= 0.25 else (0.10 if span_p <= 0.55 else 0.20)
    t_val = math.ceil(y_min / step_p) * step_p
    while t_val <= y_max:
        yy = y_of(t_val)
        if plot_t + 10 <= yy <= plot_b - 10 and abs(yy - yc) >= 44:
            draw.text((plot_r + 28, yy - 12), f"{int(round(t_val * 100))}¢", font=f_mono_sm, fill=TEXT_DIM)
        t_val += step_p

    pill_tip = plot_r + 12
    pill_l, pill_r_ax = plot_r + 28, W - 54
    p_w, p_h = pill_r_ax - pill_l, 44
    in_fav = cur_p >= entry_v
    _paste_shadow_rect(img, pill_l, yc - p_h // 2 + 4, pill_r_ax, yc + p_h // 2 + 6, 8, alpha=130, blur=6, scale=2)
    draw = ImageDraw.Draw(img, "RGBA")
    ptr_acc = (240, 242, 246) if in_fav else (70, 74, 80)
    ptr_fill = (242, 244, 248, 252) if in_fav else (142, 146, 152, 240)
    draw.polygon([(pill_tip, yc), (pill_l + 6, yc - p_h // 2 + 7), (pill_l + 6, yc + p_h // 2 - 7)], fill=ptr_fill)
    _draw_liquid_pill(
        img, draw, pill_l, yc - p_h // 2, f"{cur_cents}¢", f_mono_sm, ptr_acc,
        style="jewel", height=p_h, radius=8, fixed_w=p_w, shadow=False,
    )

    # Bottom UTC time ticks
    draw = ImageDraw.Draw(img)
    if all(t > 1_000_000_000 for t, _ in pts):
        t_fmt = "%d %b" if ts_span > 36.0 * 3600.0 else "%H:%M"
        t_indices: list[int] = []
        for raw_i in (0, n // 3, (2 * n) // 3, n - 1):
            if 0 <= raw_i < n and raw_i not in t_indices:
                t_indices.append(raw_i)
        prev_end = -1000
        for idx in t_indices:
            lbl = datetime.fromtimestamp(pts[idx][0], tz=timezone.utc).strftime(t_fmt)
            cx = xy_pts[idx][0]
            tw = int(draw.textlength(lbl, font=f_mono_sm))
            tx = max(plot_l, min(plot_r - tw, cx - tw // 2))
            if tx >= prev_end + 36:
                draw.line([(cx, plot_b + 10), (cx, plot_b + 16)], fill=TEXT_DIM, width=2)
                draw.text((tx, plot_b + 20), lbl, font=f_mono_sm, fill=TEXT_DIM)
                prev_end = tx + tw

    # Footer strip (H-148..H-44)
    foot_top = H - 122
    draw.line([(70, foot_top), (W - 70, foot_top)], fill=(48, 52, 58, 255), width=2)
    wm_txt = "HEX // ORACLE"
    wm_w = int(draw.textlength(wm_txt, font=f_mono_sm))
    wm_x = W - 66 - wm_w

    meta_bits: list[str] = []
    ends_clean = str(ends_tag or "").strip()
    if ends_clean and ends_clean[0].isdigit():
        ends_clean = f"Ends {ends_clean}"
    for raw_tag in (trader_tag, fill_tag, ends_clean):
        cl_tag = _clean_mono_label(raw_tag, 42)
        if cl_tag:
            meta_bits.append(cl_tag)
    if liq_v > 0.0:
        meta_bits.append(f"Liq {_fmt_compact_usd(liq_v)}")
    if vol_v > 0.0:
        meta_bits.append(f"24h {_fmt_compact_usd(vol_v)}")
    smart_tot = sy_v + sn_v
    meta_str = _fit_text_width(draw, "  ·  ".join(meta_bits), f_mono_sm, max(160, wm_x - 36 - 74))
    if meta_str:
        draw.text((74, (H - 104) if smart_tot > 0.0 else (H - 86)), meta_str, font=f_mono_sm, fill=TEXT_MID)

    # Optional sleek monochrome dual bar for Smart YES / NO flow
    if smart_tot > 0.0:
        yes_frac = sy_v / smart_tot
        yes_pct = int(round(yes_frac * 100.0))
        no_pct = 100 - yes_pct
        s_lbl = f"SMART YES {yes_pct}% / NO {no_pct}%"
        draw.text((74, H - 68), s_lbl, font=f_mono_sm, fill=TEXT_DIM)
        s_lbl_w = int(draw.textlength(s_lbl, font=f_mono_sm))
        bx0 = 74 + s_lbl_w + 22
        bx1 = min(wm_x - 42, bx0 + 360)
        if bx1 - bx0 >= 80:
            _draw_liquid_dual_bar(img, bx0, H - 63, bx1, H - 49, yes_frac, (232, 236, 240), (76, 80, 86))
            draw = ImageDraw.Draw(img)

    draw.text((wm_x, H - 68), wm_txt, font=f_mono_sm, fill=TEXT_DIM)

    return _finalize_ss(img, 960, 480)
