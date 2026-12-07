from __future__ import annotations

import io
import logging
import math
from pathlib import Path
from typing import Any

import httpx
from PIL import Image, ImageDraw, ImageFont

logger = logging.getLogger("dexscreener-bot")

GECKOTERMINAL_OHLCV_URL = (
    "https://api.geckoterminal.com/api/v2/networks/elysium/pools/{pool}/ohlcv/{timeframe}"
)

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
]
_REG_FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/noto/NotoSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
    "/System/Library/Fonts/Supplemental/Arial.ttf",
    "/System/Library/Fonts/Helvetica.ttc",
]
_MONO_FONT_PATHS = [
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationMono-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeMonoBold.ttf",
    "/System/Library/Fonts/Supplemental/Courier New Bold.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/System/Library/Fonts/Supplemental/Arial Bold.ttf",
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
    """Убирает non-BMP эмодзи (тофу □ в FreeType) и управляющие символы."""
    cleaned = "".join(ch for ch in str(text or "") if 32 <= ord(ch) <= 0xFFFF)
    cleaned = " ".join(cleaned.split()).strip().lstrip("$")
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


async def fetch_elysium_ohlcv(
    client: httpx.AsyncClient,
    pool_address: str,
    age_min: float = 0.0,
) -> tuple[list[list[float]], str]:
    """
    Загружает бесплатные реальные свечи OHLCV для пула Elysium с GeckoTerminal ($0, без ключа).
    Автоматически выбирает таймфрейм по возрасту токена: <=0 или <2ч -> 1m, 2-24ч -> 5m, >24ч -> 15m.
    Возвращает (ohlcv_chronological, tf_label).
    """
    pool = pool_address.strip().lower()
    if not pool.startswith("0x"):
        return [], ""

    if age_min <= 0.0 or age_min < 120.0:
        agg, tf_label = 1, "1m"
    elif age_min < 1440.0:
        agg, tf_label = 5, "5m"
    else:
        agg, tf_label = 15, "15m"

    try:
        r = await client.get(
            GECKOTERMINAL_OHLCV_URL.format(pool=pool, timeframe="minute"),
            params={"aggregate": agg, "limit": 48, "currency": "usd"},
            timeout=2.8,
        )
        if r.status_code != 200:
            return [], ""
        raw_ohlcv = (((r.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
        candles = _parse_ohlcv_rows(raw_ohlcv)
        if len(candles) < 4 and agg != 1:
            # Фоллбэк на 1m если 5m/15m ещё мало свечей
            r2 = await client.get(
                GECKOTERMINAL_OHLCV_URL.format(pool=pool, timeframe="minute"),
                params={"aggregate": 1, "limit": 48, "currency": "usd"},
                timeout=2.5,
            )
            if r2.status_code == 200:
                raw_ohlcv2 = (((r2.json() or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
                candles = _parse_ohlcv_rows(raw_ohlcv2)
                tf_label = "1m"
        if len(candles) < 4:
            return [], ""
        return candles[-48:], tf_label
    except Exception as exc:
        logger.debug("GeckoTerminal OHLCV недоступен для %s: %s", pool[:10], exc)
        return [], ""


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
) -> bytes | None:
    """
    Рендерит ультра-чёткий тёмный свечной терминальный PNG-график (960x480) в стиле HEX // 00:
    - Obsidian #0A0B0F, изумрудные #00E599 и алые #FF3B5C свечи + гистограмма объёмов;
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
    mc_candles: list[tuple[float, float, float, float, float]] = []
    for row in candles:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        try:
            o_raw, h_raw, l_raw, c_raw, v_raw = (
                float(row[1]),
                float(row[2]),
                float(row[3]),
                float(row[4]),
                float(row[5]),
            )
        except (TypeError, ValueError):
            continue
        if not all(math.isfinite(x) for x in (o_raw, h_raw, l_raw, c_raw, v_raw)):
            continue
        if o_raw <= 0.0 or h_raw <= 0.0 or l_raw <= 0.0 or c_raw <= 0.0:
            continue
        o = o_raw * scale
        h = max(h_raw, o_raw, c_raw) * scale
        l = min(l_raw, o_raw, c_raw) * scale
        c = c_raw * scale
        v = max(0.0, v_raw)
        if all(math.isfinite(x) for x in (o, h, l, c)) and h > 0.0 and l > 0.0:
            mc_candles.append((o, h, l, c, v))
    if len(mc_candles) < 4:
        return None

    W, H = 960, 480
    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)

    # Внешняя тонкая рамка терминала
    draw.rounded_rectangle([10, 10, W - 11, H - 11], radius=16, fill=BG, outline=BORDER, width=2)

    # Верхний HUD-бар с динамической защитой от коллизий (DejaVu Linux vs Arial macOS)
    f_title = _get_font("bold", 28)
    f_sub = _get_font("reg", 16)
    f_mono_lg = _get_font("mono", 24)
    f_mono_sm = _get_font("mono", 14)
    f_badge = _get_font("bold", 16)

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

    tier_clean = (str(tier or "A").strip().upper()[:1]) or "A"
    tier_col = GOLD if tier_clean == "S" else (EMERALD if tier_clean == "A" else TEXT_MID)
    tier_bg = (48, 36, 12) if tier_clean == "S" else ((12, 42, 32) if tier_clean == "A" else (26, 30, 42))

    raw_sym = f"${_clean_symbol_text(symbol.upper(), 12)}"
    max_sym_w = max(120, right_start - 30 - 14 - 38 - 20)
    sym_clean = _fit_text_width(draw, raw_sym, f_title, max_sym_w)
    draw.text((30, 24), sym_clean, font=f_title, fill=TEXT_HI)
    sym_w = int(draw.textlength(sym_clean, font=f_title))

    # Тир-бейдж [S] / [A] / [B] с центровкой по реальной ширине глифа
    bx0 = 30 + sym_w + 14
    draw.rounded_rectangle([bx0, 27, bx0 + 38, 55], radius=7, fill=tier_bg, outline=tier_col, width=1)
    tw_badge = draw.textlength(tier_clean, font=f_badge)
    draw.text((bx0 + int((38 - tw_badge) / 2), 31), tier_clean, font=f_badge, fill=tier_col)

    # Подзаголовок слева — ужимаем пошагово, чтобы никогда не налезать на правую капу
    sub_x = bx0 + 50
    avail_sub_w = right_start - 16 - sub_x
    if avail_sub_w >= 40:
        sub_candidates = []
        if buys_pct is not None:
            sub_candidates.append(f"{tf_label}  ·  ELYSIUM  ·  BUYS {buys_pct}%")
        sub_candidates.append(f"{tf_label}  ·  ELYSIUM")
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

    # Область графика (слева свечи, справа ось Y с подписями MC)
    plot_l, plot_r = 32, W - 126
    plot_t, plot_b = 88, H - 102
    vol_t, vol_b = H - 92, H - 30
    plot_w = plot_r - plot_l
    plot_h = plot_b - plot_t

    highs = [x[1] for x in mc_candles]
    lows = [x[2] for x in mc_candles]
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
        if abs(yy - yc) >= 16:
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
    max_vol = max((x[4] for x in mc_candles), default=1.0) or 1.0

    for i, (o, h, l, c, v) in enumerate(mc_candles):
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

    # Золотая пунктирная линия входа китов (ENTRY) — либо закреплённый индикатор ▲/▼ если вход вне кадра
    if entry_mcap > 0.0:
        if y_min <= entry_mcap <= y_max:
            ye = y_of(entry_mcap)
            _draw_dashed_hline(draw, plot_l, plot_r, ye, GOLD, dash=9, gap=6, width=2)
            lbl = f"ENTRY {_fmt_compact_usd(entry_mcap)}"
            lw = int(draw.textlength(lbl, font=f_mono_sm))
            box_top = max(plot_t + 2, min(plot_b - 22, ye - 22))
            draw.rounded_rectangle(
                [plot_l + 6, box_top, plot_l + lw + 18, box_top + 19],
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
            draw.rounded_rectangle(
                [plot_l + 6, box_top, plot_l + lw + 18, box_top + 19],
                radius=5,
                fill=(42, 31, 10),
                outline=GOLD,
                width=1,
            )
            draw.text((plot_l + 12, box_top + 2), lbl, font=f_mono_sm, fill=GOLD)

    # Текущая пилюля цены на оси Y справа (строго на y_of(cur_mcap))
    is_green_now = (cur_mcap >= entry_mcap) if entry_mcap > 0.0 else (mc_candles[-1][3] >= mc_candles[-1][0])
    pill_col = EMERALD if is_green_now else CRIMSON
    _draw_dashed_hline(draw, plot_l, plot_r, yc, pill_col, dash=3, gap=4, width=1)
    pill_txt = _fmt_compact_usd(cur_mcap, high_precision=tight_span)
    pill_l = plot_r + 6
    pill_r = W - 18
    draw.rounded_rectangle([pill_l, yc - 12, pill_r, yc + 12], radius=6, fill=pill_col)
    pill_txt_fit = _fit_text_width(draw, pill_txt, f_mono_sm, (pill_r - pill_l) - 10)
    draw.text((pill_l + 6, yc - 8), pill_txt_fit, font=f_mono_sm, fill=BG)

    # Вотермарка HEX // 00 в правом нижнем углу
    wm_txt = "HEX // 00"
    wm_w = int(draw.textlength(wm_txt, font=f_mono_sm))
    draw.text((W - 22 - wm_w, vol_b - 16), wm_txt, font=f_mono_sm, fill=TEXT_DIM)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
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

    # Температура рынка Elysium по объёму притока FOMO за 24ч
    if fomo_flow_24h >= 40_000:
        temp_txt, temp_col, temp_bg = "HOT MARKET", EMERALD, (10, 44, 32)
    elif fomo_flow_24h >= 12_000:
        temp_txt, temp_col, temp_bg = "ACTIVE", GOLD, (46, 34, 12)
    else:
        temp_txt, temp_col, temp_bg = "QUIET", CYAN, (14, 34, 48)
    tw = int(draw.textlength(temp_txt, font=f_bar_meta))
    draw.rounded_rectangle([W - tw - 56, 26, W - 30, 54], radius=8, fill=temp_bg, outline=temp_col, width=1)
    draw.text((W - tw - 43, 32), temp_txt, font=f_bar_meta, fill=temp_col)

    # 4 KPI-карточки
    total = int(digest.get("total_tokens") or 0)
    green = int(digest.get("green_count") or 0)
    rugs = int(digest.get("rugs") or 0)
    avg_peak = float(digest.get("avg_peak_mult") or 0.0)
    kpis = [
        ("СИГНАЛОВ 24Ч", str(total), TEXT_HI),
        ("В ПЛЮСЕ / РАГИ", f"{green} / {rugs}", EMERALD if green >= rugs else CRIMSON),
        ("СРЕДНИЙ ПИК", f"×{avg_peak:.1f}" if total else "-", GOLD if avg_peak >= 1.5 else TEXT_HI),
        ("FOMO ПРИТОК", _fmt_compact_usd(fomo_flow_24h) if fomo_flow_24h > 0 else f"{active_whales_24h} китов", CYAN),
    ]
    tile_w = (W - 64 - 36) // 4
    for idx, (lbl, val, col) in enumerate(kpis):
        x0 = 32 + idx * (tile_w + 12)
        draw.rounded_rectangle([x0, 74, x0 + tile_w, 150], radius=12, fill=PANEL, outline=BORDER, width=1)
        draw.text((x0 + 16, 86), _fit_text_width(draw, lbl, f_kpi_lbl, tile_w - 28), font=f_kpi_lbl, fill=TEXT_DIM)
        draw.text((x0 + 16, 109), _fit_text_width(draw, val, f_kpi_val, tile_w - 28), font=f_kpi_val, fill=col)

    # Горизонтальный бар-чарт Топ-6 монет дня (sqrt-масштабирование защищает от одного выброса ×40+)
    draw.text((32, 170), "ТОП МОНЕТ ДНЯ (ПИК ОТ СИГНАЛА)", font=f_kpi_lbl, fill=TEXT_DIM)
    runners = (digest.get("top_runners") or [])[:6]

    if runners:
        max_m = max([float(r.get("peak_mult") or 1.0) for r in runners] + [2.0])
        sqrt_max = math.sqrt(max_m)
        bar_x0 = 176
        bar_max_w = 434
        sym_max_w = bar_x0 - 44
        for i, item in enumerate(runners):
            yy = 200 + i * 44
            raw_sym = f"${_clean_symbol_text(str(item.get('symbol') or 'TOKEN'), 10)}"
            sym = _fit_text_width(draw, raw_sym, f_bar_sym, sym_max_w)
            pm = max(0.0, float(item.get("peak_mult") or 1.0))
            em = float(item.get("entry_mcap") or 0.0)
            pk = float(item.get("peak_mcap") or 0.0)
            lm = float(item.get("last_mcap") or 0.0)
            is_rug = bool(item.get("is_rug"))

            bar_col = CRIMSON if is_rug else (GOLD if pm >= 2.5 else (EMERALD if pm >= 1.3 else TEXT_MID))
            draw.text((34, yy + 6), sym, font=f_bar_sym, fill=TEXT_HI)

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
        empty_txt = "За 24ч сигналов в группе пока не было"
        ew = int(draw.textlength(empty_txt, font=f_sub))
        draw.text((int((W - ew) / 2), 305), empty_txt, font=f_sub, fill=TEXT_MID)

    # Нижняя строка статуса AlphaHunter
    draw.line([(32, H - 48), (W - 32, H - 48)], fill=BORDER, width=1)
    foot_r = "HEX // ORACLE"
    foot_rw = int(draw.textlength(foot_r, font=f_bar_meta))
    foot_l = f"SHADOW SMART: {shadow_count}  ·  WINNER DEVS: {devs_count}  ·  АКТИВНЫХ КИТОВ 24Ч: {active_whales_24h}"
    draw.text(
        (32, H - 35),
        _fit_text_width(draw, foot_l, f_bar_meta, W - 32 - foot_rw - 56),
        font=f_bar_meta,
        fill=TEXT_DIM,
    )
    draw.text((W - 32 - foot_rw, H - 35), foot_r, font=f_bar_meta, fill=TEXT_DIM)

    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
