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
                timeout=1.5,
            )
            if r.status_code != 200:
                return [], ""
            raw_ohlcv = (((r.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
            candles = _parse_ohlcv_rows(raw_ohlcv)
            if len(candles) < 4 and agg != 1 and allow_fallback:
                # Фоллбэк на 1m если 5m/15m ещё мало свечей (только при фоновых обновлениях!)
                r2 = await client.get(
                    GECKOTERMINAL_OHLCV_URL.format(network=net, pool=pool, timeframe="minute"),
                    params={"aggregate": 1, "limit": 48, "currency": "usd"},
                    timeout=1.8,
                )
                if r2.status_code == 200:
                    raw_ohlcv2 = (((r2.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                    candles = _parse_ohlcv_rows(raw_ohlcv2)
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
    try:
        c_rows, t_lbl = await asyncio.shield(task)
        return [list(c) for c in c_rows], t_lbl
    finally:
        if _OHLCV_INFLIGHT.get(cache_k) is task and task.done():
            _OHLCV_INFLIGHT.pop(cache_k, None)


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
    # Если свечи плоские / неликвидные — отдаём None, чтобы показалась чёткая Splash Card вместо тёмной пустоты
    candle_lo_chk = min(x[3] for x in mc_candles)
    candle_hi_chk = max(x[2] for x in mc_candles)
    uniq_closes = len({round(x[4], 12) for x in mc_candles})
    if uniq_closes <= 2:
        return None
    if candle_lo_chk > 0.0 and ((candle_hi_chk - candle_lo_chk) / candle_lo_chk) < 0.002 and vol_h1 < 2500.0:
        return None

    W, H = 960, 480
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # Внешняя тонкая рамка терминала + мягкая верхняя HUD-панель
    draw.rounded_rectangle([10, 10, W - 11, H - 11], radius=16, fill=BG, outline=BORDER, width=2)
    draw.rounded_rectangle([12, 12, W - 13, 68], radius=14, fill=PANEL)
    draw.rectangle([12, 54, W - 13, 69], fill=PANEL)

    # Верхний HUD-бар с динамической защитой от коллизий (DejaVu Linux vs Segoe/Arial)
    f_title = _get_font("bold", 28)
    f_sub = _get_font("reg", 16)
    f_mono_lg = _get_font("mono", 24)
    f_mono_sm = _get_font("mono", 14)

    # Сначала считаем правый блок (текущая капа + 1h%), чтобы точно знать доступную ширину слева
    mc_str = _fmt_compact_usd(cur_mcap)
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
        ("24H SIGNALS", str(total), TEXT_HI),
        ("GREEN / RUGS", f"{green} / {rugs}", EMERALD if green >= rugs else CRIMSON),
        ("AVG PEAK", f"×{avg_peak:.1f}" if total else "-", GOLD if avg_peak >= 1.5 else TEXT_HI),
    ]
    tile_w = (W - 64 - 28) // 3
    for idx, (lbl, val, col) in enumerate(kpis):
        x0 = 32 + idx * (tile_w + 14)
        draw.rounded_rectangle([x0, 74, x0 + tile_w, 150], radius=12, fill=PANEL, outline=BORDER, width=1)
        draw.text((x0 + 18, 86), _fit_text_width(draw, lbl, f_kpi_lbl, tile_w - 32), font=f_kpi_lbl, fill=TEXT_DIM)
        draw.text((x0 + 18, 109), _fit_text_width(draw, val, f_kpi_val, tile_w - 32), font=f_kpi_val, fill=col)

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
