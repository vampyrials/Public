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
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger("dexscreener-bot")

GECKOTERMINAL_OHLCV_URL = (
    "https://api.geckoterminal.com/api/v2/networks/{network}/pools/{pool}/ohlcv/{timeframe}"
)
_VALID_EVM_POOL_RE = re.compile(r"^0x(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_VALID_SOL_POOL_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

# Obsidian Terminal Palette (HEX // 00)
BG = (10, 11, 15)          # #0A0B0F
PANEL = (17, 19, 27)       # #11131B
BORDER = (29, 33, 48)      # #1D2130
GRID = (23, 26, 37)        # #171A25
TEXT_HI = (242, 245, 250)  # #F2F5FA
TEXT_MID = (154, 163, 180) # #9AA3B4
TEXT_DIM = (92, 100, 118)  # #5C6476
EMERALD = (0, 229, 153)    # #00E599
EMERALD_DIM = (0, 110, 74)
CRIMSON = (255, 59, 92)    # #FF3B5C
CRIMSON_DIM = (128, 30, 48)
GOLD = (255, 176, 32)      # #FFB020
CYAN = (56, 189, 248)      # #38BDF8

_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}

_BOLD_FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "C:/Windows/Fonts/segoeuib.ttf",
    "C:/Windows/Fonts/arialbd.ttf",
]
_REG_FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "C:/Windows/Fonts/segoeui.ttf",
    "C:/Windows/Fonts/arial.ttf",
]
_MONO_FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeMonoBold.ttf",
    "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "C:/Windows/Fonts/consolab.ttf",
    "C:/Windows/Fonts/courbd.ttf",
]


def _get_font(kind: str, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    key = (kind, size)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    paths = (
        _BOLD_FONT_PATHS
        if kind == "bold"
        else (_MONO_FONT_PATHS if kind == "mono" else _REG_FONT_PATHS)
    )
    for p in paths:
        if Path(p).exists():
            try:
                f = ImageFont.truetype(p, size=size)
                _FONT_CACHE[key] = f
                return f
            except Exception:
                continue
    try:
        f = ImageFont.load_default(size=size)
    except TypeError:
        f = ImageFont.load_default()
    _FONT_CACHE[key] = f
    return f


def _clean_symbol_text(text: str, max_len: int) -> str:
    """Оставляет только символы, поддерживаемые DejaVu Sans (убирает CJK/эмодзи-тофу □ и управляющие символы)."""
    out_chars: list[str] = []
    for ch in str(text or ""):
        cp = ord(ch)
        if (0x0020 <= cp <= 0x007E) or (0x00A0 <= cp <= 0x052F) or (0x2000 <= cp <= 0x22FF):
            out_chars.append(ch)
    cleaned = " ".join("".join(out_chars).split()).strip().lstrip("$")
    if not cleaned:
        return "TOKEN"
    return cleaned[:max_len]


def _fit_text_width(
    draw: ImageDraw.ImageDraw,
    text: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    max_width: float,
) -> str:
    """Обрезает строку по реальной ширине шрифта (учитывая DejaVu/Arial метрики)."""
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
    if val >= 1_000_000:
        return f"${val / 1_000_000:.2f}M"
    if val >= 100_000:
        if high_precision:
            return f"${val / 1_000:.1f}K"
        return f"${val / 1_000:.0f}K"
    if val >= 1_000:
        if high_precision:
            return f"${val / 1_000:.2f}K"
        return f"${val / 1_000:.1f}K"
    if high_precision and val < 100:
        return f"${val:.1f}"
    return f"${val:.0f}"


def _fmt_pct_1h(pc_h1: float) -> str:
    if not math.isfinite(pc_h1):
        return ""
    if abs(pc_h1) >= 1000.0:
        return f"  {pc_h1 / 1000.0:+.1f}K% 1h"
    return f"  {pc_h1:+.1f}% 1h"


def _draw_dashed_hline(
    draw: ImageDraw.ImageDraw,
    x0: int,
    x1: int,
    y: int,
    color: tuple[int, int, int],
    dash: int = 8,
    gap: int = 6,
    width: int = 2,
) -> None:
    x = x0
    while x < x1:
        draw.line([(x, y), (min(x + dash, x1), y)], fill=color, width=width)
        x += dash + gap


def _parse_ohlcv_rows(raw_rows: Any) -> list[list[float]]:
    """Безопасно парсит свечи GeckoTerminal: пропускает битые/None/NaN строки поштучно."""
    if not isinstance(raw_rows, list):
        return []
    out: list[list[float]] = []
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
        hi = max(h, o, c)
        lo = min(l, o, c)
        out.append([ts, o, hi, lo, c, max(0.0, v)])
    return out


_OHLCV_CACHE: dict[str, tuple[float, list[list[float]], str]] = {}
_OHLCV_INFLIGHT: dict[str, asyncio.Task[Any]] = {}

_GECKO_NETWORK_SLUGS = {
    "ethereum": "eth",
    "eth": "eth",
    "base": "base",
    "bsc": "bsc",
    "bnb": "bsc",
    "solana": "solana",
    "sol": "solana",
    "elysium": "elysium",
}

_CHART_NETWORK_LABELS = {
    "solana": "SOL",
    "sol": "SOL",
    "base": "BASE",
    "ethereum": "ETH",
    "eth": "ETH",
    "bsc": "BSC",
    "bnb": "BSC",
    "elysium": "ELYS",
}

_CHAIN_COLORS = {
    "bsc": GOLD,
    "bnb": GOLD,
    "base": CYAN,
    "ethereum": (129, 140, 248),
    "eth": (129, 140, 248),
    "elysium": EMERALD,
    "solana": (167, 139, 250),
    "sol": (167, 139, 250),
}


def _chain_pill_style(network: str) -> tuple[str, tuple[int, int, int]]:
    k = str(network or "elysium").strip().lower()
    return _CHART_NETWORK_LABELS.get(k, "ELYS"), _CHAIN_COLORS.get(k, EMERALD)


def _draw_chain_pill(
    draw: ImageDraw.ImageDraw,
    x: int,
    y: int,
    network: str,
    font: ImageFont.FreeTypeFont | ImageFont.ImageFont,
    height: int = 24,
) -> int:
    """Рисует компактную цветную пилюлю сети и возвращает её ширину."""
    lbl, col = _chain_pill_style(network)
    tw = int(draw.textlength(lbl, font=font))
    pw = max(46, tw + 16)
    bg_tint = (col[0] // 5 + 8, col[1] // 5 + 8, col[2] // 5 + 10)
    draw.rounded_rectangle([x, y, x + pw, y + height], radius=6, fill=bg_tint, outline=col, width=1)
    ty = y + max(2, (height - 15) // 2)
    draw.text((x + (pw - tw) // 2, ty), lbl, font=font, fill=col)
    return pw


def _gecko_network_slug(network: str) -> str:
    return _GECKO_NETWORK_SLUGS.get(str(network or "elysium").strip().lower(), "elysium")


async def fetch_elysium_ohlcv(
    client: httpx.AsyncClient,
    pool_address: str,
    age_min: float = 0.0,
    network: str = "elysium",
    allow_fallback: bool = False,
) -> tuple[list[list[float]], str]:
    """
    Загружает бесплатные реальные свечи OHLCV для пула (Elysium, Solana, Base, ETH, BSC) с GeckoTerminal ($0, без ключа).
    Автоматически выбирает таймфрейм по возрасту токена: <=0 или <2ч -> 1m, 2-24ч -> 5m, >24ч -> 15m.
    Возвращает (ohlcv_chronological, tf_label).
    """
    net = _gecko_network_slug(network)
    if net == "solana":
        pool = pool_address.strip()
        if not _VALID_SOL_POOL_RE.match(pool):
            return [], ""
    else:
        pool = pool_address.strip().lower()
        if not _VALID_EVM_POOL_RE.match(pool):
            return [], ""

    if age_min <= 0.0 or age_min < 120.0:
        agg, tf_label = 1, "1m"
    elif age_min < 1440.0:
        agg, tf_label = 5, "5m"
    else:
        agg, tf_label = 15, "15m"

    cache_k = f"{net}:{pool}:{agg}"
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
        eff_tf = tf_label
        try:
            r = await client.get(
                GECKOTERMINAL_OHLCV_URL.format(network=net, pool=pool, timeframe="minute"),
                params={"aggregate": agg, "limit": 48, "currency": "usd"},
                timeout=3.0,
            )
            candles: list[list[float]] = []
            if r.status_code == 200:
                raw_ohlcv = (((r.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                candles = _parse_ohlcv_rows(raw_ohlcv)
            if len(candles) < 4 and agg == 5:
                r2 = await client.get(
                    GECKOTERMINAL_OHLCV_URL.format(network=net, pool=pool, timeframe="minute"),
                    params={"aggregate": 1, "limit": 48, "currency": "usd"},
                    timeout=2.5,
                )
                if r2.status_code == 200:
                    raw_ohlcv2 = (((r2.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                    c2 = _parse_ohlcv_rows(raw_ohlcv2)
                    if len(c2) >= 4:
                        candles = c2
                        eff_tf = "1m"
            uniq_c = len({round(x[4], 12) for x in candles}) if candles else 0
            if (len(candles) < 4 or uniq_c <= 1) and (agg >= 5 or allow_fallback):
                r3 = await client.get(
                    GECKOTERMINAL_OHLCV_URL.format(network=net, pool=pool, timeframe="hour"),
                    params={"aggregate": 1, "limit": 48, "currency": "usd"},
                    timeout=2.5,
                )
                if r3.status_code == 200:
                    raw_ohlcv3 = (((r3.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                    c3 = _parse_ohlcv_rows(raw_ohlcv3)
                    if len(c3) >= 4:
                        candles = c3
                        eff_tf = "1h"
            if len(candles) < 4 and agg == 15 and allow_fallback:
                r4 = await client.get(
                    GECKOTERMINAL_OHLCV_URL.format(network=net, pool=pool, timeframe="minute"),
                    params={"aggregate": 1, "limit": 48, "currency": "usd"},
                    timeout=2.5,
                )
                if r4.status_code == 200:
                    raw_ohlcv4 = (((r4.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                    c4 = _parse_ohlcv_rows(raw_ohlcv4)
                    if len(c4) >= 4:
                        candles = c4
                        eff_tf = "1m"
            if len(candles) < 4:
                return [], ""
            out_c = candles[-48:]
            if len(_OHLCV_CACHE) > 250:
                for old_k in list(_OHLCV_CACHE.keys())[:80]:
                    _OHLCV_CACHE.pop(old_k, None)
            _OHLCV_CACHE[cache_k] = (time.monotonic(), out_c, eff_tf)
            return out_c, eff_tf
        except Exception as exc:
            logger.debug("GeckoTerminal OHLCV недоступен для %s: %s", pool[:10], exc)
            return [], ""

    task = asyncio.create_task(_fetch_ohlcv())
    _OHLCV_INFLIGHT[cache_k] = task
    task.add_done_callback(
        lambda t: _OHLCV_INFLIGHT.pop(cache_k, None)
        if _OHLCV_INFLIGHT.get(cache_k) is t
        else None
    )
    c_rows, t_lbl = await asyncio.shield(task)
    return [list(c) for c in c_rows], t_lbl


def _rects_overlap(
    a: tuple[int, int, int, int] | None,
    b: tuple[int, int, int, int] | None,
    pad: int = 4,
) -> bool:
    if a is None or b is None:
        return False
    return not (
        a[2] + pad < b[0]
        or b[2] + pad < a[0]
        or a[3] + pad < b[1]
        or b[3] + pad < a[1]
    )


def render_token_chart_png(
    symbol: str,
    tf_label: str,
    candles: list[list[float]],
    cur_mcap: float,
    cur_price: float,
    entry_mcap: float = 0.0,
    tier: str = "A",
    pc_h1: float | None = None,
    buys_pct: int | None = None,
    network: str = "elysium",
    liq_usd: float = 0.0,
    vol_h1: float = 0.0,
) -> bytes | None:
    """
    Рендерит ультра-чёткий тёмный свечной терминальный PNG-график (960x480) в стиле HEX // 00:
    - Obsidian #0A0B0F, изумрудные #00E599 и алые #FF3B5C свечи + гистограмма объёмов;
    - Плавная EMA-9 линия, маркеры HI/LO и ось времени HH:MM UTC;
    - Ось Y переведена прямо в Market Cap ($255K, $312K);
    - Золотая пунктирная линия входа китов (ENTRY) + живая пилюля текущей капы.
    """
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

    scale = cur_mcap / cur_price
    mc_candles: list[tuple[float, float, float, float, float, float]] = []
    for row in candles:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            ts_raw, o_raw, h_raw, l_raw, c_raw, v_raw = (
                float(row[0]),
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
            )
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (ts_raw, o_raw, h_raw, l_raw, c_raw, v_raw)):
            continue
        if o_raw <= 0.0 or h_raw <= 0.0 or l_raw <= 0.0 or c_raw <= 0.0:
            continue
        o = o_raw * scale
        h = max(h_raw, o_raw, c_raw) * scale
        l = min(l_raw, o_raw, c_raw) * scale
        c = c_raw * scale
        v = max(0.0, v_raw)
        if all(math.isfinite(x) for x in (o, h, l, c)) and h > 0.0 and l > 0.0:
            mc_candles.append((ts_raw, o, h, l, c, v))
    if len(mc_candles) < 4:
        return None
    last_c_mc = mc_candles[-1][4]
    if last_c_mc <= 0.0 or (cur_mcap / last_c_mc) > 10.0 or (last_c_mc / cur_mcap) > 10.0:
        return None
    candle_lo_chk = min(x[3] for x in mc_candles)
    candle_hi_chk = max(x[2] for x in mc_candles)
    uniq_closes = len({round(x[4], 12) for x in mc_candles})
    span_ratio = ((candle_hi_chk - candle_lo_chk) / candle_lo_chk) if candle_lo_chk > 0.0 else 0.0
    if uniq_closes <= 1:
        return None
    if uniq_closes <= 2 and span_ratio < 0.001:
        return None

    W, H = 960, 480
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # Внешняя тонкая рамка терминала + мягкая верхняя HUD-панель
    draw.rounded_rectangle([10, 10, W - 11, H - 11], radius=16, fill=BG, outline=BORDER, width=2)
    draw.rounded_rectangle([12, 12, W - 13, 68], radius=14, fill=PANEL)
    draw.rectangle([12, 54, W - 13, 69], fill=PANEL)
    draw.line([(12, 69), (W - 13, 69)], fill=BORDER, width=1)

    # Верхний HUD-бар с динамической защитой от коллизий (DejaVu Linux vs Segoe/Arial)
    f_title = _get_font("bold", 28)
    f_sub = _get_font("reg", 16)
    f_mono_lg = _get_font("mono", 24)
    f_mono_sm = _get_font("mono", 14)

    # Сначала считаем правый блок (текущая капа + live delta от ENTRY или 1h%), чтобы точно знать ширину слева
    mc_str = _fmt_compact_usd(cur_mcap)
    entry_ratio = (cur_mcap / entry_mcap) if (entry_mcap > 0.0 and abs(cur_mcap - entry_mcap) / entry_mcap >= 0.05) else 0.0
    if entry_ratio >= 1.2:
        pct_str = f"  x{entry_ratio:.1f}"
        pct_col = EMERALD
    elif entry_ratio >= 1.05:
        pct_str = f"  +{int(round((entry_ratio - 1.0) * 100))}%"
        pct_col = EMERALD
    elif 0.0 < entry_ratio <= 0.95:
        pct_str = f"  {int(round((entry_ratio - 1.0) * 100))}%"
        pct_col = CRIMSON
    else:
        pct_str = _fmt_pct_1h(pc_h1) if pc_h1 is not None else ""
        pct_col = EMERALD if (pc_h1 or 0.0) >= 0 else CRIMSON
    mc_w = int(draw.textlength(mc_str, font=f_mono_lg))
    pct_w = int(draw.textlength(pct_str, font=f_sub)) if pct_str else 0
    right_edge = W - 30
    right_start = right_edge - pct_w - mc_w

    if pct_str:
        draw.text((right_edge - pct_w, 32), pct_str, font=f_sub, fill=pct_col)
    draw.text((right_start, 26), mc_str, font=f_mono_lg, fill=TEXT_HI)

    raw_sym = f"${_clean_symbol_text(str(symbol or 'TOKEN').upper(), 12)}"
    max_sym_w = max(120, right_start - 30 - 90)
    sym_clean = _fit_text_width(draw, raw_sym, f_title, max_sym_w)
    draw.text((30, 24), sym_clean, font=f_title, fill=TEXT_HI)
    sym_w = int(draw.textlength(sym_clean, font=f_title))

    # Цветная пилюля сети рядом с тикером + подзаголовок
    pill_x = 30 + sym_w + 14
    pill_w = _draw_chain_pill(draw, pill_x, 28, network, f_mono_sm, height=24)
    sub_x = pill_x + pill_w + 14
    avail_sub_w = right_start - 16 - sub_x
    if avail_sub_w >= 40:
        sub_candidates = []
        if liq_usd > 0.0 and buys_pct is not None:
            sub_candidates.append(
                f"{tf_label}  ·  LIQ {_fmt_compact_usd(liq_usd)}  ·  BUYS {buys_pct}%"
            )
        if buys_pct is not None:
            sub_candidates.append(f"{tf_label}  ·  BUYS {buys_pct}%")
        if liq_usd > 0.0:
            sub_candidates.append(f"{tf_label}  ·  LIQ {_fmt_compact_usd(liq_usd)}")
        sub_candidates.append(tf_label)
        chosen_sub = ""
        for cand in sub_candidates:
            if draw.textlength(cand, font=f_sub) <= avail_sub_w:
                chosen_sub = cand
                break
        if chosen_sub:
            draw.text((sub_x, 32), chosen_sub, font=f_sub, fill=TEXT_MID)

    # Разделительная линия под шапкой
    draw.line([(26, 70), (W - 26, 70)], fill=BORDER, width=1)

    # Область графика (слева свечи, справа ось Y с подписями MC, снизу объём и ось времени)
    plot_l, plot_r = 32, W - 126
    plot_t, plot_b = 86, H - 110
    vol_t, vol_b = H - 98, H - 42
    plot_w = plot_r - plot_l
    plot_h = plot_b - plot_t

    highs = [x[2] for x in mc_candles]
    lows = [x[3] for x in mc_candles]
    candle_lo = min(lows)
    candle_hi = max(highs)

    # Включаем живую cur_mcap в диапазон оси Y, чтобы пилюля всегда совпадала с делениями оси
    if candle_lo * 0.25 <= cur_mcap <= candle_hi * 4.0:
        highs.append(cur_mcap)
        lows.append(cur_mcap)

    if entry_mcap > 0.0:
        # Включаем уровень входа в диапазон, если он не улетел слишком далеко от графика
        if candle_lo * 0.35 <= entry_mcap <= candle_hi * 2.2:
            highs.append(entry_mcap)
            lows.append(entry_mcap)

    hi_val = max(highs)
    lo_val = min(lows)
    if hi_val <= lo_val * 1.001:
        hi_val = lo_val * 1.05
        lo_val = lo_val * 0.95
    pad = (hi_val - lo_val) * 0.10
    y_max = hi_val + pad
    y_min = max(0.0, lo_val - pad)
    tight_span = ((y_max - y_min) / max(y_max, 1e-9)) < 0.05

    def y_of(v: float) -> int:
        frac = (v - y_min) / max(y_max - y_min, 1e-9)
        return int(plot_b - frac * plot_h)

    # Вычисляем Y-координату живой пилюли по cur_mcap заранее, чтобы не рисовать налезающие метки сетки
    yc = max(plot_t + 12, min(plot_b - 12, y_of(cur_mcap)))

    # 5 горизонтальных линий сетки + непересекающиеся с пилюлей подписи оси Y справа
    for step in range(5):
        val = y_min + (y_max - y_min) * (step / 4.0)
        yy = y_of(val)
        draw.line([(plot_l, yy), (plot_r, yy)], fill=GRID, width=1)
        if abs(yy - yc) >= 22:
            draw.text(
                (plot_r + 12, yy - 8),
                _fmt_compact_usd(val, high_precision=tight_span),
                font=f_mono_sm,
                fill=TEXT_DIM,
            )

    # Свечи + объёмная гистограмма (без Buy/Sell бара на PNG!)
    n = len(mc_candles)
    slot_w = plot_w / max(n, 1)
    body_w = max(4, min(14, int(slot_w * 0.64)))
    max_vol = max((x[5] for x in mc_candles), default=1.0) or 1.0

    for i, (_ts, o, h, l, c, v) in enumerate(mc_candles):
        cx = int(plot_l + (i + 0.5) * slot_w)
        is_up = c >= o
        col = EMERALD if is_up else CRIMSON
        v_col = EMERALD_DIM if is_up else CRIMSON_DIM

        # Фитиль
        draw.line([(cx, y_of(h)), (cx, y_of(l))], fill=col, width=2)
        # Тело свечи
        y_o, y_c = y_of(o), y_of(c)
        top_y, bot_y = min(y_o, y_c), max(y_o, y_c)
        if bot_y - top_y < 2:
            bot_y = top_y + 2
        x0 = cx - body_w // 2
        x1 = cx + body_w // 2
        draw.rectangle([x0, top_y, x1, bot_y], fill=col)

        # Бар объёма внизу
        vh = max(2, int((v / max_vol) * (vol_b - vol_t)))
        draw.rectangle([x0, vol_b - vh, x1, vol_b], fill=v_col)

    draw.line([(plot_l, vol_b), (plot_r, vol_b)], fill=BORDER, width=1)

    # Плавная трендовая EMA-9 поверх свечей
    ema_pts: list[tuple[int, int]] = []
    k_ema = 2.0 / 10.0
    ema_val = mc_candles[0][4]
    for i, item in enumerate(mc_candles):
        ema_val = item[4] * k_ema + ema_val * (1.0 - k_ema)
        cx = int(plot_l + (i + 0.5) * slot_w)
        ey = max(plot_t + 2, min(plot_b - 2, y_of(ema_val)))
        ema_pts.append((cx, ey))
    if len(ema_pts) >= 2:
        draw.line(ema_pts, fill=CYAN, width=2)

    # Золотая пунктирная линия входа китов (ENTRY) — либо закреплённый индикатор ▲/▼ если вход вне кадра
    entry_rect: tuple[int, int, int, int] | None = None
    if entry_mcap > 0.0:
        if y_min <= entry_mcap <= y_max:
            ye = y_of(entry_mcap)
            _draw_dashed_hline(draw, plot_l, plot_r, ye, GOLD, dash=9, gap=6, width=2)
            lbl = f"ENTRY {_fmt_compact_usd(entry_mcap)}"
            lw = int(draw.textlength(lbl, font=f_mono_sm))
            box_top = max(plot_t + 2, min(plot_b - 22, ye - 22))
            entry_rect = (plot_l + 6, box_top, plot_l + lw + 18, box_top + 19)
            draw.rounded_rectangle(
                list(entry_rect),
                radius=5,
                fill=(42, 31, 10),
                outline=GOLD,
                width=1,
            )
            draw.text((plot_l + 12, box_top + 2), lbl, font=f_mono_sm, fill=GOLD)
        else:
            arrow = "▼" if entry_mcap < y_min else "▲"
            lbl = f"{arrow} ENTRY {_fmt_compact_usd(entry_mcap)}"
            lw = int(draw.textlength(lbl, font=f_mono_sm))
            box_top = (plot_b - 23) if entry_mcap < y_min else (plot_t + 4)
            entry_rect = (plot_l + 6, box_top, plot_l + lw + 18, box_top + 19)
            draw.rounded_rectangle(
                list(entry_rect),
                radius=5,
                fill=(42, 31, 10),
                outline=GOLD,
                width=1,
            )
            draw.text((plot_l + 12, box_top + 2), lbl, font=f_mono_sm, fill=GOLD)

    # Маркеры экстремумов HI и LO на фитилях с защитой от наложений
    hi_idx = max(range(n), key=lambda idx: mc_candles[idx][2])
    lo_idx = min(range(n), key=lambda idx: mc_candles[idx][3])
    hi_c = mc_candles[hi_idx][2]
    lo_c = mc_candles[lo_idx][3]

    cx_hi = int(plot_l + (hi_idx + 0.5) * slot_w)
    y_hi = max(plot_t + 2, min(plot_b - 2, y_of(hi_c)))
    draw.ellipse([cx_hi - 2, y_hi - 2, cx_hi + 2, y_hi + 2], fill=TEXT_HI)

    hi_lbl = f"HI {_fmt_compact_usd(hi_c, high_precision=tight_span)}"
    hi_lw = int(draw.textlength(hi_lbl, font=f_mono_sm))
    hi_lx = max(plot_l + 6, min(plot_r - hi_lw - 6, cx_hi - hi_lw // 2))
    hi_ly = max(plot_t + 2, y_hi - 19)
    hi_rect = (hi_lx - 4, hi_ly - 1, hi_lx + hi_lw + 4, hi_ly + 15)
    if _rects_overlap(hi_rect, entry_rect):
        hi_lx = min(plot_r - hi_lw - 6, (entry_rect[2] if entry_rect else plot_l) + 10)
        hi_rect = (hi_lx - 4, hi_ly - 1, hi_lx + hi_lw + 4, hi_ly + 15)
        if _rects_overlap(hi_rect, entry_rect):
            hi_ly = min(plot_b - 18, (entry_rect[3] if entry_rect else plot_t) + 4)
            hi_rect = (hi_lx - 4, hi_ly - 1, hi_lx + hi_lw + 4, hi_ly + 15)
    draw.rounded_rectangle(list(hi_rect), radius=4, fill=PANEL)
    draw.text((hi_lx, hi_ly), hi_lbl, font=f_mono_sm, fill=TEXT_HI)

    if hi_c > lo_c * 1.005:
        cx_lo = int(plot_l + (lo_idx + 0.5) * slot_w)
        y_lo = max(plot_t + 2, min(plot_b - 2, y_of(lo_c)))
        draw.ellipse([cx_lo - 2, y_lo - 2, cx_lo + 2, y_lo + 2], fill=TEXT_MID)

        lo_lbl = f"LO {_fmt_compact_usd(lo_c, high_precision=tight_span)}"
        lo_lw = int(draw.textlength(lo_lbl, font=f_mono_sm))
        lo_lx = max(plot_l + 6, min(plot_r - lo_lw - 6, cx_lo - lo_lw // 2))
        lo_ly = min(plot_b - 17, y_lo + 5)
        lo_rect = (lo_lx - 4, lo_ly - 1, lo_lx + lo_lw + 4, lo_ly + 15)
        if _rects_overlap(lo_rect, entry_rect) or _rects_overlap(lo_rect, hi_rect):
            cand_lx = min(plot_r - lo_lw - 6, max(
                entry_rect[2] if _rects_overlap(lo_rect, entry_rect) and entry_rect else lo_lx,
                hi_rect[2] if _rects_overlap(lo_rect, hi_rect) else lo_lx,
            ) + 10)
            lo_lx = cand_lx
            lo_rect = (lo_lx - 4, lo_ly - 1, lo_lx + lo_lw + 4, lo_ly + 15)
            if _rects_overlap(lo_rect, entry_rect) or _rects_overlap(lo_rect, hi_rect):
                lo_ly = max(plot_t + 2, y_lo - 19)
                lo_rect = (lo_lx - 4, lo_ly - 1, lo_lx + lo_lw + 4, lo_ly + 15)
        draw.rounded_rectangle(list(lo_rect), radius=4, fill=PANEL)
        draw.text((lo_lx, lo_ly), lo_lbl, font=f_mono_sm, fill=TEXT_MID)

    # Ось времени HH:MM UTC по низу области объёмов
    time_indices: list[int] = []
    for raw_idx in (0, n // 3, (2 * n) // 3, n - 1):
        if raw_idx not in time_indices:
            time_indices.append(raw_idx)
    prev_tx_end = -1000
    for idx in time_indices:
        ts_val = mc_candles[idx][0]
        if ts_val <= 1_000_000_000:
            continue
        t_lbl = datetime.fromtimestamp(ts_val, tz=timezone.utc).strftime("%H:%M")
        cx = int(plot_l + (idx + 0.5) * slot_w)
        tw = int(draw.textlength(t_lbl, font=f_mono_sm))
        tx = max(plot_l, min(plot_r - tw, cx - tw // 2))
        if tx >= prev_tx_end + 18:
            draw.line([(cx, vol_b), (cx, vol_b + 4)], fill=TEXT_DIM, width=1)
            draw.text((tx, vol_b + 7), t_lbl, font=f_mono_sm, fill=TEXT_DIM)
            prev_tx_end = tx + tw

    # Текущая пилюля цены на оси Y справа (строго на y_of(cur_mcap))
    is_green_now = (cur_mcap >= entry_mcap) if entry_mcap > 0.0 else (mc_candles[-1][4] >= mc_candles[-1][1])
    pill_col = EMERALD if is_green_now else CRIMSON
    _draw_dashed_hline(draw, plot_l, plot_r, yc, pill_col, dash=3, gap=4, width=1)
    pill_txt = _fmt_compact_usd(cur_mcap, high_precision=tight_span)
    pill_l = plot_r + 6
    pill_r = W - 18
    draw.rounded_rectangle([pill_l, yc - 12, pill_r, yc + 12], radius=6, fill=pill_col)
    pill_txt_fit = _fit_text_width(draw, pill_txt, f_mono_sm, (pill_r - pill_l) - 10)
    draw.text((pill_l + 6, yc - 8), pill_txt_fit, font=f_mono_sm, fill=BG)

    # Вотермарка HEX // 00 в правом нижнем углу (ниже оси Y, не пересекается с HH:MM)
    wm_txt = "HEX // 00"
    wm_w = int(draw.textlength(wm_txt, font=f_mono_sm))
    draw.text((W - 20 - wm_w, vol_b + 7), wm_txt, font=f_mono_sm, fill=TEXT_DIM)

    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def render_token_splash_png(
    symbol: str,
    cur_mcap: float,
    liq_usd: float = 0.0,
    vol_h1: float = 0.0,
    entry_mcap: float = 0.0,
    pc_m5: float | None = None,
    pc_h1: float | None = None,
    buys_pct: int | None = None,
    buys: int = 0,
    sells: int = 0,
    age_min: float | None = None,
    network: str = "elysium",
) -> bytes | None:
    """Рендерит 960x480 Obsidian Pro-Terminal карточку запуска токена, когда OHLCV-свечей ещё < 4."""
    if not isinstance(cur_mcap, (int, float)) or not math.isfinite(cur_mcap) or cur_mcap <= 0.0:
        return None
    if not isinstance(liq_usd, (int, float)) or not math.isfinite(liq_usd) or liq_usd < 0.0:
        liq_usd = 0.0
    if not isinstance(vol_h1, (int, float)) or not math.isfinite(vol_h1) or vol_h1 < 0.0:
        vol_h1 = 0.0
    if not isinstance(entry_mcap, (int, float)) or not math.isfinite(entry_mcap) or entry_mcap < 0.0:
        entry_mcap = 0.0

    W, H = 960, 480
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([10, 10, W - 11, H - 11], radius=16, fill=BG, outline=BORDER, width=2)
    draw.rounded_rectangle([12, 12, W - 13, 72], radius=14, fill=PANEL)
    draw.rectangle([12, 58, W - 13, 73], fill=PANEL)

    f_title = _get_font("bold", 28)
    f_sub = _get_font("reg", 16)
    f_mono_lg = _get_font("mono", 24)
    f_mono_sm = _get_font("mono", 14)
    f_kpi_lbl = _get_font("reg", 13)
    f_kpi_val = _get_font("mono", 28)

    # Правый блок шапки: MC + изменение
    mc_str = _fmt_compact_usd(cur_mcap)
    pct_ref = pc_h1 if pc_h1 is not None else pc_m5
    pct_sfx = "1h" if pc_h1 is not None else "5m"
    pct_str = ""
    if pct_ref is not None and math.isfinite(pct_ref):
        pct_str = f"  {pct_ref:+.1f}% {pct_sfx}" if abs(pct_ref) < 1000.0 else f"  {pct_ref / 1000.0:+.1f}K% {pct_sfx}"
    pct_col = EMERALD if (pct_ref or 0.0) >= 0 else CRIMSON
    mc_w = int(draw.textlength(mc_str, font=f_mono_lg))
    pct_w = int(draw.textlength(pct_str, font=f_sub)) if pct_str else 0
    right_edge = W - 30
    right_start = right_edge - pct_w - mc_w

    if pct_str:
        draw.text((right_edge - pct_w, 32), pct_str, font=f_sub, fill=pct_col)
    draw.text((right_start, 26), mc_str, font=f_mono_lg, fill=TEXT_HI)

    raw_sym = f"${_clean_symbol_text(str(symbol or 'TOKEN').upper(), 12)}"
    max_sym_w = max(120, right_start - 30 - 90)
    sym_clean = _fit_text_width(draw, raw_sym, f_title, max_sym_w)
    draw.text((30, 24), sym_clean, font=f_title, fill=TEXT_HI)
    sym_w = int(draw.textlength(sym_clean, font=f_title))

    age_part = ""
    if age_min is not None and math.isfinite(age_min) and age_min >= 0.0:
        if age_min < 60.0:
            age_part = f"  ·  AGE {int(round(age_min))}m"
        else:
            age_part = f"  ·  AGE {age_min / 60.0:.1f}h"
    pill_x = 30 + sym_w + 14
    pill_w = _draw_chain_pill(draw, pill_x, 28, network, f_mono_sm, height=24)
    sub_x = pill_x + pill_w + 14
    avail_sub_w = right_start - 16 - sub_x
    if avail_sub_w >= 40:
        sub_cand = _fit_text_width(draw, f"LIVE POOL{age_part}", f_sub, avail_sub_w)
        draw.text((sub_x, 32), sub_cand, font=f_sub, fill=TEXT_MID)

    draw.line([(26, 74), (W - 26, 74)], fill=BORDER, width=1)

    # 3 KPI карточки: MARKET CAP / LIQUIDITY / 1H VOLUME
    tile_w = (W - 64 - 28) // 3
    liq_ratio = min(999.0, (liq_usd / cur_mcap) * 100.0) if cur_mcap > 0 else 0.0
    m5_s = f"{pc_m5:+.1f}%" if (pc_m5 is not None and math.isfinite(pc_m5)) else "-"
    h1_s = f"{pc_h1:+.1f}%" if (pc_h1 is not None and math.isfinite(pc_h1)) else "-"
    vol_sub_col = EMERALD if ((pc_h1 if pc_h1 is not None else pc_m5) or 0.0) >= 0 else CRIMSON
    if pc_m5 is None and pc_h1 is None:
        vol_sub_col = TEXT_MID

    tiles = [
        (
            "MARKET CAP",
            _fmt_compact_usd(cur_mcap),
            TEXT_HI,
            f"ENTRY {_fmt_compact_usd(entry_mcap)}" if entry_mcap > 0.0 else "LIVE ENTRY",
            GOLD,
        ),
        (
            "LIQUIDITY",
            _fmt_compact_usd(liq_usd),
            CYAN if liq_usd >= 12_000.0 else TEXT_HI,
            f"LIQ / MC {liq_ratio:.0f}%",
            TEXT_MID,
        ),
        (
            "1H VOLUME",
            _fmt_compact_usd(vol_h1),
            TEXT_HI,
            f"5M {m5_s}  ·  1H {h1_s}",
            vol_sub_col,
        ),
    ]
    for idx, (lbl, val, val_col, sub_t, sub_col) in enumerate(tiles):
        x0 = 32 + idx * (tile_w + 14)
        draw.rounded_rectangle([x0, 98, x0 + tile_w, 224], radius=12, fill=PANEL, outline=BORDER, width=1)
        draw.text((x0 + 20, 114), _fit_text_width(draw, lbl, f_kpi_lbl, tile_w - 36), font=f_kpi_lbl, fill=TEXT_DIM)
        draw.text((x0 + 20, 140), _fit_text_width(draw, val, f_kpi_val, tile_w - 36), font=f_kpi_val, fill=val_col)
        draw.text((x0 + 20, 188), _fit_text_width(draw, sub_t, f_mono_sm, tile_w - 36), font=f_mono_sm, fill=sub_col)

    # Панель ORDERFLOW PRESSURE + двуцветная векторная шкала Buy/Sell
    draw.rounded_rectangle([32, 246, W - 32, 364], radius=12, fill=PANEL, outline=BORDER, width=1)
    draw.text((52, 266), "ORDERFLOW PRESSURE", font=f_kpi_lbl, fill=TEXT_DIM)

    tot_tx = max(0, int(buys)) + max(0, int(sells))
    eff_pct = buys_pct
    if eff_pct is None and tot_tx > 0:
        eff_pct = int(round((int(buys) / tot_tx) * 100.0))

    bar_x0, bar_y0, bar_x1, bar_y1 = 52, 304, W - 52, 334
    bar_w = bar_x1 - bar_x0
    if eff_pct is not None:
        eff_pct = max(0, min(100, int(eff_pct)))
        b_cnt = max(0, int(buys or 0))
        s_cnt = max(0, int(sells or 0))
        r_txt = f"BUYS {eff_pct}%   ({b_cnt} / {s_cnt})"
        r_col = EMERALD if eff_pct >= 52 else (CRIMSON if eff_pct <= 45 else TEXT_HI)
        rw = int(draw.textlength(r_txt, font=f_mono_sm))
        draw.text((bar_x1 - rw, 265), r_txt, font=f_mono_sm, fill=r_col)

        draw.rounded_rectangle([bar_x0, bar_y0, bar_x1, bar_y1], radius=8, fill=CRIMSON_DIM)
        fill_w = max(8, min(bar_w, int((eff_pct / 100.0) * bar_w)))
        if eff_pct > 0:
            draw.rounded_rectangle([bar_x0, bar_y0, bar_x0 + fill_w, bar_y1], radius=8, fill=EMERALD)
        if eff_pct < 100 and (bar_w - fill_w) >= 8:
            draw.rounded_rectangle([bar_x0 + fill_w + 4, bar_y0, bar_x1, bar_y1], radius=8, fill=CRIMSON)
    else:
        r_txt = "WAITING FOR TRADES"
        rw = int(draw.textlength(r_txt, font=f_mono_sm))
        draw.text((bar_x1 - rw, 265), r_txt, font=f_mono_sm, fill=TEXT_DIM)
        draw.rounded_rectangle([bar_x0, bar_y0, bar_x1, bar_y1], radius=8, fill=GRID, outline=BORDER, width=1)

    # Нижняя строка статуса живого пула
    draw.line([(32, 392), (W - 32, 392)], fill=BORDER, width=1)
    draw.ellipse([34, 415, 44, 425], fill=EMERALD)
    stat_txt = "LIVE POOL  ·  CANDLESTICK CHART AUTO-SYNCS ON NEXT TICK"
    draw.text((54, 412), stat_txt, font=f_mono_sm, fill=TEXT_MID)
    wm_txt = "HEX // 00"
    wm_w = int(draw.textlength(wm_txt, font=f_mono_sm))
    draw.text((W - 32 - wm_w, 412), wm_txt, font=f_mono_sm, fill=TEXT_DIM)

    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def render_digest_card_png(
    date_str: str,
    digest: dict[str, Any],
    fomo_flow_24h: float = 0.0,
    active_whales_24h: int = 0,
    shadow_count: int = 0,
    devs_count: int = 0,
) -> bytes:
    """Рендерит утреннюю инфографику HEX // 00 DAILY REPORT (960x520) с бар-чартом монет дня и пульсом рынка."""
    W, H = 960, 520
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([10, 10, W - 11, H - 11], radius=16, fill=BG, outline=BORDER, width=2)

    f_title = _get_font("bold", 26)
    f_sub = _get_font("reg", 15)
    f_kpi_lbl = _get_font("reg", 13)
    f_kpi_val = _get_font("mono", 24)
    f_bar_sym = _get_font("bold", 17)
    f_bar_meta = _get_font("mono", 14)

    # Шапка с динамическим отступом (без нахлёста на Linux DejaVu)
    brand_txt = "HEX // 00"
    draw.text((32, 26), brand_txt, font=f_title, fill=TEXT_HI)
    brand_w = int(draw.textlength(brand_txt, font=f_title))
    draw.text((32 + brand_w + 18, 32), f"DAILY REPORT  ·  {date_str}", font=f_sub, fill=TEXT_MID)

    # 3 крупные чистые KPI-карточки (без воды про Приток FOMO)
    total = int(digest.get("total_tokens") or 0)
    green = int(digest.get("green_count") or 0)
    rugs = int(digest.get("rugs") or 0)
    try:
        avg_peak = float(digest.get("avg_peak_mult") or 0.0)
    except (TypeError, ValueError):
        avg_peak = 0.0
    if not math.isfinite(avg_peak) or avg_peak < 0.0:
        avg_peak = 0.0

    # Температура рынка по активности и качеству сигналов за 24ч
    if total >= 8 and avg_peak >= 2.0:
        temp_txt, temp_col, temp_bg = "HOT MARKET", EMERALD, (10, 44, 32)
    elif total >= 3:
        temp_txt, temp_col, temp_bg = "ACTIVE", GOLD, (46, 34, 12)
    else:
        temp_txt, temp_col, temp_bg = "QUIET", CYAN, (14, 34, 48)
    tw = int(draw.textlength(temp_txt, font=f_bar_meta))
    draw.rounded_rectangle([W - tw - 56, 26, W - 30, 54], radius=8, fill=temp_bg, outline=temp_col, width=1)
    draw.text((W - tw - 43, 32), temp_txt, font=f_bar_meta, fill=temp_col)

    kpis = [
        ("24H SIGNALS", str(total), TEXT_HI, CYAN),
        (
            "WIN / RUG",
            f"{green} / {rugs}",
            EMERALD if green >= rugs else CRIMSON,
            EMERALD if green >= rugs else CRIMSON,
        ),
        ("AVG PEAK", f"×{avg_peak:.1f}" if total else "-", GOLD if avg_peak >= 1.5 else TEXT_HI, GOLD),
    ]
    pm_sum = digest.get("pm_summary") if isinstance(digest.get("pm_summary"), dict) else None
    pm_w = int((pm_sum or {}).get("wins") or 0)
    pm_l = int((pm_sum or {}).get("losses") or 0)
    pm_o = int((pm_sum or {}).get("open") or 0)
    if (pm_w + pm_l) > 0:
        pm_val = f"{pm_w}W / {pm_l}L"
        pm_col = EMERALD if pm_w >= pm_l else CRIMSON
    elif pm_o > 0:
        pm_val = f"{pm_o} OPEN"
        pm_col = CYAN
    else:
        pm_val = "-"
        pm_col = TEXT_MID
    kpis.append(("POLYMARKET 7D", pm_val, pm_col, pm_col))

    tile_w = (W - 64 - 42) // 4
    for idx, (lbl, val, col, accent) in enumerate(kpis):
        x0 = 32 + idx * (tile_w + 14)
        draw.rounded_rectangle([x0, 74, x0 + tile_w, 150], radius=12, fill=PANEL, outline=BORDER, width=1)
        draw.rounded_rectangle([x0, 86, x0 + 4, 138], radius=2, fill=accent)
        draw.text((x0 + 16, 86), _fit_text_width(draw, lbl, f_kpi_lbl, tile_w - 28), font=f_kpi_lbl, fill=TEXT_DIM)
        draw.text((x0 + 16, 109), _fit_text_width(draw, val, f_kpi_val, tile_w - 28), font=f_kpi_val, fill=col)

    # Horizontal bar chart of Top-6 coins (sqrt scale prevents a single 40x+ outlier from flattening others)
    draw.text((32, 170), "TOP COINS (PEAK FROM ALERT)", font=f_kpi_lbl, fill=TEXT_DIM)
    runners = (digest.get("top_runners") or [])[:6]

    if runners:
        def _fin_float(v: Any, default: float = 0.0) -> float:
            try:
                f = float(v or 0.0)
                return f if math.isfinite(f) else default
            except (TypeError, ValueError):
                return default

        max_m = max([max(0.0, _fin_float(r.get("peak_mult"), 1.0)) for r in runners] + [2.0])
        sqrt_max = math.sqrt(max_m)
        bar_x0 = 248
        bar_max_w = 362
        sym_max_w = bar_x0 - 104
        for i, item in enumerate(runners):
            yy = 200 + i * 44
            ch_item = str(item.get("chain_id") or "elysium").strip().lower()
            raw_sym = f"${_clean_symbol_text(str(item.get('symbol') or 'TOKEN'), 10)}"
            sym = _fit_text_width(draw, raw_sym, f_bar_sym, sym_max_w)
            pm = max(0.0, _fin_float(item.get("peak_mult"), 1.0))
            em = max(0.0, _fin_float(item.get("entry_mcap"), 0.0))
            pk = max(0.0, _fin_float(item.get("peak_mcap"), 0.0))
            lm = max(0.0, _fin_float(item.get("last_mcap"), 0.0))
            is_rug = bool(item.get("is_rug"))

            bar_col = CRIMSON if is_rug else (GOLD if pm >= 2.5 else (EMERALD if pm >= 1.3 else TEXT_MID))
            _draw_chain_pill(draw, 32, yy + 5, ch_item, f_bar_meta, height=22)
            draw.text((92, yy + 6), sym, font=f_bar_sym, fill=TEXT_HI)

            # Подложка трека + sqrt-масштаб бара
            draw.rounded_rectangle([bar_x0, yy + 4, bar_x0 + bar_max_w, yy + 30], radius=7, fill=PANEL)
            ratio = math.sqrt(min(pm, max_m)) / max(sqrt_max, 1e-9)
            bw = max(18, int(ratio * bar_max_w))
            draw.rounded_rectangle([bar_x0, yy + 4, bar_x0 + bw, yy + 30], radius=7, fill=bar_col)

            # Текст справа от бара: для рага показываем entry → last (честное падение!)
            mult_lbl = f"×{pm:.1f}" + (" RUG" if is_rug else "")
            target_mc = lm if (is_rug and lm > 0.0) else pk
            mc_lbl = f"{_fmt_compact_usd(em)} → {_fmt_compact_usd(target_mc)}"

            mult_x = bar_x0 + bar_max_w + 16
            draw.text((mult_x, yy + 7), mult_lbl, font=f_bar_sym, fill=bar_col)
            mult_end = mult_x + int(draw.textlength(mult_lbl, font=f_bar_sym))

            mc_w = int(draw.textlength(mc_lbl, font=f_bar_meta))
            mc_x = max(mult_end + 12, W - 30 - mc_w)
            avail_mc_w = max(40, (W - 26) - mc_x)
            draw.text(
                (mc_x, yy + 9),
                _fit_text_width(draw, mc_lbl, f_bar_meta, avail_mc_w),
                font=f_bar_meta,
                fill=TEXT_MID,
            )
    else:
        draw.rounded_rectangle([32, 204, W - 32, 430], radius=12, fill=PANEL, outline=BORDER, width=1)
        empty_txt = "No signals in the last 24h"
        ew = int(draw.textlength(empty_txt, font=f_sub))
        draw.text((int((W - ew) / 2), 305), empty_txt, font=f_sub, fill=TEXT_MID)

    # Clean bottom footer with REAL per-chain breakdown across ALL chains
    draw.line([(32, H - 48), (W - 32, H - 48)], fill=BORDER, width=1)
    foot_r = "HEX // ORACLE"
    foot_rw = int(draw.textlength(foot_r, font=f_bar_meta))
    multi_d = digest.get("multichain") if isinstance(digest.get("multichain"), dict) else None
    elys_d = digest.get("elysium") if isinstance(digest.get("elysium"), dict) else None
    sol_d = digest.get("solana") if isinstance(digest.get("solana"), dict) else None
    evm_ext_d = digest.get("multichain_ext") if isinstance(digest.get("multichain_ext"), dict) else None
    evm_cnt = int((evm_ext_d or multi_d or {}).get("total_tokens") or 0)
    elys_cnt = int((elys_d or {}).get("total_tokens") or 0)
    sol_cnt = int((sol_d or {}).get("total_tokens") or 0)
    parts_foot: list[str] = []
    if evm_cnt > 0:
        parts_foot.append(f"EVM: {evm_cnt}")
    if sol_cnt > 0:
        parts_foot.append(f"SOL: {sol_cnt}")
    if elys_cnt > 0:
        parts_foot.append(f"ELYS: {elys_cnt}")
    foot_l = "  ·  ".join(parts_foot) if parts_foot else "ALL CHAINS · 24H REPORT"
    max_foot_l_w = (W - 32 - foot_rw) - 48
    draw.text((32, H - 35), _fit_text_width(draw, foot_l, f_bar_meta, max_foot_l_w), font=f_bar_meta, fill=TEXT_MID if parts_foot else TEXT_DIM)
    draw.text((W - 32 - foot_rw, H - 35), foot_r, font=f_bar_meta, fill=TEXT_DIM)

    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def _clean_quote_text(text: str, max_len: int = 360) -> str:
    """Оставляет ASCII/кириллицу/пунктуацию, поддерживаемые DejaVu Sans (убирает тофу и управляющие символы)."""
    out_chars: list[str] = []
    for ch in str(text or ""):
        cp = ord(ch)
        if (0x0020 <= cp <= 0x007E) or (0x00A0 <= cp <= 0x052F) or (0x2000 <= cp <= 0x22FF):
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
    cur = words[0]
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
            cur = w
    if not overflow:
        lines.append(cur)
    if overflow and lines:
        lines[-1] = _fit_text_width(draw, lines[-1] + "…", font, max_width)
    return (lines[:max_lines], overflow)


def render_callout_quote_card(
    *,
    symbol: str,
    chain_label: str,
    source_label: str,
    quote_text: str,
    handle: str,
    entry_mcap: float,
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
    """
    Obsidian Pro-Terminal callout card (960x540), unified with HEX // 00 Digest & Market Pulse.
    """
    W, H = 960, 540
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # Outer Obsidian shell matching Daily Digest & Market Pulse
    draw.rounded_rectangle([10, 10, W - 11, H - 11], radius=16, fill=BG, outline=BORDER, width=2)
    card_x0, card_y0, card_x1, card_y1 = 22, 22, W - 22, H - 22
    draw.rounded_rectangle([card_x0, card_y0, card_x1, card_y1], radius=14, fill=PANEL, outline=BORDER, width=1)

    accent = CRIMSON if is_flipper else (GOLD if is_pinned_vip else EMERALD)
    draw.rounded_rectangle([card_x0 + 1, card_y0 + 24, card_x0 + 7, card_y1 - 24], radius=3, fill=accent)

    f_hdr = _get_font("mono", 18)
    f_pill = _get_font("bold", 15)
    f_date = _get_font("mono", 16)
    f_handle = _get_font("bold", 24)
    f_meta = _get_font("reg", 17)
    f_lbl = _get_font("mono", 14)
    f_mc = _get_font("bold", 22)
    f_mult = _get_font("bold", 54)
    f_mono_av = _get_font("bold", 22)

    sym_clean = _clean_symbol_text(symbol, 16)
    chain_clean = _clean_symbol_text(chain_label, 14).upper()
    src_clean = _clean_symbol_text(source_label or "FOMO", 14).upper()
    handle_clean = _clean_symbol_text(str(handle or "trader").lstrip("@"), 24)
    date_s = date_label or datetime.now(timezone.utc).strftime("%b %d · %H:%M UTC").upper()

    hx = card_x0 + 36
    hy = card_y0 + 26
    card_kind = "CALLOUT" if is_real_quote else "ON-CHAIN SIGNAL"
    hdr_txt = f"{card_kind}  ·  ${sym_clean}  ·  {chain_clean}"
    draw.text((hx, hy), hdr_txt, font=f_hdr, fill=accent)
    hdr_w = int(draw.textlength(hdr_txt, font=f_hdr))

    pill_x0 = hx + hdr_w + 14
    pill_tw = int(draw.textlength(src_clean, font=f_pill))
    pill_bg = (10, 44, 32) if "PUMP" in src_clean else (14, 34, 48)
    pill_fg = EMERALD if "PUMP" in src_clean else CYAN
    if pill_x0 + pill_tw + 26 < card_x1 - 220:
        draw.rounded_rectangle([pill_x0, hy - 3, pill_x0 + pill_tw + 20, hy + 24], radius=7, fill=pill_bg, outline=pill_fg, width=1)
        draw.text((pill_x0 + 10, hy), src_clean, font=f_pill, fill=pill_fg)
        pill_x0 += pill_tw + 28

    if zone_badge:
        zb_txt = _clean_symbol_text(zone_badge, 10).upper()
        zb_fg, zb_bg = (EMERALD, (10, 44, 32)) if zb_txt == "EARLY" else (CRIMSON, (52, 16, 26))
        zb_w = int(draw.textlength(zb_txt, font=f_pill))
        if pill_x0 + zb_w + 22 < card_x1 - 210:
            draw.rounded_rectangle([pill_x0, hy - 3, pill_x0 + zb_w + 18, hy + 24], radius=7, fill=zb_bg, outline=zb_fg, width=1)
            draw.text((pill_x0 + 9, hy), zb_txt, font=f_pill, fill=zb_fg)
            pill_x0 += zb_w + 26

    if conv_tag:
        ct_txt = _clean_symbol_text(conv_tag, 12).upper()
        ct_w = int(draw.textlength(ct_txt, font=f_pill))
        if pill_x0 + ct_w + 22 < card_x1 - 210:
            draw.rounded_rectangle([pill_x0, hy - 3, pill_x0 + ct_w + 18, hy + 24], radius=7, fill=(46, 34, 12), outline=GOLD, width=1)
            draw.text((pill_x0 + 9, hy), ct_txt, font=f_pill, fill=GOLD)

    date_w = int(draw.textlength(date_s, font=f_date))
    draw.text((card_x1 - 30 - date_w, hy + 2), date_s, font=f_date, fill=TEXT_MID)

    draw.line([(hx, hy + 42), (card_x1 - 30, hy + 42)], fill=BORDER, width=1)

    stripped_q = re.sub(r"https?://\S+", "", str(quote_text or "")).strip()
    clean_q = _clean_quote_text(stripped_q, max_len=340)
    if not clean_q:
        clean_q = f"Smart entry detected on ${sym_clean}"
    quoted = f'"{clean_q}"' if is_real_quote else clean_q
    q_x = hx + 4
    q_y0 = hy + 68
    q_max_w = (card_x1 - 34) - q_x
    q_area_h = 240

    chosen_font = _get_font("bold", 26)
    chosen_lines: list[str] = [quoted]
    for sz in (34, 31, 28, 26, 24):
        cand_f = _get_font("bold", sz)
        lines, ov = _wrap_text_lines(draw, quoted, cand_f, q_max_w, max_lines=5)
        line_h = int(sz * 1.32)
        if not ov and len(lines) * line_h <= q_area_h:
            chosen_font = cand_f
            chosen_lines = lines
            break
        chosen_font = cand_f
        chosen_lines = lines

    try:
        sz_val = int(getattr(chosen_font, "size", 26))
    except Exception:
        sz_val = 26
    line_step = int(sz_val * 1.34)
    total_qh = len(chosen_lines) * line_step
    qy = q_y0 + max(0, (q_area_h - total_qh) // 2 - 8)
    for ln in chosen_lines:
        draw.text((q_x, qy), ln, font=chosen_font, fill=TEXT_HI)
        qy += line_step

    now_mc = float(cur_mcap if (cur_mcap is not None and cur_mcap > 0.0) else entry_mcap or 0.0)
    em = float(entry_mcap or 0.0)
    mult = (now_mc / em) if (em > 0.0 and now_mc > 0.0) else 1.0
    is_entry_flat = (em <= 0.0 or now_mc <= 0.0 or abs(mult - 1.0) < 0.02)
    mult_col = EMERALD if mult >= 1.05 else (CRIMSON if mult <= 0.95 else TEXT_HI)

    if sparkline_prices and len(sparkline_prices) >= 5:
        pts_raw = [float(p) for p in sparkline_prices if isinstance(p, (int, float)) and math.isfinite(p) and p > 0]
        if len(pts_raw) >= 5:
            sx0, sy0, sx1, sy1 = card_x1 - 240, card_y1 - 156, card_x1 - 36, card_y1 - 118
            lo, hi = min(pts_raw), max(pts_raw)
            span = (hi - lo) if hi > lo else max(hi * 0.05, 1e-9)
            poly: list[tuple[float, float]] = []
            n_p = len(pts_raw)
            for idx, val in enumerate(pts_raw):
                px = sx0 + (sx1 - sx0) * (idx / float(max(1, n_p - 1)))
                py = sy1 - (sy1 - sy0) * ((val - lo) / span)
                poly.append((px, py))
            sp_col = EMERALD if pts_raw[-1] >= pts_raw[0] else CRIMSON
            draw.line(poly, fill=sp_col, width=3)
            draw.ellipse([poly[-1][0] - 4, poly[-1][1] - 4, poly[-1][0] + 4, poly[-1][1] + 4], fill=sp_col)

    foot_y = card_y1 - 102
    draw.line([(hx, foot_y), (card_x1 - 30, foot_y)], fill=BORDER, width=1)

    av_cx, av_cy, av_r = hx + 28, foot_y + 44, 26
    draw.ellipse([av_cx - av_r, av_cy - av_r, av_cx + av_r, av_cy + av_r], fill=(26, 31, 44), outline=accent, width=2)
    mono = (handle_clean[:2] if len(handle_clean) >= 2 else handle_clean[:1]).upper() or "TR"
    mw = int(draw.textlength(mono, font=f_mono_av))
    draw.text((av_cx - mw // 2, av_cy - 13), mono, font=f_mono_av, fill=accent)

    tx = hx + 70
    disp_h = _fit_text_width(draw, f"@{handle_clean}", f_handle, 320)
    draw.text((tx, foot_y + 18), disp_h, font=f_handle, fill=TEXT_HI)

    meta_parts: list[str] = []
    if is_flipper:
        meta_parts.append("FLIPPER")
    elif is_pinned_vip:
        meta_parts.append("PINNED VIP")
    if buy_usd >= 100.0:
        meta_parts.append(f"IN {_fmt_compact_usd(buy_usd)}")
    if calls_count >= 8 and avg_mult > 0.0:
        meta_parts.append(f"avg x{avg_mult:.1f}")
    if rep_score != 0:
        meta_parts.append(f"REP {rep_score:+d}")
    meta_s = " · ".join(meta_parts) if meta_parts else "TRACKED TRADER"
    meta_col = CRIMSON if is_flipper else (GOLD if is_pinned_vip else TEXT_MID)
    draw.text((tx, foot_y + 52), _fit_text_width(draw, meta_s, f_meta, 360), font=f_meta, fill=meta_col)

    if is_entry_flat:
        tiles_data: list[tuple[str, str, tuple[int, int, int]]] = []
        if liq_usd > 0.0:
            tiles_data.append(("POOL LIQ", _fmt_compact_usd(liq_usd), CYAN))
        tiles_data.append(("ENTRY MCAP", _fmt_compact_usd(em or now_mc), TEXT_HI))
        rx = card_x1 - 26
        for t_lbl, t_val, t_col in reversed(tiles_data):
            tw_box = 166
            tx0 = rx - tw_box
            draw.rounded_rectangle([tx0, foot_y + 12, rx, foot_y + 78], radius=10, fill=BG, outline=BORDER, width=1)
            draw.rounded_rectangle([tx0, foot_y + 22, tx0 + 3, foot_y + 68], radius=2, fill=t_col)
            draw.text((tx0 + 14, foot_y + 21), t_lbl, font=f_lbl, fill=TEXT_DIM)
            draw.text((tx0 + 14, foot_y + 42), _fit_text_width(draw, t_val, f_mc, tw_box - 22), font=f_mc, fill=t_col)
            rx = tx0 - 12
    else:
        mult_txt = f"{mult:.1f}x"
        mult_w = max(124, int(draw.textlength(mult_txt, font=f_mult)) + 28)
        mx1 = card_x1 - 26
        mx0 = mx1 - mult_w
        m_bg = (10, 44, 32) if mult >= 1.05 else ((52, 16, 26) if mult <= 0.95 else BG)
        draw.rounded_rectangle([mx0, foot_y + 10, mx1, foot_y + 80], radius=10, fill=m_bg, outline=mult_col, width=1)
        mw_real = int(draw.textlength(mult_txt, font=f_mult))
        draw.text((mx0 + (mult_w - mw_real) // 2, foot_y + 16), mult_txt, font=f_mult, fill=mult_col)

        mc_rx = mx0 - 12
        mc_val_txt = f"{_fmt_compact_usd(em)} -> {_fmt_compact_usd(now_mc)}"
        mc_box_w = max(180, int(draw.textlength(mc_val_txt, font=f_mc)) + 30)
        mc_x0 = mc_rx - mc_box_w
        draw.rounded_rectangle([mc_x0, foot_y + 12, mc_rx, foot_y + 78], radius=10, fill=BG, outline=BORDER, width=1)
        draw.rounded_rectangle([mc_x0, foot_y + 22, mc_x0 + 3, foot_y + 68], radius=2, fill=mult_col)
        draw.text((mc_x0 + 14, foot_y + 21), "MARKET CAP", font=f_lbl, fill=TEXT_DIM)
        draw.text((mc_x0 + 14, foot_y + 42), mc_val_txt, font=f_mc, fill=TEXT_HI)

    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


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
    """
    Obsidian PNG-таблица LIVE TRADERS (960x580), Top-8 крупных читаемых строк.
    Колонки зависят от вкладки (top / vip / fade) — без мёртвых HOLD и REP 0.
    """
    W, H = 960, 580
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([10, 10, W - 11, H - 11], radius=16, fill=BG, outline=BORDER, width=2)

    title_up = _clean_symbol_text(tab_title or "TOP TRADERS", 20).upper()
    kind = str(tab_kind or "").strip().lower()
    if kind not in ("top", "vip", "fade"):
        if "FADE" in title_up or "FLIP" in title_up or "TOXIC" in title_up:
            kind = "fade"
        elif "VIP" in title_up and "TOP" not in title_up:
            kind = "vip"
        else:
            kind = "top"

    f_title = _get_font("bold", 28)
    f_sub = _get_font("reg", 17)
    f_pill = _get_font("bold", 15)
    f_kpi_lbl = _get_font("bold", 12)
    f_kpi_val = _get_font("mono", 22)
    f_hdr = _get_font("bold", 13)
    f_rank = _get_font("mono", 18)
    f_handle = _get_font("bold", 20)
    f_metric = _get_font("mono", 18)
    f_status = _get_font("bold", 13)
    f_foot = _get_font("reg", 13)

    brand_lt = "HEX // 00"
    draw.text((32, 22), brand_lt, font=f_title, fill=TEXT_HI)
    bw_lt = int(draw.textlength(brand_lt, font=f_title))
    draw.text((32 + bw_lt + 16, 29), "LIVE TRADERS", font=f_sub, fill=TEXT_MID)

    if kind == "fade":
        pill_col, pill_bg = CRIMSON, (52, 16, 26)
        default_mid_lbl, default_mid_val = "FLAGGED", str(len(rows or []))
    elif kind == "vip":
        pill_col, pill_bg = GOLD, (46, 34, 12)
        default_mid_lbl, default_mid_val = "PINNED VIP", str(int(pinned_count))
    else:
        pill_col, pill_bg = EMERALD, (10, 44, 32)
        default_mid_lbl, default_mid_val = "QUALIFIED", str(len(rows or []))

    pw = int(draw.textlength(title_up, font=f_pill))
    draw.rounded_rectangle([W - 32 - pw - 28, 23, W - 32, 55], radius=8, fill=pill_bg, outline=pill_col, width=1)
    draw.text((W - 32 - pw - 14, 29), title_up, font=f_pill, fill=pill_col)

    upd_s = updated_label or datetime.now(timezone.utc).strftime("%H:%M UTC")
    mid_lbl = (kpi_mid_label or default_mid_lbl).upper()
    mid_val = str(kpi_mid_value if kpi_mid_value != "" else default_mid_val)
    lt_kpis = [
        ("TRACKED", str(int(total_tracked)), CYAN),
        (mid_lbl, mid_val, pill_col),
        ("UPDATED", upd_s, EMERALD),
    ]
    kw = (W - 64 - 28) // 3
    for idx, (kl, kv, kc) in enumerate(lt_kpis):
        kx0 = 32 + idx * (kw + 14)
        draw.rounded_rectangle([kx0, 68, kx0 + kw, 126], radius=10, fill=PANEL, outline=BORDER, width=1)
        draw.rounded_rectangle([kx0, 78, kx0 + 4, 116], radius=2, fill=kc)
        draw.text((kx0 + 18, 76), kl, font=f_kpi_lbl, fill=TEXT_DIM)
        draw.text((kx0 + 18, 95), kv, font=f_kpi_val, fill=TEXT_HI)

    tx0, ty0, tx1, ty1 = 28, 140, W - 28, H - 42
    draw.rounded_rectangle([tx0, ty0, tx1, ty1], radius=12, fill=PANEL, outline=BORDER, width=1)

    c_idx = tx0 + 20
    c_trd = tx0 + 62
    c_m1 = tx0 + 440
    c_m2 = tx0 + 615
    c_sts = tx0 + 782
    sts_w = 94

    if kind == "vip":
        h1, h2 = "7D PNL", "BOT AVG"
    elif kind == "fade":
        h1, h2 = "2X RATE", "RUGS / FLIPS"
    else:
        h1, h2 = "2X RATE", "AVG PEAK"

    hdr_y = ty0 + 13
    draw.text((c_idx, hdr_y), "#", font=f_hdr, fill=TEXT_DIM)
    draw.text((c_trd, hdr_y), "TRADER", font=f_hdr, fill=TEXT_DIM)
    draw.text((c_m1, hdr_y), h1, font=f_hdr, fill=TEXT_DIM)
    draw.text((c_m2, hdr_y), h2, font=f_hdr, fill=TEXT_DIM)
    sw_h = int(draw.textlength("STATUS", font=f_hdr))
    draw.text((c_sts + (sts_w - sw_h) // 2, hdr_y), "STATUS", font=f_hdr, fill=TEXT_DIM)
    draw.line([(tx0 + 14, ty0 + 38), (tx1 - 14, ty0 + 38)], fill=BORDER, width=1)

    row_h = 43
    y = ty0 + 47
    shown = list(rows or [])[:8]
    if not shown:
        empty_s = "No traders in this view yet — auto-tracking live flow"
        ew = int(draw.textlength(empty_s, font=f_sub))
        draw.text((int((W - ew) / 2), ty0 + 195), empty_s, font=f_sub, fill=TEXT_DIM)
    else:
        for i, r in enumerate(shown, 1):
            if i % 2 == 0:
                draw.rounded_rectangle([tx0 + 10, y - 2, tx1 - 10, y + row_h - 5], radius=8, fill=(21, 24, 34))
            handle_s = _clean_symbol_text(str(r.get("handle") or "trader").lstrip("@"), 26)
            calls_v = int(r.get("calls") or 0)
            wins_2x = int(r.get("wins_2x") or 0)
            wr_pct = float(r.get("wr_pct") or 0.0)
            if wr_pct <= 0.0 and calls_v > 0 and wins_2x > 0:
                wr_pct = wins_2x * 100.0 / calls_v
            avg_v = float(r.get("avg_mult") or 0.0)
            rugs_v = int(r.get("rugs") or 0)
            flips_v = int(r.get("flips") or 0)
            pnl_v = float(r.get("pnl_7d") or r.get("pnl_30d") or 0.0)
            status_raw = _clean_symbol_text(str(r.get("status") or ""), 12).upper()
            is_vip_r = bool(r.get("is_vip")) or status_raw == "VIP"
            is_flip_r = bool(r.get("is_flipper")) or flips_v > 0 or status_raw == "FLIP"

            # Rank
            draw.text((c_idx, y + 8), str(i), font=f_rank, fill=TEXT_DIM)

            # Trader handle (unified multi-chain stats — no single-chain badge)
            max_handle_w = c_m1 - c_trd - 16
            disp_h = _fit_text_width(draw, f"@{handle_s}", f_handle, max(160, max_handle_w))
            draw.text((c_trd, y + 7), disp_h, font=f_handle, fill=TEXT_HI)

            # Tab-specific columns & status pill
            if kind == "vip":
                if abs(pnl_v) >= 100.0:
                    m1_txt = f"{'+' if pnl_v > 0 else '-'}{_fmt_compact_usd(abs(pnl_v))}"
                    m1_col = EMERALD if pnl_v > 0 else CRIMSON
                else:
                    m1_txt, m1_col = "—", TEXT_DIM
                if calls_v >= 1 and avg_v > 0.0:
                    m2_txt = f"{avg_v:.1f}x ({calls_v}c)"
                    m2_col = EMERALD if avg_v >= 2.2 else (TEXT_HI if avg_v >= 1.3 else TEXT_MID)
                elif calls_v > 0:
                    m2_txt = "1 call" if calls_v == 1 else f"{calls_v} calls"
                    m2_col = TEXT_MID
                else:
                    m2_txt, m2_col = "watching", TEXT_DIM
                if is_flip_r:
                    st_txt, st_col, st_bg = "FLIP", CRIMSON, (52, 16, 26)
                else:
                    st_txt, st_col, st_bg = "VIP", GOLD, (46, 34, 12)
            elif kind == "fade":
                if calls_v > 0:
                    m1_txt = f"{int(round(wr_pct))}% ({wins_2x}/{calls_v})"
                    m1_col = CRIMSON if wr_pct < 10.0 else (GOLD if wr_pct < 20.0 else TEXT_MID)
                else:
                    m1_txt, m1_col = "—", TEXT_DIM
                if flips_v > 0 and rugs_v > 0:
                    m2_txt, m2_col = f"{flips_v}f · {rugs_v}r", CRIMSON
                elif flips_v > 0:
                    m2_txt, m2_col = (f"{flips_v} flip" if flips_v == 1 else f"{flips_v} flips"), CRIMSON
                elif rugs_v > 0:
                    m2_txt, m2_col = (f"{rugs_v} rug" if rugs_v == 1 else f"{rugs_v} rugs"), CRIMSON
                else:
                    m2_txt, m2_col = "0 wins", TEXT_MID
                if is_flip_r:
                    st_txt, st_col, st_bg = "FLIP", CRIMSON, (52, 16, 26)
                elif rugs_v >= 2 or status_raw == "TOXIC":
                    st_txt, st_col, st_bg = "TOXIC", CRIMSON, (52, 16, 26)
                else:
                    st_txt, st_col, st_bg = "FADE", GOLD, (46, 34, 12)
            else:
                if calls_v > 0:
                    m1_txt = f"{int(round(wr_pct))}% ({wins_2x}/{calls_v})"
                    m1_col = EMERALD if wr_pct >= 35.0 else (TEXT_HI if wr_pct >= 20.0 else TEXT_MID)
                elif abs(pnl_v) >= 100.0:
                    m1_txt = f"{'+' if pnl_v > 0 else '-'}{_fmt_compact_usd(abs(pnl_v))}"
                    m1_col = EMERALD if pnl_v > 0 else CRIMSON
                else:
                    m1_txt, m1_col = "—", TEXT_DIM
                if avg_v > 0.0:
                    m2_txt = f"{avg_v:.2f}x"
                    m2_col = EMERALD if avg_v >= 2.5 else (GOLD if avg_v >= 1.8 else TEXT_HI)
                else:
                    m2_txt, m2_col = "—", TEXT_DIM
                if status_raw == "HOT" or (wr_pct >= 35.0 or avg_v >= 2.5):
                    st_txt, st_col, st_bg = "HOT", EMERALD, (10, 44, 32)
                elif is_vip_r and status_raw != "PROVEN":
                    st_txt, st_col, st_bg = "VIP", GOLD, (46, 34, 12)
                else:
                    st_txt, st_col, st_bg = "PROVEN", CYAN, (14, 34, 48)

            draw.text((c_m1, y + 8), _fit_text_width(draw, m1_txt, f_metric, c_m2 - c_m1 - 12), font=f_metric, fill=m1_col)
            draw.text((c_m2, y + 8), _fit_text_width(draw, m2_txt, f_metric, c_sts - c_m2 - 14), font=f_metric, fill=m2_col)

            draw.rounded_rectangle([c_sts, y + 6, c_sts + sts_w, y + 32], radius=7, fill=st_bg, outline=st_col, width=1)
            sw_real = int(draw.textlength(st_txt, font=f_status))
            draw.text((c_sts + (sts_w - sw_real) // 2, y + 11), st_txt, font=f_status, fill=st_col)
            y += row_h

    foot_l = "Auto-Ranked · All Chains · Public View"
    foot_r = "HEX // ORACLE"
    draw.text((32, H - 29), foot_l, font=f_foot, fill=TEXT_MID)
    rw = int(draw.textlength(foot_r, font=f_foot))
    draw.text((W - 32 - rw, H - 29), foot_r, font=f_foot, fill=TEXT_MID)

    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()


def render_market_pulse_png(
    *,
    slot_label: str,
    regime: dict[str, Any] | None = None,
    chain_vols: dict[str, float] | None = None,
    hl_coin_bias: dict[str, dict[str, Any]] | None = None,
    hl_liq_magnets: list[dict[str, Any]] | None = None,
    bot_token_signals: list[dict[str, Any]] | None = None,
    bot_pm_signals: list[dict[str, Any]] | None = None,
    velocity_plays: list[dict[str, Any]] | None = None,
    dip_plays: list[dict[str, Any]] | None = None,
    top_carry: dict[str, Any] | None = None,
    hot_narratives: list[tuple[str, int]] | None = None,
    pm_snapshots_count: int = 0,
) -> bytes:
    """Renders the Obsidian Pro-Terminal Market Pulse radar PNG (960x540)."""
    W, H = 960, 540
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([10, 10, W - 11, H - 11], radius=16, fill=BG, outline=BORDER, width=2)

    f_title = _get_font("bold", 26)
    f_sub = _get_font("reg", 15)
    f_sec = _get_font("bold", 12)
    f_lbl = _get_font("bold", 14)
    f_mono = _get_font("mono", 14)
    f_small = _get_font("reg", 13)

    # Header HUD bar
    draw.rounded_rectangle([12, 12, W - 13, 64], radius=14, fill=PANEL)
    draw.rectangle([12, 50, W - 13, 64], fill=PANEL)
    draw.line([(12, 64), (W - 13, 64)], fill=BORDER, width=1)
    brand = "HEX // 00"
    draw.text((32, 21), brand, font=f_title, fill=TEXT_HI)
    bw = int(draw.textlength(brand, font=f_title))
    draw.text((32 + bw + 18, 28), f"MARKET PULSE  ·  {slot_label}", font=f_sub, fill=TEXT_MID)

    reg_d = regime if isinstance(regime, dict) else {}
    reg_lbl = str(reg_d.get("label") or "CHOP").upper()[:18]
    reg_key = str(reg_d.get("color_key") or "cyan").lower()
    if reg_key == "emerald":
        rc, rbg = EMERALD, (10, 44, 32)
    elif reg_key == "crimson":
        rc, rbg = CRIMSON, (52, 16, 26)
    elif reg_key == "gold":
        rc, rbg = GOLD, (46, 34, 12)
    else:
        rc, rbg = CYAN, (14, 34, 48)
    rw = int(draw.textlength(reg_lbl, font=f_mono))
    draw.rounded_rectangle([W - rw - 56, 24, W - 30, 52], radius=8, fill=rbg, outline=rc, width=1)
    draw.text((W - rw - 43, 30), reg_lbl, font=f_mono, fill=rc)

    # 2x2 Panel Grid
    pad = 32
    gap = 16
    pw = (W - 2 * pad - gap) // 2
    ph1 = 192
    y_row1 = 72
    y_row2 = y_row1 + ph1 + gap
    ph2 = H - 52 - y_row2

    # --- Panel 1 (Top Left): Chain Rotation ---
    px1 = pad
    draw.rounded_rectangle([px1, y_row1, px1 + pw, y_row1 + ph1], radius=12, fill=PANEL, outline=BORDER, width=1)
    draw.rounded_rectangle([px1 + 14, y_row1 + 14, px1 + 18, y_row1 + 28], radius=2, fill=CYAN)
    draw.text((px1 + 26, y_row1 + 14), "CHAIN ROTATION (24H TRENDING VOL)", font=f_sec, fill=TEXT_DIM)
    cvols = chain_vols if isinstance(chain_vols, dict) else {}
    tot_v = sum(max(0.0, float(v or 0.0)) for v in cvols.values())
    ordered_c = sorted(
        [
            ("SOL", float(cvols.get("SOL") or 0.0)),
            ("BASE", float(cvols.get("BASE") or 0.0)),
            ("BSC", float(cvols.get("BSC") or 0.0)),
            ("ETH", float(cvols.get("ETH") or 0.0)),
        ],
        key=lambda x: x[1],
        reverse=True,
    )
    chain_cols = {"SOL": EMERALD, "BASE": CYAN, "BSC": GOLD, "ETH": (167, 139, 250)}
    for idx, (clbl, cv) in enumerate(ordered_c):
        yy = y_row1 + 48 + idx * 34
        sh = (cv / tot_v) if tot_v > 0.0 else 0.0
        col = chain_cols.get(clbl, EMERALD)
        draw.text((px1 + 18, yy + 2), clbl, font=f_lbl, fill=TEXT_HI)
        bx0 = px1 + 78
        bmw = pw - 210
        draw.rounded_rectangle([bx0, yy + 4, bx0 + bmw, yy + 20], radius=5, fill=BG)
        bar_w = max(8, int(round(sh * bmw))) if cv > 0 else 0
        if bar_w > 0:
            draw.rounded_rectangle([bx0, yy + 4, bx0 + bar_w, yy + 20], radius=5, fill=col)
        meta = f"{int(round(sh * 100)):>2d}%  {_fmt_compact_usd(cv)}" if tot_v > 0 else "—"
        draw.text((bx0 + bmw + 12, yy + 2), meta, font=f_mono, fill=TEXT_MID)

    # --- Panel 2 (Top Right): HL Top-40 Whale Bias ---
    px2 = pad + pw + gap
    draw.rounded_rectangle([px2, y_row1, px2 + pw, y_row1 + ph1], radius=12, fill=PANEL, outline=BORDER, width=1)
    draw.rounded_rectangle([px2 + 14, y_row1 + 14, px2 + 18, y_row1 + 28], radius=2, fill=EMERALD)
    draw.text((px2 + 26, y_row1 + 14), "HL TOP-40 WHALE BIAS", font=f_sec, fill=TEXT_DIM)
    hb = hl_coin_bias if isinstance(hl_coin_bias, dict) else {}
    shown_hb = 0
    for coin in ("BTC", "ETH", "SOL", "HYPE"):
        rec = hb.get(coin)
        if not isinstance(rec, dict) or shown_hb >= 3:
            continue
        lu = max(0.0, float(rec.get("long_usd") or 0.0))
        su = max(0.0, float(rec.get("short_usd") or 0.0))
        tot = lu + su
        if tot <= 0.0:
            continue
        yy = y_row1 + 52 + shown_hb * 44
        l_pct = lu / tot
        dom_col = EMERALD if lu >= su else CRIMSON
        dom_txt = f"{int(round(l_pct * 100))}% L" if lu >= su else f"{int(round((1.0 - l_pct) * 100))}% S"
        draw.text((px2 + 18, yy), coin, font=f_lbl, fill=TEXT_HI)
        draw.text((px2 + 78, yy), f"{dom_txt}  ·  {_fmt_compact_usd(tot)}", font=f_mono, fill=dom_col)
        bx0 = px2 + 18
        bmw = pw - 36
        draw.rounded_rectangle([bx0, yy + 22, bx0 + bmw, yy + 32], radius=4, fill=CRIMSON)
        lw = int(round(l_pct * bmw))
        if lw > 4:
            draw.rounded_rectangle([bx0, yy + 22, bx0 + lw, yy + 32], radius=4, fill=EMERALD)
        shown_hb += 1
    if shown_hb == 0:
        draw.text((px2 + 18, y_row1 + 88), "No whale snapshot loaded yet", font=f_small, fill=TEXT_DIM)

    # --- Panel 3 (Bottom Left): Whale Liq Magnets ---
    draw.rounded_rectangle([px1, y_row2, px1 + pw, y_row2 + ph2], radius=12, fill=PANEL, outline=BORDER, width=1)
    draw.text((px1 + 18, y_row2 + 14), "WHALE LIQ MAGNETS (CLOSEST CLUSTERS)", font=f_sec, fill=TEXT_DIM)
    mags = [m for m in (hl_liq_magnets or []) if isinstance(m, dict)][:3]
    if mags:
        for idx, m in enumerate(mags):
            yy = y_row2 + 48 + idx * 46
            coin = str(m.get("coin") or "").upper()
            side = str(m.get("side") or "SHORT").upper()
            ntl = float(m.get("notional") or 0.0)
            liq_px = float(m.get("liq_px") or 0.0)
            dist = float(m.get("dist_pct") or 0.0)
            sc = CRIMSON if side == "SHORT" else EMERALD
            px_s = f"${liq_px:,.0f}" if liq_px >= 100 else (f"${liq_px:,.2f}" if liq_px >= 1 else f"${liq_px:.4f}")
            arrow = "+" if side == "SHORT" else "-"
            draw.rounded_rectangle([px1 + 18, yy + 2, px1 + 23, yy + 30], radius=2, fill=sc)
            draw.text((px1 + 32, yy + 2), f"${coin}  {side}S", font=f_lbl, fill=TEXT_HI)
            draw.text((px1 + 32, yy + 20), f"{_fmt_compact_usd(ntl)} liq @ {px_s}", font=f_small, fill=TEXT_MID)
            d_txt = f"{arrow}{dist:.1f}%"
            dw = int(draw.textlength(d_txt, font=f_mono))
            draw.rounded_rectangle([px1 + pw - dw - 34, yy + 4, px1 + pw - 16, yy + 28], radius=6, fill=BG, outline=sc, width=1)
            draw.text((px1 + pw - dw - 25, yy + 8), d_txt, font=f_mono, fill=sc)
    else:
        draw.text((px1 + 18, y_row2 + 86), "No whale liq clusters within 35%", font=f_small, fill=TEXT_DIM)

    # --- Panel 4 (Bottom Right): Bot Top Signals (24H) & Carry ---
    draw.rounded_rectangle([px2, y_row2, px2 + pw, y_row2 + ph2], radius=12, fill=PANEL, outline=BORDER, width=1)
    draw.rounded_rectangle([px2 + 14, y_row2 + 14, px2 + 18, y_row2 + 28], radius=2, fill=GOLD)
    draw.text((px2 + 26, y_row2 + 14), "BOT TOP SIGNALS (24H) & CARRY", font=f_sec, fill=TEXT_DIM)
    py = y_row2 + 46
    tok_sigs = [x for x in (bot_token_signals or []) if isinstance(x, dict)][:2]
    pm_sigs = [x for x in (bot_pm_signals or []) if isinstance(x, dict)][: max(0, 2 - len(tok_sigs))]
    for it in tok_sigs:
        sym = _clean_symbol_text(str(it.get("symbol") or ""), 10)
        ch = str(it.get("chain") or "").upper()
        pm = float(it.get("peak_mult") or 0.0)
        lbl_s = f"${sym} ({ch})" if ch else f"${sym}"
        draw.rounded_rectangle([px2 + 18, py + 2, px2 + 64, py + 22], radius=4, fill=(10, 44, 32), outline=EMERALD, width=1)
        draw.text((px2 + 24, py + 4), "CALL", font=f_sec, fill=EMERALD)
        draw.text((px2 + 74, py + 2), _fit_text_width(draw, lbl_s, f_lbl, 200), font=f_lbl, fill=TEXT_HI)
        rtxt = f"x{pm:.1f}"
        rcol = EMERALD if pm >= 2.0 else GOLD
        rw2 = int(draw.textlength(rtxt, font=f_mono))
        draw.text((px2 + pw - 18 - rw2, py + 2), rtxt, font=f_mono, fill=rcol)
        py += 38
    for it in pm_sigs:
        title_s = str(it.get("title") or "").strip()
        out_s = str(it.get("outcome") or "Yes").strip()[:10]
        cents = int(round(float(it.get("entry_px") or 0.0) * 100.0))
        usd_s = _fmt_compact_usd(float(it.get("usd") or 0.0))
        draw.rounded_rectangle([px2 + 18, py + 2, px2 + 54, py + 22], radius=4, fill=(14, 34, 48), outline=CYAN, width=1)
        draw.text((px2 + 26, py + 4), "PM", font=f_sec, fill=CYAN)
        rtxt = f"{out_s} {cents}c · {usd_s}"
        rw2 = int(draw.textlength(rtxt, font=f_mono))
        max_tw = max(100, pw - 104 - rw2)
        draw.text((px2 + 64, py + 2), _fit_text_width(draw, title_s, f_small, max_tw), font=f_small, fill=TEXT_HI)
        draw.text((px2 + pw - 18 - rw2, py + 2), rtxt, font=f_mono, fill=CYAN)
        py += 38
    if isinstance(top_carry, dict) and float(top_carry.get("spread_apr") or 0.0) >= 20.0:
        draw.line([(px2 + 18, y_row2 + ph2 - 52), (px2 + pw - 18, y_row2 + ph2 - 52)], fill=BORDER, width=1)
        cc = str(top_carry.get("coin") or "").upper()
        apr = float(top_carry.get("spread_apr") or 0.0)
        sv = str(top_carry.get("short_v") or "")
        lv = str(top_carry.get("long_v") or "")
        draw.text((px2 + 18, y_row2 + ph2 - 38), f"TOP CARRY: ${cc}  ({sv}/{lv})", font=f_small, fill=TEXT_MID)
        atxt = f"{apr:.0f}% APR"
        aw = int(draw.textlength(atxt, font=f_mono))
        draw.text((px2 + pw - 18 - aw, y_row2 + ph2 - 40), atxt, font=f_mono, fill=GOLD)
    elif not tok_sigs and not pm_sigs:
        draw.text((px2 + 18, y_row2 + 86), "Quiet tape — no verified 24h breakouts yet", font=f_small, fill=TEXT_DIM)

    # Footer
    draw.line([(32, H - 44), (W - 32, H - 44)], fill=BORDER, width=1)
    foot_bits: list[str] = []
    if hot_narratives:
        nar_s = "  ·  ".join(f"{n} ({cnt})" for n, cnt in hot_narratives[:3])
        foot_bits.append(f"Narratives: {nar_s}")
    if pm_snapshots_count > 0:
        foot_bits.append(f"PM: {int(pm_snapshots_count)} mkts")
    foot_l = "   |   ".join(foot_bits) if foot_bits else "HEX // 00 PRO-TERMINAL RADAR"
    draw.text((32, H - 30), _fit_text_width(draw, foot_l, f_small, W - 210), font=f_small, fill=TEXT_MID)
    foot_r = "HEX // ORACLE"
    frw = int(draw.textlength(foot_r, font=f_mono))
    draw.text((W - 32 - frw, H - 31), foot_r, font=f_mono, fill=TEXT_DIM)

    buf = io.BytesIO()
    img.save(buf, format="PNG", compress_level=1)
    return buf.getvalue()
