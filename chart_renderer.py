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

logger = logging.getLogger("hex-oracle")

GECKOTERMINAL_OHLCV_URL = (
    "https://api.geckoterminal.com/api/v2/networks/{network}/pools/{pool}/ohlcv/{timeframe}"
)
_VALID_EVM_POOL_RE = re.compile(r"^0x(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_VALID_SOL_POOL_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

# X Terminal Dark Palette — crisp, calm, high-contrast, ZERO AI-slop neon strips
BG = (0, 0, 0)               # #000000 X pure black canvas
PANEL = (22, 24, 28)         # #16181C X elevated surface
PANEL_ALT = (29, 32, 38)     # subtle zebra row
BORDER = (47, 51, 54)        # #2F3336 X hairline divider
GRID = (28, 31, 35)          # subtle chart gridline
TEXT_HI = (231, 233, 234)    # #E7E9EA X primary text
TEXT_MID = (139, 152, 165)   # #8B98A5 secondary
TEXT_DIM = (113, 118, 123)   # #71767B muted
X_BLUE = (29, 155, 240)      # #1D9BF0 X accent
EMERALD = (0, 208, 132)      # #00D084 Rick/BasedBot bull candle
EMERALD_DIM = (11, 58, 43)   # soft bull volume tint
CRIMSON = (244, 33, 46)      # #F4212E X/Rick bear candle
CRIMSON_DIM = (68, 22, 26)   # soft bear volume tint
GOLD = (255, 212, 0)         # #FFD400 entry line / highlight
CYAN = X_BLUE                # unified X accent

_FONT_CACHE: dict[tuple[str, int], ImageFont.FreeTypeFont | ImageFont.ImageFont] = {}

_BOLD_FONT_PATHS = [
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
    "/System/Library/Fonts/Supplemental/DIN Alternate Bold.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]
_REG_FONT_PATHS = [
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
]
_MONO_FONT_PATHS = [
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


def _clean_symbol_text(text: str, max_len: int) -> str:
    out_chars: list[str] = []
    for ch in str(text or ""):
        cp = ord(ch)
        if (0x0020 <= cp <= 0x007E) or (0x00A0 <= cp <= 0x052F) or (0x2000 <= cp <= 0x22FF):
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
        raw = [10.0 ** (log_lo + (log_hi - log_lo) * i / max(1, count - 1)) for i in range(count)]
        nice: list[float] = []
        for v in raw:
            mag = 10.0 ** math.floor(math.log10(max(v, 1e-9)))
            step = mag * (0.5 if v / mag < 2.0 else (1.0 if v / mag < 5.0 else 2.5))
            rv = round(v / step) * step
            if lo * 1.02 <= rv <= hi * 0.98 and (not nice or abs(rv - nice[-1]) / max(nice[-1], 1e-9) > 0.08):
                nice.append(rv)
        return nice or raw[1:-1]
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


def _finalize_ss(img_hi: Image.Image, target_w: int, target_h: int) -> bytes:
    out = img_hi.resize((target_w, target_h), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    out.save(buf, format="PNG", compress_level=3)
    return buf.getvalue()


def _parse_ohlcv_rows(raw_rows: Any) -> list[list[float]]:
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
        out.append([ts, o, max(h, o, c), min(l, o, c), c, max(0.0, v)])
    return out


_OHLCV_CACHE: dict[str, tuple[float, list[list[float]], str]] = {}
_OHLCV_INFLIGHT: dict[str, asyncio.Task[Any]] = {}

_GECKO_NETWORK_SLUGS = {
    "ethereum": "eth", "eth": "eth",
    "base": "base",
    "bsc": "bsc", "bnb": "bsc",
    "solana": "solana", "sol": "solana",
}
_CHART_NETWORK_LABELS = {
    "solana": "SOL", "sol": "SOL",
    "base": "BASE",
    "ethereum": "ETH", "eth": "ETH",
    "bsc": "BSC", "bnb": "BSC",
}
_CHAIN_COLORS = {
    "bsc": (243, 186, 47),
    "bnb": (243, 186, 47),
    "base": X_BLUE,
    "ethereum": (129, 140, 248),
    "eth": (129, 140, 248),
    "solana": EMERALD,
    "sol": EMERALD,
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
) -> int:
    lbl, col = _chain_pill_style(network)
    tw = int(draw.textlength(lbl, font=font))
    pw = max(int(height * 2.0), tw + int(height * 0.72))
    bg_tint = (col[0] // 7 + 14, col[1] // 7 + 14, col[2] // 7 + 16)
    draw.rounded_rectangle([x, y, x + pw, y + height], radius=height // 4, fill=bg_tint, outline=col, width=2)
    bbox = draw.textbbox((0, 0), lbl, font=font)
    th = bbox[3] - bbox[1]
    draw.text((x + (pw - tw) // 2, y + (height - th) // 2 - bbox[1]), lbl, font=font, fill=col)
    return pw


def _gecko_network_slug(network: str) -> str:
    return _GECKO_NETWORK_SLUGS.get(str(network or "solana").strip().lower(), "solana")


async def fetch_elysium_ohlcv(
    client: httpx.AsyncClient,
    pool_address: str,
    age_min: float = 0.0,
    network: str = "solana",
    allow_fallback: bool = False,
) -> tuple[list[list[float]], str]:
    """
    Fetches real OHLCV candles from GeckoTerminal ($0, max 1 fast fallback for ultra-low latency).
    TF selection (Rick/BasedBot style): <60m -> 1m, 1h-6h -> 5m, 6h-24h -> 15m, >24h -> 1h.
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

    if age_min <= 0.0 or age_min < 60.0:
        tf_kind, agg, tf_label = "minute", 1, "1m"
    elif age_min < 360.0:
        tf_kind, agg, tf_label = "minute", 5, "5m"
    elif age_min < 1440.0:
        tf_kind, agg, tf_label = "minute", 15, "15m"
    else:
        tf_kind, agg, tf_label = "hour", 1, "1h"

    cache_k = f"{net}:{pool}:{tf_kind}:{agg}"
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
                GECKOTERMINAL_OHLCV_URL.format(network=net, pool=pool, timeframe=tf_kind),
                params={"aggregate": agg, "limit": 48, "currency": "usd"},
                timeout=2.6,
            )
            candles: list[list[float]] = []
            if r.status_code == 200:
                raw_ohlcv = (((r.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                candles = _parse_ohlcv_rows(raw_ohlcv)
            if len(candles) < 4 and (allow_fallback or (tf_kind == "minute" and agg >= 5)):
                fb_kind, fb_agg, fb_lbl = ("minute", 1, "1m") if tf_kind == "minute" else ("minute", 15, "15m")
                r2 = await client.get(
                    GECKOTERMINAL_OHLCV_URL.format(network=net, pool=pool, timeframe=fb_kind),
                    params={"aggregate": fb_agg, "limit": 48, "currency": "usd"},
                    timeout=2.2,
                )
                if r2.status_code == 200:
                    raw2 = (((r2.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                    c2 = _parse_ohlcv_rows(raw2)
                    if len(c2) >= 4:
                        candles = c2
                        eff_tf = fb_lbl
            if len(candles) < 4:
                return [], ""
            out_c = candles[-48:]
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

    # Snap rightmost candle close to live MC when within 0.75x..1.35x so chart aligns with header & caption
    if 0.75 <= (cur_mcap / last_c_mc) <= 1.35:
        ts_l, o_l, h_l, l_l, _c_l, v_l = mc_candles[-1]
        mc_candles[-1] = [ts_l, o_l, max(h_l, cur_mcap), min(l_l, cur_mcap), cur_mcap, v_l]

    # Continuity stitching: connect flat/1-trade opens to previous close (within 15%) for Rick/BasedBot fullness
    for i in range(1, len(mc_candles)):
        prev_c = mc_candles[i - 1][4]
        _ts, o, h, l, c, v = mc_candles[i]
        if prev_c > 0.0 and abs(o - c) / max(c, 1e-9) < 0.008:
            if abs(prev_c - o) / max(prev_c, 1e-9) <= 0.15:
                o = prev_c
                h = max(h, o, c)
                l = min(l, o, c)
                mc_candles[i] = [_ts, o, h, l, c, v]

    # 2x supersampled canvas (1920x960 -> 960x480)
    W, H = 1920, 960
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # Subtle X-style rounded container (single 2px hairline, zero neon glow)
    draw.rounded_rectangle([12, 12, W - 13, H - 13], radius=28, fill=BG, outline=BORDER, width=2)
    draw.line([(48, 134), (W - 48, 134)], fill=BORDER, width=2)

    f_title = _get_font("bold", 54)
    f_sub = _get_font("reg", 30)
    f_mono_lg = _get_font("mono", 48)
    f_mono = _get_font("mono", 26)
    f_mono_sm = _get_font("mono", 24)

    # Right header: MC (+ entry delta if moved >=5%)
    mc_str = _fmt_compact_usd(cur_mcap)
    entry_ratio = (cur_mcap / entry_mcap) if (entry_mcap > 0.0 and abs(cur_mcap - entry_mcap) / entry_mcap >= 0.05) else 0.0
    if entry_ratio >= 1.2:
        delta_str, delta_col = f"  ×{entry_ratio:.1f}", EMERALD
    elif entry_ratio >= 1.05:
        delta_str, delta_col = f"  +{int(round((entry_ratio - 1.0) * 100))}%", EMERALD
    elif 0.0 < entry_ratio <= 0.95:
        delta_str, delta_col = f"  {int(round((entry_ratio - 1.0) * 100))}%", CRIMSON
    else:
        delta_str, delta_col = "", TEXT_MID

    mc_w = int(draw.textlength(mc_str, font=f_mono_lg))
    d_w = int(draw.textlength(delta_str, font=f_mono)) if delta_str else 0
    right_edge = W - 54
    right_start = right_edge - d_w - mc_w
    draw.text((right_start, 46), mc_str, font=f_mono_lg, fill=TEXT_HI)
    if delta_str:
        draw.text((right_edge - d_w, 58), delta_str, font=f_mono, fill=delta_col)

    # Left header: $TICKER · CHAIN pill · TF · LIQ · AGE (ZERO 1h% / BUYS% clutter!)
    raw_sym = f"${_clean_symbol_text(str(symbol or 'TOKEN').upper(), 12)}"
    sym_clean = _fit_text_width(draw, raw_sym, f_title, max(220, right_start - 260))
    draw.text((54, 42), sym_clean, font=f_title, fill=TEXT_HI)
    sym_w = int(draw.textlength(sym_clean, font=f_title))
    pill_x = 54 + sym_w + 24
    pill_w = _draw_chain_pill(draw, pill_x, 50, network, f_mono_sm, height=44)
    sub_x = pill_x + pill_w + 24
    avail_sub_w = right_start - 28 - sub_x
    if avail_sub_w >= 80:
        bits = [tf_label]
        if liq_usd > 0.0:
            bits.append(f"Liq {_fmt_compact_usd(liq_usd)}")
        age_s = _fmt_age_short(age_min)
        if age_s:
            bits.append(age_s)
        sub_txt = _fit_text_width(draw, "  ·  ".join(bits), f_sub, avail_sub_w)
        draw.text((sub_x, 56), sub_txt, font=f_sub, fill=TEXT_DIM)

    # Plot geometry (generous space for wide Rick/BasedBot candles)
    plot_l, plot_r = 52, W - 214
    plot_t, plot_b = 172, H - 200
    vol_t, vol_b = H - 176, H - 78
    plot_w = plot_r - plot_l
    plot_h = plot_b - plot_t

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
    wick_lo_cap = max(raw_lo, b_lo - b_span * 1.4)
    wick_hi_cap = min(raw_hi, b_hi + b_span * 1.4)
    clipped_hi = raw_hi > wick_hi_cap * 1.005
    clipped_lo = raw_lo < wick_lo_cap * 0.995

    lo_val = wick_lo_cap
    hi_val = wick_hi_cap
    # Only expand Y-axis slightly for cur_mcap (never >35% distortion!)
    if lo_val * 0.72 <= cur_mcap <= hi_val * 1.35:
        lo_val = min(lo_val, cur_mcap)
        hi_val = max(hi_val, cur_mcap)
    # Only expand Y-axis for entry_mcap if reasonably close (otherwise draw pinned edge arrow!)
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

    # Crisp subtle horizontal grid + human-rounded Y ticks
    ticks = _nice_ticks(y_min, y_max, count=5, use_log=use_log)
    for val in ticks:
        yy = y_of(val)
        if yy < plot_t + 10 or yy > plot_b - 10:
            continue
        draw.line([(plot_l, yy), (plot_r, yy)], fill=GRID, width=2)
        if abs(yy - yc) >= 44:
            draw.text((plot_r + 22, yy - 13), _fmt_compact_usd(val, high_precision=tight_span), font=f_mono_sm, fill=TEXT_DIM)

    # Subtle vertical time gridlines
    n = len(mc_candles)
    eff_slots = max(n, 20)
    slot_w = plot_w / eff_slots
    start_slot = eff_slots - n  # right-align short launches (like TradingView/Rick!)
    body_w = max(14, min(72, int(slot_w * 0.74)))
    if body_w % 2 == 1:
        body_w += 1  # even width centers symmetrically on cx
    wick_w = 3
    min_body_h = 8  # crisp >=4px visible body at 1x!

    time_indices = []
    for raw_i in (0, n // 3, (2 * n) // 3, n - 1):
        if 0 <= raw_i < n and raw_i not in time_indices:
            time_indices.append(raw_i)
    for idx in time_indices:
        cx_t = int(plot_l + (start_slot + idx + 0.5) * slot_w)
        draw.line([(cx_t, plot_t), (cx_t, plot_b)], fill=GRID, width=1)

    # Draw thick Rick/BasedBot candles + clean soft volume histogram
    max_vol = max((x[5] for x in mc_candles), default=1.0) or 1.0
    for i, (_ts, o, h, l, c, v) in enumerate(mc_candles):
        cx = int(plot_l + (start_slot + i + 0.5) * slot_w)
        is_up = c >= o
        col = EMERALD if is_up else CRIMSON
        v_col = EMERALD_DIM if is_up else CRIMSON_DIM

        yh = y_of(min(h, y_max))
        yl = y_of(max(l, y_min))
        draw.line([(cx, yh), (cx, yl)], fill=col, width=wick_w)

        y_o, y_c = y_of(o), y_of(c)
        top_y, bot_y = min(y_o, y_c), max(y_o, y_c)
        if (bot_y - top_y) < min_body_h:
            mid_y = (top_y + bot_y) // 2
            top_y = mid_y - min_body_h // 2
            bot_y = top_y + min_body_h
        x0 = cx - body_w // 2
        x1 = cx + body_w // 2
        rad = min(5, max(2, body_w // 8))
        draw.rounded_rectangle([x0, top_y, x1, bot_y], radius=rad, fill=col)

        # Volume bar
        vh = max(4, int((v / max_vol) * (vol_b - vol_t)))
        draw.rounded_rectangle([x0, vol_b - vh, x1, vol_b], radius=2, fill=v_col)

    draw.line([(plot_l, vol_b), (plot_r, vol_b)], fill=BORDER, width=2)

    # Entry dashed line (or pinned edge badge if outside Y window)
    entry_rect: tuple[int, int, int, int] | None = None
    if entry_mcap > 0.0:
        if y_min <= entry_mcap <= y_max:
            ye = y_of(entry_mcap)
            _draw_dashed_hline(draw, plot_l, plot_r, ye, GOLD, dash=14, gap=10, width=3)
            lbl = f"ENTRY {_fmt_compact_usd(entry_mcap)}"
            lw = int(draw.textlength(lbl, font=f_mono_sm))
            box_top = max(plot_t + 4, min(plot_b - 42, ye - 44))
            entry_rect = (plot_l + 10, box_top, plot_l + lw + 34, box_top + 36)
            draw.rounded_rectangle(list(entry_rect), radius=8, fill=(38, 32, 8), outline=GOLD, width=2)
            draw.text((plot_l + 22, box_top + 5), lbl, font=f_mono_sm, fill=GOLD)
        else:
            arrow = "▼" if entry_mcap < y_min else "▲"
            lbl = f"{arrow} ENTRY {_fmt_compact_usd(entry_mcap)}"
            lw = int(draw.textlength(lbl, font=f_mono_sm))
            box_top = (plot_b - 44) if entry_mcap < y_min else (plot_t + 8)
            entry_rect = (plot_l + 10, box_top, plot_l + lw + 34, box_top + 36)
            draw.rounded_rectangle(list(entry_rect), radius=8, fill=(38, 32, 8), outline=GOLD, width=2)
            draw.text((plot_l + 22, box_top + 5), lbl, font=f_mono_sm, fill=GOLD)

    # Crisp HI / LO markers (display true raw_hi / raw_lo with clip indicator if wick clipped!)
    hi_idx = max(range(n), key=lambda idx: mc_candles[idx][2])
    lo_idx = min(range(n), key=lambda idx: mc_candles[idx][3])
    hi_c = mc_candles[hi_idx][2]
    lo_c = mc_candles[lo_idx][3]
    cx_hi = int(plot_l + (start_slot + hi_idx + 0.5) * slot_w)
    y_hi = max(plot_t + 4, min(plot_b - 4, y_of(hi_c)))
    hi_lbl = f"{'▲ ' if clipped_hi else ''}HI {_fmt_compact_usd(hi_c, high_precision=tight_span)}"
    hi_lw = int(draw.textlength(hi_lbl, font=f_mono_sm))
    hi_lx = max(plot_l + 10, min(plot_r - hi_lw - 10, cx_hi - hi_lw // 2))
    hi_ly = max(plot_t + 4, y_hi - 38)
    hi_rect = (hi_lx - 10, hi_ly - 2, hi_lx + hi_lw + 10, hi_ly + 32)
    if _rects_overlap(hi_rect, entry_rect):
        hi_lx = min(plot_r - hi_lw - 14, (entry_rect[2] if entry_rect else plot_l) + 20)
        hi_rect = (hi_lx - 10, hi_ly - 2, hi_lx + hi_lw + 10, hi_ly + 32)
    draw.rounded_rectangle(list(hi_rect), radius=6, fill=PANEL)
    draw.text((hi_lx, hi_ly + 2), hi_lbl, font=f_mono_sm, fill=TEXT_HI)

    if hi_c > lo_c * 1.008:
        cx_lo = int(plot_l + (start_slot + lo_idx + 0.5) * slot_w)
        y_lo = max(plot_t + 4, min(plot_b - 4, y_of(lo_c)))
        lo_lbl = f"{'▼ ' if clipped_lo else ''}LO {_fmt_compact_usd(lo_c, high_precision=tight_span)}"
        lo_lw = int(draw.textlength(lo_lbl, font=f_mono_sm))
        lo_lx = max(plot_l + 10, min(plot_r - lo_lw - 10, cx_lo - lo_lw // 2))
        lo_ly = min(plot_b - 34, y_lo + 10)
        lo_rect = (lo_lx - 10, lo_ly - 2, lo_lx + lo_lw + 10, lo_ly + 32)
        if not _rects_overlap(lo_rect, entry_rect) and not _rects_overlap(lo_rect, hi_rect):
            draw.rounded_rectangle(list(lo_rect), radius=6, fill=PANEL)
            draw.text((lo_lx, lo_ly + 2), lo_lbl, font=f_mono_sm, fill=TEXT_MID)

    # Time axis HH:MM UTC
    wm_txt = "HEX // ORACLE"
    wm_w = int(draw.textlength(wm_txt, font=f_mono_sm))
    wm_x = W - 40 - wm_w
    prev_tx_end = -1000
    for idx in time_indices:
        ts_val = mc_candles[idx][0]
        if ts_val <= 1_000_000_000:
            continue
        t_lbl = datetime.fromtimestamp(ts_val, tz=timezone.utc).strftime("%H:%M")
        cx = int(plot_l + (start_slot + idx + 0.5) * slot_w)
        tw = int(draw.textlength(t_lbl, font=f_mono_sm))
        tx = max(plot_l, min(plot_r - tw, cx - tw // 2))
        if tx >= prev_tx_end + 36 and (tx + tw) <= wm_x - 36:
            draw.line([(cx, vol_b), (cx, vol_b + 8)], fill=TEXT_DIM, width=2)
            draw.text((tx, vol_b + 16), t_lbl, font=f_mono_sm, fill=TEXT_DIM)
            prev_tx_end = tx + tw

    # Live right-axis MC pill
    is_green_now = (cur_mcap >= entry_mcap) if entry_mcap > 0.0 else (mc_candles[-1][4] >= mc_candles[-1][1])
    pill_col = EMERALD if is_green_now else CRIMSON
    _draw_dashed_hline(draw, plot_l, plot_r, yc, pill_col, dash=6, gap=8, width=2)
    pill_txt = _fmt_compact_usd(cur_mcap, high_precision=tight_span)
    pill_l, pill_r = plot_r + 14, W - 36
    draw.rounded_rectangle([pill_l, yc - 22, pill_r, yc + 22], radius=10, fill=pill_col)
    pt_fit = _fit_text_width(draw, pill_txt, f_mono_sm, (pill_r - pill_l) - 20)
    ptw = int(draw.textlength(pt_fit, font=f_mono_sm))
    draw.text((pill_l + (pill_r - pill_l - ptw) // 2, yc - 13), pt_fit, font=f_mono_sm, fill=BG)

    draw.text((wm_x, vol_b + 16), wm_txt, font=f_mono_sm, fill=TEXT_DIM)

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
    """X Terminal Dark Daily Report (1920x1160 -> 960x580 crisp PNG): 4 clean KPI cells + Top-8 calls."""
    _ = (fomo_flow_24h, active_whales_24h, shadow_count, devs_count)
    W, H = 1920, 1160
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([12, 12, W - 13, H - 13], radius=28, fill=BG, outline=BORDER, width=2)

    f_title = _get_font("bold", 50)
    f_sub = _get_font("reg", 28)
    f_kpi_lbl = _get_font("bold", 22)
    f_kpi_val = _get_font("mono", 46)
    f_sym = _get_font("bold", 30)
    f_mono = _get_font("mono", 26)
    f_small = _get_font("reg", 24)

    draw.text((64, 48), "HEX // ORACLE", font=f_title, fill=TEXT_HI)
    bw = int(draw.textlength("HEX // ORACLE", font=f_title))
    draw.text((64 + bw + 32, 60), f"DAILY REPORT · {date_str}", font=f_sub, fill=TEXT_DIM)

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
        ("24H CALLS", str(total), TEXT_HI),
        ("WIN / RUG", f"{green} / {rugs}", EMERALD if green >= rugs else CRIMSON),
        ("AVG PEAK", f"×{avg_peak:.1f}" if total else "—", TEXT_HI),
        ("POLYMARKET 7D", pm_val, pm_col),
    ]
    kw = (W - 128 - 72) // 4
    for idx, (lbl, val, col) in enumerate(kpis):
        x0 = 64 + idx * (kw + 24)
        draw.rounded_rectangle([x0, 140, x0 + kw, 286], radius=20, fill=PANEL, outline=BORDER, width=2)
        draw.text((x0 + 32, 166), lbl, font=f_kpi_lbl, fill=TEXT_DIM)
        draw.text((x0 + 32, 208), _fit_text_width(draw, val, f_kpi_val, kw - 60), font=f_kpi_val, fill=col)

    draw.text((64, 326), "TOP 24H CALLS  ·  PEAK FROM ALERT", font=f_kpi_lbl, fill=TEXT_DIM)
    runners = [
        r for r in (digest.get("top_runners") or [])
        if str(r.get("chain_id") or r.get("chain") or "").lower() not in ("elysium", "ely", "")
    ][:8]

    if runners:
        max_m = max([max(0.0, float(r.get("peak_mult") or 1.0)) for r in runners] + [2.0])
        sqrt_max = math.sqrt(max_m)
        bar_x0, bar_max_w = 468, 760
        for i, item in enumerate(runners):
            yy = 374 + i * 82
            if i % 2 == 1:
                draw.rounded_rectangle([54, yy - 8, W - 54, yy + 64], radius=14, fill=PANEL)
            ch_item = str(item.get("chain_id") or "solana").lower()
            sym = _fit_text_width(draw, f"${_clean_symbol_text(str(item.get('symbol') or 'TOKEN'), 11)}", f_sym, 260)
            pm = max(0.0, float(item.get("peak_mult") or 1.0))
            em = max(0.0, float(item.get("entry_mcap") or 0.0))
            pk = max(0.0, float(item.get("peak_mcap") or 0.0))
            lm = max(0.0, float(item.get("last_mcap") or 0.0))
            is_rug = bool(item.get("is_rug"))
            bar_col = CRIMSON if is_rug else (EMERALD if pm >= 1.5 else X_BLUE)
            _draw_chain_pill(draw, 68, yy + 10, ch_item, f_small, height=36)
            draw.text((178, yy + 11), sym, font=f_sym, fill=TEXT_HI)

            draw.rounded_rectangle([bar_x0, yy + 12, bar_x0 + bar_max_w, yy + 44], radius=10, fill=PANEL_ALT)
            bw_bar = max(28, int((math.sqrt(min(pm, max_m)) / max(sqrt_max, 1e-9)) * bar_max_w))
            draw.rounded_rectangle([bar_x0, yy + 12, bar_x0 + bw_bar, yy + 44], radius=10, fill=bar_col)

            m_lbl = f"×{pm:.1f}" + (" RUG" if is_rug else "")
            draw.text((bar_x0 + bar_max_w + 30, yy + 11), m_lbl, font=f_sym, fill=bar_col)
            target_mc = lm if (is_rug and lm > 0.0) else pk
            mc_lbl = f"{_fmt_compact_usd(em)} → {_fmt_compact_usd(target_mc)}"
            mc_w = int(draw.textlength(mc_lbl, font=f_mono))
            draw.text((W - 68 - mc_w, yy + 14), mc_lbl, font=f_mono, fill=TEXT_MID)
    else:
        draw.rounded_rectangle([64, 380, W - 64, 980], radius=24, fill=PANEL, outline=BORDER, width=2)
        ew = int(draw.textlength("No signals in the last 24h", font=f_sub))
        draw.text(((W - ew) // 2, 660), "No signals in the last 24h", font=f_sub, fill=TEXT_DIM)

    draw.line([(64, H - 96), (W - 64, H - 96)], fill=BORDER, width=2)
    sol_cnt = int(((digest.get("solana") or {}).get("total_tokens")) or 0)
    evm_cnt = int(((digest.get("multichain") or digest.get("multichain_ext") or {}).get("total_tokens")) or 0)
    foot_l = f"SOL {sol_cnt}  ·  EVM {evm_cnt}  ·  ACTIVE CHAINS: SOL · BASE · BSC · ETH"
    draw.text((64, H - 64), foot_l, font=f_small, fill=TEXT_DIM)
    frw = int(draw.textlength("HEX // ORACLE", font=f_mono))
    draw.text((W - 64 - frw, H - 66), "HEX // ORACLE", font=f_mono, fill=TEXT_DIM)

    return _finalize_ss(img, 960, 580)


def _clean_quote_text(text: str, max_len: int = 360) -> str:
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
    """Legacy quote card updated to X Terminal Dark 2x supersampled design."""
    _ = (source_label, is_pinned_vip, rep_score, sparkline_prices, zone_badge, conv_tag)
    W, H = 1920, 1080
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([12, 12, W - 13, H - 13], radius=28, fill=BG, outline=BORDER, width=2)
    draw.rounded_rectangle([44, 44, W - 44, H - 44], radius=24, fill=PANEL, outline=BORDER, width=2)

    f_hdr = _get_font("mono", 30)
    f_q = _get_font("bold", 48)
    f_h = _get_font("bold", 38)
    f_meta = _get_font("mono", 28)

    sym_clean = _clean_symbol_text(symbol, 16)
    ch_clean = _clean_symbol_text(chain_label, 12).upper()
    h_clean = _clean_symbol_text(str(handle or "wallet").lstrip("@"), 24)
    date_s = date_label or datetime.now(timezone.utc).strftime("%b %d · %H:%M UTC").upper()
    draw.text((96, 92), f"${sym_clean}  ·  {ch_clean}", font=f_hdr, fill=X_BLUE)
    dw = int(draw.textlength(date_s, font=f_hdr))
    draw.text((W - 96 - dw, 92), date_s, font=f_hdr, fill=TEXT_DIM)
    draw.line([(96, 152), (W - 96, 152)], fill=BORDER, width=2)

    clean_q = _clean_quote_text(re.sub(r"https?://\S+", "", str(quote_text or "")), max_len=520)
    q_txt = f'"{clean_q}"' if (is_real_quote and clean_q) else (clean_q or f"Signal on ${sym_clean}")
    lines, _ = _wrap_text_lines(draw, q_txt, f_q, W - 192, max_lines=7)
    qy = 220
    for ln in lines:
        draw.text((96, qy), ln, font=f_q, fill=TEXT_HI)
        qy += 68

    draw.line([(96, H - 220), (W - 96, H - 220)], fill=BORDER, width=2)
    draw.text((96, H - 170), f"@{h_clean}", font=f_h, fill=CRIMSON if is_flipper else TEXT_HI)
    now_mc = float(cur_mcap if (cur_mcap and cur_mcap > 0) else entry_mcap or 0.0)
    bits = []
    if buy_usd >= 100:
        bits.append(f"IN {_fmt_compact_usd(buy_usd)}")
    if calls_count >= 3 and avg_mult > 0:
        bits.append(f"avg ×{avg_mult:.1f}")
    if liq_usd > 0:
        bits.append(f"Liq {_fmt_compact_usd(liq_usd)}")
    if bits:
        draw.text((96, H - 114), "  ·  ".join(bits), font=f_meta, fill=TEXT_DIM)
    mc_lbl = f"{_fmt_compact_usd(entry_mcap)} → {_fmt_compact_usd(now_mc)}" if (entry_mcap > 0 and abs(now_mc - entry_mcap) / max(entry_mcap, 1) >= 0.05) else _fmt_compact_usd(now_mc)
    mw = int(draw.textlength(mc_lbl, font=f_h))
    draw.text((W - 96 - mw, H - 156), mc_lbl, font=f_h, fill=EMERALD if now_mc >= entry_mcap else CRIMSON)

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
    """X Terminal Dark LIVE TRADERS board (1920x1160 -> 960x580 crisp PNG) — Proven / Active / Fade."""
    W, H = 1920, 1160
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([12, 12, W - 13, H - 13], radius=28, fill=BG, outline=BORDER, width=2)

    title_up = _clean_symbol_text(tab_title or "PROVEN", 20).upper()
    kind = str(tab_kind or "").strip().lower()
    if kind not in ("top", "vip", "fade"):
        kind = "fade" if any(x in title_up for x in ("FADE", "FLIP", "TOXIC")) else ("vip" if ("ACTIVE" in title_up or "VIP" in title_up) else "top")

    f_title = _get_font("bold", 50)
    f_sub = _get_font("reg", 28)
    f_kpi_lbl = _get_font("bold", 22)
    f_kpi_val = _get_font("mono", 42)
    f_hdr = _get_font("bold", 24)
    f_row = _get_font("bold", 34)
    f_mono = _get_font("mono", 30)
    f_pill = _get_font("bold", 24)
    f_foot = _get_font("reg", 24)

    draw.text((64, 48), "HEX // ORACLE", font=f_title, fill=TEXT_HI)
    bw = int(draw.textlength("HEX // ORACLE", font=f_title))
    draw.text((64 + bw + 28, 60), "LIVE TRADERS", font=f_sub, fill=TEXT_DIM)

    tab_col = CRIMSON if kind == "fade" else (X_BLUE if kind == "vip" else EMERALD)
    display_tab = {"top": "PROVEN", "vip": "ACTIVE", "fade": "FADE"}.get(kind, title_up)
    pw = int(draw.textlength(display_tab, font=f_pill))
    draw.rounded_rectangle([W - 64 - pw - 48, 48, W - 64, 102], radius=14, fill=PANEL, outline=tab_col, width=2)
    draw.text((W - 64 - pw - 24, 61), display_tab, font=f_pill, fill=tab_col)

    upd_s = updated_label or datetime.now(timezone.utc).strftime("%H:%M UTC")
    mid_lbl = (kpi_mid_label or ("FLAGGED" if kind == "fade" else ("ACTIVE" if kind == "vip" else "PROVEN"))).upper()
    mid_val = str(kpi_mid_value if kpi_mid_value != "" else (len(rows or []) if kind != "vip" else max(len(rows or []), int(pinned_count))))
    kw = (W - 128 - 48) // 3
    for idx, (kl, kv, kc) in enumerate([("TRACKED", str(int(total_tracked)), TEXT_HI), (mid_lbl, mid_val, tab_col), ("UPDATED", upd_s, TEXT_HI)]):
        x0 = 64 + idx * (kw + 24)
        draw.rounded_rectangle([x0, 136, x0 + kw, 250], radius=18, fill=PANEL, outline=BORDER, width=2)
        draw.text((x0 + 32, 158), kl, font=f_kpi_lbl, fill=TEXT_DIM)
        draw.text((x0 + 32, 192), kv, font=f_kpi_val, fill=kc)

    tx0, ty0, tx1, ty1 = 56, 280, W - 56, H - 84
    draw.rounded_rectangle([tx0, ty0, tx1, ty1], radius=22, fill=PANEL, outline=BORDER, width=2)
    c_idx, c_trd, c_m1, c_m2, c_sts = tx0 + 36, tx0 + 112, tx0 + 870, tx0 + 1230, tx0 + 1545
    h1, h2 = ("7D PNL", "BOT AVG") if kind == "vip" else (("2X WR", "RUGS / FLIPS") if kind == "fade" else ("2X WR", "AVG PEAK"))
    draw.text((c_idx, ty0 + 26), "#", font=f_hdr, fill=TEXT_DIM)
    draw.text((c_trd, ty0 + 26), "WALLET", font=f_hdr, fill=TEXT_DIM)
    draw.text((c_m1, ty0 + 26), h1, font=f_hdr, fill=TEXT_DIM)
    draw.text((c_m2, ty0 + 26), h2, font=f_hdr, fill=TEXT_DIM)
    draw.text((c_sts + 36, ty0 + 26), "TIER", font=f_hdr, fill=TEXT_DIM)
    draw.line([(tx0 + 28, ty0 + 74), (tx1 - 28, ty0 + 74)], fill=BORDER, width=2)

    shown = list(rows or [])[:8]
    if not shown:
        es = "Building verified track record across active chains"
        ew = int(draw.textlength(es, font=f_sub))
        draw.text(((W - ew) // 2, ty0 + 380), es, font=f_sub, fill=TEXT_DIM)
    else:
        row_h = 86
        y = ty0 + 92
        for i, r in enumerate(shown, 1):
            if i % 2 == 0:
                draw.rounded_rectangle([tx0 + 18, y - 6, tx1 - 18, y + row_h - 14], radius=12, fill=PANEL_ALT)
            h_s = _clean_symbol_text(str(r.get("handle") or "trader").lstrip("@"), 26)
            calls_v, w2 = int(r.get("calls") or 0), int(r.get("wins_2x") or 0)
            wr_pct = float(r.get("wr_pct") or 0.0)
            if wr_pct <= 0.0 and calls_v > 0 and w2 > 0:
                wr_pct = w2 * 100.0 / calls_v
            avg_v, rugs_v, flips_v = float(r.get("avg_mult") or 0.0), int(r.get("rugs") or 0), int(r.get("flips") or 0)
            pnl_v = float(r.get("pnl_7d") or r.get("pnl_30d") or 0.0)

            draw.text((c_idx, y + 18), str(i), font=f_mono, fill=TEXT_DIM)
            draw.text((c_trd, y + 16), _fit_text_width(draw, f"@{h_s}", f_row, c_m1 - c_trd - 32), font=f_row, fill=TEXT_HI)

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

            draw.text((c_m1, y + 18), m1_t, font=f_mono, fill=m1_c)
            draw.text((c_m2, y + 18), m2_t, font=f_mono, fill=m2_c)
            draw.rounded_rectangle([c_sts, y + 12, c_sts + 178, y + 60], radius=12, fill=BG, outline=st_c, width=2)
            sw = int(draw.textlength(st_t, font=f_pill))
            draw.text((c_sts + (178 - sw) // 2, y + 22), st_t, font=f_pill, fill=st_c)
            y += row_h

    draw.text((64, H - 56), "Performance-Earned Tiers  ·  SOL · BASE · BSC · ETH", font=f_foot, fill=TEXT_DIM)
    frw = int(draw.textlength("HEX // ORACLE", font=f_foot))
    draw.text((W - 64 - frw, H - 56), "HEX // ORACLE", font=f_foot, fill=TEXT_DIM)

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
    X Terminal Dark Market Pulse (1920x1200 -> 960x600 crisp PNG):
    - Top bar: Live Macro ticker (BTC/ETH/SOL 24h%, BTC.D, Fear & Greed, Regime pill).
    - Left col: DefiLlama Chain Rotation (share + ±1d% delta) + HL Whale Bias & Clustered Liq Bands.
    - Right col: Up to 7 Top 24H Calls + Top 3 Real Funding Carries!
    """
    _ = (velocity_plays, dip_plays, bot_pm_signals)
    W, H = 1920, 1200
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle([12, 12, W - 13, H - 13], radius=28, fill=BG, outline=BORDER, width=2)

    f_title = _get_font("bold", 48)
    f_sub = _get_font("reg", 26)
    f_sec = _get_font("bold", 22)
    f_lbl = _get_font("bold", 28)
    f_mono = _get_font("mono", 25)
    f_small = _get_font("reg", 23)

    # Header
    draw.text((64, 42), "HEX // ORACLE", font=f_title, fill=TEXT_HI)
    bw = int(draw.textlength("HEX // ORACLE", font=f_title))
    draw.text((64 + bw + 28, 54), f"MARKET PULSE · {slot_label}", font=f_sub, fill=TEXT_DIM)

    reg_d = regime if isinstance(regime, dict) else {}
    reg_lbl = str(reg_d.get("label") or "NEUTRAL").upper()[:20]
    reg_key = str(reg_d.get("color_key") or "cyan").lower()
    rc = EMERALD if reg_key == "emerald" else (CRIMSON if reg_key == "crimson" else (GOLD if reg_key == "gold" else X_BLUE))
    rw = int(draw.textlength(reg_lbl, font=f_mono))
    draw.rounded_rectangle([W - rw - 110, 44, W - 60, 96], radius=12, fill=PANEL, outline=rc, width=2)
    draw.text((W - rw - 85, 56), reg_lbl, font=f_mono, fill=rc)

    # Live Macro Ticker Strip (BTC, ETH, SOL, BTC.D, Fear & Greed)
    draw.rounded_rectangle([56, 118, W - 56, 198], radius=16, fill=PANEL, outline=BORDER, width=2)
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
        draw.text((tx, 144), coin, font=f_lbl, fill=TEXT_DIM)
        tx += int(draw.textlength(coin, font=f_lbl)) + 12
        draw.text((tx, 146), px_s, font=f_mono, fill=TEXT_HI)
        tx += int(draw.textlength(px_s, font=f_mono)) + 10
        chg_s = f"{chg:+.1f}%"
        draw.text((tx, 146), chg_s, font=f_mono, fill=EMERALD if chg >= 0 else CRIMSON)
        tx += int(draw.textlength(chg_s, font=f_mono)) + 44
    btc_d = float(lm.get("btc_d") or 0.0)
    if btc_d > 0.0:
        bd_s = f"BTC.D {btc_d:.1f}%"
        draw.text((tx, 146), bd_s, font=f_mono, fill=TEXT_MID)
        tx += int(draw.textlength(bd_s, font=f_mono)) + 40
    fng_v = lm.get("fng_value")
    if fng_v is not None:
        fv = int(fng_v)
        fc = EMERALD if fv >= 60 else (CRIMSON if fv <= 35 else GOLD)
        fg_s = f"F&G {fv}"
        draw.text((W - 88 - int(draw.textlength(fg_s, font=f_mono)), 146), fg_s, font=f_mono, fill=fc)
    elif tx == 88:
        draw.text((88, 146), "Live macro syncing from Hyperliquid · CoinGecko · Alternative.me", font=f_small, fill=TEXT_DIM)

    pad, gap = 56, 28
    pw = (W - 2 * pad - gap) // 2
    y1, ph1 = 224, 386
    y2, ph2 = y1 + ph1 + gap, H - 92 - (y1 + ph1 + gap)
    px1, px2 = pad, pad + pw + gap

    # Panel 1 (Top Left): REAL Chain Rotation (DefiLlama 24h DEX vol + ±1d%)
    draw.rounded_rectangle([px1, y1, px1 + pw, y1 + ph1], radius=20, fill=PANEL, outline=BORDER, width=2)
    draw.text((px1 + 34, y1 + 26), f"CHAIN ROTATION · 24H DEX VOL ({rotation_source.upper()})", font=f_sec, fill=TEXT_DIM)
    raw_cv = chain_vols if isinstance(chain_vols, dict) else {}
    norm_cv: list[tuple[str, float, float | None, bool]] = []
    for cl in ("SOL", "BASE", "BSC", "ETH"):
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
    cc_map = {"SOL": EMERALD, "BASE": X_BLUE, "BSC": (243, 186, 47), "ETH": (129, 140, 248)}
    for i, (cl, cv, d1, ok) in enumerate(norm_cv):
        yy = y1 + 84 + i * 70
        sh = (cv / tot_v) if tot_v > 0 else 0.0
        col = cc_map.get(cl, X_BLUE)
        draw.text((px1 + 34, yy + 4), cl, font=f_lbl, fill=TEXT_HI)
        bx0, bmw = px1 + 148, pw - 490
        draw.rounded_rectangle([bx0, yy + 10, bx0 + bmw, yy + 32], radius=8, fill=BG)
        if cv > 0:
            draw.rounded_rectangle([bx0, yy + 10, bx0 + max(16, int(sh * bmw)), yy + 32], radius=8, fill=col)
        if ok and tot_v > 0:
            vol_s = f"{int(round(sh * 100)):>2d}%  {_fmt_compact_usd(cv)}"
            draw.text((bx0 + bmw + 20, yy + 6), vol_s, font=f_mono, fill=TEXT_HI)
            if d1 is not None and math.isfinite(d1):
                ds = f"{d1:+.0f}%"
                dw = int(draw.textlength(ds, font=f_mono))
                draw.text((px1 + pw - 34 - dw, yy + 6), ds, font=f_mono, fill=EMERALD if d1 >= 0 else CRIMSON)
        else:
            draw.text((bx0 + bmw + 20, yy + 6), "N/A", font=f_mono, fill=TEXT_DIM)

    # Panel 2 (Bottom Left): HL Whale Positioning & Clustered Liq Bands
    draw.rounded_rectangle([px1, y2, px1 + pw, y2 + ph2], radius=20, fill=PANEL, outline=BORDER, width=2)
    draw.text((px1 + 34, y2 + 26), "HL TOP-40 WHALE BIAS & LIQ BANDS", font=f_sec, fill=TEXT_DIM)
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
        bx0, bmw = px1 + 34, pw - 68
        draw.rounded_rectangle([bx0, hy + 40, bx0 + bmw, hy + 56], radius=6, fill=CRIMSON)
        if int(l_pct * bmw) > 8:
            draw.rounded_rectangle([bx0, hy + 40, bx0 + int(l_pct * bmw), hy + 56], radius=6, fill=EMERALD)
        hy += 76
        shown_hb += 1
    mags = [m for m in (hl_liq_magnets or []) if isinstance(m, dict)][:2]
    if mags:
        draw.line([(px1 + 34, hy + 8), (px1 + pw - 34, hy + 8)], fill=BORDER, width=2)
        my = hy + 28
        for m in mags:
            c_m, s_m = str(m.get("coin") or "").upper(), str(m.get("side") or "").upper()
            px_m = float(m.get("liq_px") or 0.0)
            px_sm = f"${px_m:,.0f}" if px_m >= 100 else f"${px_m:.2f}"
            draw.text(
                (px1 + 34, my),
                f"{c_m} {s_m}S  {_fmt_compact_usd(float(m.get('notional') or 0.0))} @ {px_sm}  ({'+' if s_m == 'SHORT' else '-'}{float(m.get('dist_pct') or 0.0):.1f}%)",
                font=f_mono,
                fill=CRIMSON if s_m == "SHORT" else EMERALD,
            )
            my += 44
    elif shown_hb == 0:
        draw.text((px1 + 34, y2 + 120), "No HL whale snapshot cached yet", font=f_small, fill=TEXT_DIM)

    # Panel 3 (Right Full Height): ALL Top 24H Calls (up to 8!) + Top 3 Real Funding Carries
    draw.rounded_rectangle([px2, y1, px2 + pw, y2 + ph2], radius=20, fill=PANEL, outline=BORDER, width=2)
    draw.text((px2 + 34, y1 + 26), "TOP 24H CALLS (ALL VERIFIED)", font=f_sec, fill=TEXT_DIM)
    tok_sigs = [x for x in (bot_token_signals or []) if isinstance(x, dict)][:8]
    cy = y1 + 78
    if tok_sigs:
        max_pm = max([max(1.5, float(x.get("peak_mult") or 1.0)) for x in tok_sigs])
        sqrt_m = math.sqrt(max_pm)
        for i, it in enumerate(tok_sigs, 1):
            sym = _clean_symbol_text(str(it.get("symbol") or ""), 11)
            ch = str(it.get("chain") or "").upper()
            pm = float(it.get("peak_mult") or 0.0)
            if i % 2 == 0:
                draw.rounded_rectangle([px2 + 20, cy - 6, px2 + pw - 20, cy + 50], radius=10, fill=PANEL_ALT)
            draw.text((px2 + 34, cy + 6), f"{i}.", font=f_mono, fill=TEXT_DIM)
            draw.text((px2 + 86, cy + 5), _fit_text_width(draw, f"${sym}", f_lbl, 240), font=f_lbl, fill=TEXT_HI)
            draw.text((px2 + 320, cy + 8), ch, font=f_small, fill=TEXT_DIM)
            bx0, bmw = px2 + 410, 260
            draw.rounded_rectangle([bx0, cy + 14, bx0 + bmw, cy + 32], radius=6, fill=BG)
            draw.rounded_rectangle([bx0, cy + 14, bx0 + max(14, int((math.sqrt(pm) / sqrt_m) * bmw)), cy + 32], radius=6, fill=EMERALD if pm >= 2.0 else X_BLUE)
            rtxt = f"×{pm:.1f}"
            rw_t = int(draw.textlength(rtxt, font=f_lbl))
            draw.text((px2 + pw - 34 - rw_t, cy + 5), rtxt, font=f_lbl, fill=EMERALD if pm >= 2.0 else TEXT_HI)
            cy += 62
    else:
        draw.text((px2 + 34, y1 + 120), "No >=1.5× verified calls in last 24h", font=f_small, fill=TEXT_DIM)

    # Bottom right: Top 3 Real Funding Carries
    carries = [c for c in (top_carries or []) if isinstance(c, dict) and float(c.get("spread_apr") or 0.0) >= 15.0][:3]
    if not carries and isinstance(top_carry, dict) and float(top_carry.get("spread_apr") or 0.0) >= 15.0:
        carries = [top_carry]
    cry_y = y2 + ph2 - 220
    draw.line([(px2 + 34, cry_y), (px2 + pw - 34, cry_y)], fill=BORDER, width=2)
    draw.text((px2 + 34, cry_y + 22), "TOP FUNDING CARRIES (NORMALIZED APR)", font=f_sec, fill=TEXT_DIM)
    if carries:
        ry = cry_y + 66
        for c in carries:
            cc = str(c.get("coin") or "").upper()
            apr = float(c.get("spread_apr") or 0.0)
            sv, lv = str(c.get("short_v") or ""), str(c.get("long_v") or "")
            draw.text((px2 + 34, ry), f"${cc}", font=f_lbl, fill=TEXT_HI)
            draw.text((px2 + 180, ry + 3), f"S {sv} / L {lv}", font=f_mono, fill=TEXT_DIM)
            atxt = f"{apr:.0f}% APR"
            aw = int(draw.textlength(atxt, font=f_mono))
            draw.text((px2 + pw - 34 - aw, ry + 3), atxt, font=f_mono, fill=EMERALD if apr >= 40 else GOLD)
            ry += 48
    else:
        draw.text((px2 + 34, cry_y + 80), "No cross-exchange carry >= 15% APR", font=f_small, fill=TEXT_DIM)

    # Footer
    draw.line([(64, H - 72), (W - 64, H - 72)], fill=BORDER, width=2)
    fb = []
    if hot_narratives:
        fb.append("Narratives: " + " · ".join(f"{n} ({cnt})" for n, cnt in hot_narratives[:3]))
    if pm_snapshots_count > 0:
        fb.append(f"PM {int(pm_snapshots_count)} mkts")
    foot_l = "   |   ".join(fb) if fb else "ACTIVE CHAINS: SOL · BASE · BSC · ETH"
    draw.text((64, H - 50), _fit_text_width(draw, foot_l, f_small, W - 360), font=f_small, fill=TEXT_DIM)
    frw = int(draw.textlength("HEX // ORACLE", font=f_mono))
    draw.text((W - 64 - frw, H - 52), "HEX // ORACLE", font=f_mono, fill=TEXT_DIM)

    return _finalize_ss(img, 960, 600)
