from __future__ import annotations

from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import html
import math
import re
import time
from typing import Any
from urllib.parse import quote, urlparse

from bs4 import BeautifulSoup

_VALID_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_VALID_SOL_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_THESIS_HYPE_SPAM_RE = re.compile(
    r"^(?:lfg+|send\s*it|aping+|aped+|looks\s+good|bullish|moon+|wagmi|gm|gn|lets?\s*go+|buy\s+now|easy\s+\d+x|next\s+\d+x|gem|based|in|bought|added|loading)[\s!.,🚀🔥💎]*$",
    re.IGNORECASE,
)


def _is_valid_token_address(addr: str) -> bool:
    s = str(addr or "").strip()
    return bool(_VALID_EVM_ADDR_RE.match(s) or _VALID_SOL_MINT_RE.match(s))


def format_usd(value: float | None) -> str:
    if value is None:
        return "N/A"
    v = float(value)
    if not math.isfinite(v):
        return "N/A"
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1_000_000_000:
        return f"{sign}${av / 1_000_000_000:.2f}B"
    if av >= 1_000_000:
        return f"{sign}${av / 1_000_000:.2f}M"
    if av >= 100_000:
        return f"{sign}${av / 1_000:.0f}K"
    if av >= 1_000:
        return f"{sign}${av / 1_000:.1f}K"
    return f"{sign}${av:.0f}"


def format_terminal_bar(pct: float, width: int = 5) -> str:
    """Monochrome terminal block gauge using ▓/░ characters."""
    p = max(0.0, min(100.0, float(pct or 0.0)))
    w = max(1, int(width))
    filled = max(0, min(w, int(round(p / 100.0 * w))))
    if 0.0 < p < 100.0:
        filled = max(1, min(w - 1, filled))
    return ("▓" * filled) + ("░" * (w - filled))


def format_pct(value: float | None) -> str:
    if value is None:
        return "0.0%"
    v = float(value)
    if not math.isfinite(v):
        return "0.0%"
    sign = "+" if v > 0 else ""
    return f"{sign}{v:.1f}%"


def format_uptime(seconds: float) -> str:
    sec = int(max(0, seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


def format_age(age_minutes: float | None) -> str:
    """Formats pair age cleanly in English: <2h in minutes, <48h in hours, older in days."""
    if age_minutes is None:
        return "?"
    m = max(0.0, float(age_minutes))
    if m < 120.0:
        return f"{m:.0f}m"
    hours = m / 60.0
    if hours < 48.0:
        return f"{hours:.1f}h"
    days = hours / 24.0
    return f"{days:.1f}d" if days < 10.0 else f"{days:.0f}d"


def _extract_pair_age_min(
    best_pair: dict[str, Any],
    all_pairs: list[dict[str, Any]] | None = None,
) -> float | None:
    """Возвращает возраст пары в минутах, с фоллбэком на самый ранний pairCreatedAt того же токена."""
    created_ms = best_pair.get("pairCreatedAt")
    if not created_ms and all_pairs:
        base_addr = str((best_pair.get("baseToken") or {}).get("address") or "").lower()
        chain_l = str(best_pair.get("chainId") or "").lower()
        cands: list[float] = []
        for p in all_pairs:
            if not isinstance(p, dict):
                continue
            if base_addr and str((p.get("baseToken") or {}).get("address") or "").lower() != base_addr:
                continue
            if chain_l and str(p.get("chainId") or "").lower() != chain_l:
                continue
            p_ms = p.get("pairCreatedAt")
            if p_ms:
                try:
                    fv = float(p_ms)
                    if fv > 0.0:
                        cands.append(fv)
                except (TypeError, ValueError):
                    pass
        if cands:
            created_ms = min(cands)
    if not created_ms:
        return None
    try:
        return max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
    except (TypeError, ValueError):
        return None


def _ru_plural(n: int | float | str, one: str, few: str, many: str) -> str:
    """Корректное русское склонение для чисел и компактных строк ('1.2K')."""
    if isinstance(n, str):
        s = n.strip()
        if not s.lstrip("-").isdigit():
            return f"{s} {many}"
        k = abs(int(s))
        lbl = s
    else:
        k = abs(int(n))
        lbl = str(int(n))
    if 11 <= (k % 100) <= 14:
        return f"{lbl} {many}"
    last = k % 10
    if last == 1:
        return f"{lbl} {one}"
    if last in (2, 3, 4):
        return f"{lbl} {few}"
    return f"{lbl} {many}"


def _ru_whales(n: int) -> str:
    """Formats smart-wallet count in English ('1 whale', '2 whales')."""
    return f"{n} whale" if int(n) == 1 else f"{n} whales"


def extract_links(profile: dict[str, Any], pair: dict[str, Any]) -> dict[str, str]:
    """Извлекает ссылки на сайт, Twitter/X и Telegram из профиля и данных пары."""
    result: dict[str, str] = {}

    for link in profile.get("links") or []:
        if not isinstance(link, dict):
            continue
        url = str(link.get("url") or "").strip()
        if not url:
            continue
        ltype = str(link.get("type") or "").lower()
        label = str(link.get("label") or "").lower()

        if ltype == "twitter" or "x.com" in url.lower() or "twitter.com" in url.lower():
            result.setdefault("twitter", url)
        elif ltype == "telegram" or "t.me/" in url.lower():
            result.setdefault("telegram", url)
        elif (label == "website" or not ltype) and url.lower().startswith(("http://", "https://")):
            result.setdefault("website", url)

    info = pair.get("info") or {}
    for web in info.get("websites") or []:
        if isinstance(web, dict) and web.get("url"):
            w_url = str(web["url"]).strip()
            if w_url.lower().startswith(("http://", "https://")):
                result.setdefault("website", w_url)

    for soc in info.get("socials") or []:
        if not isinstance(soc, dict) or not soc.get("url"):
            continue
        url = str(soc["url"]).strip()
        stype = str(soc.get("type") or "").lower()
        if stype == "twitter":
            result.setdefault("twitter", url)
        elif stype == "telegram":
            result.setdefault("telegram", url)

    return result


def _parse_retry_after(raw: str | None, default: float, max_wait: float = 25.0) -> float:
    """Безопасно парсит Retry-After (число секунд или RFC HTTP-date), ограничивая паузу."""
    s = str(raw or "").strip()
    if not s:
        return min(max(0.5, float(default)), max_wait)
    try:
        val = float(s)
        if math.isfinite(val):
            return min(max(0.5, val), max_wait)
    except (TypeError, ValueError):
        pass
    try:
        dt = parsedate_to_datetime(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return min(max(0.5, delta), max_wait)
    except Exception:
        return min(max(0.5, float(default)), max_wait)


def format_compact_num(value: int | float | None) -> str:
    if value is None:
        return "0"
    v = float(value)
    if not math.isfinite(v):
        return "0"
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1_000_000_000:
        return f"{sign}{av / 1_000_000_000:.1f}B"
    if av >= 1_000_000:
        return f"{sign}{av / 1_000_000:.1f}M"
    if av >= 1_000:
        return f"{sign}{av / 1_000:.1f}K"
    return f"{sign}{int(av)}"


def _extract_clean_html_text(raw_html: str) -> str:
    soup = BeautifulSoup(raw_html, "html.parser")
    for tag in soup(["script", "style", "noscript", "svg"]):
        tag.decompose()
    raw_text = soup.get_text(separator=" ", strip=True)
    return re.sub(r"\s+", " ", raw_text).strip()


def compute_quant_forensics(pair: dict[str, Any], profile: dict[str, Any]) -> str:
    """Вычисляет ончейн/пул-индикаторы накрутки объёма, среднего чека и давления продаж."""
    liq_usd = float((pair.get("liquidity") or {}).get("usd") or 0.0)
    mcap = float(pair.get("marketCap") or pair.get("fdv") or 0.0)
    vol_h1 = float((pair.get("volume") or {}).get("h1") or 0.0)
    vol_m5 = float((pair.get("volume") or {}).get("m5") or 0.0)

    txns_h1 = (pair.get("txns") or {}).get("h1") or {}
    txns_m5 = (pair.get("txns") or {}).get("m5") or {}
    buys_h1, sells_h1 = int(txns_h1.get("buys") or 0), int(txns_h1.get("sells") or 0)
    buys_m5, sells_m5 = int(txns_m5.get("buys") or 0), int(txns_m5.get("sells") or 0)
    total_tx_h1 = buys_h1 + sells_h1

    liq_mcap_ratio = (liq_usd / mcap * 100.0) if mcap > 0 else 0.0
    vol_liq_ratio = (vol_h1 / liq_usd) if liq_usd > 0 else 0.0
    avg_trade_usd = (vol_h1 / total_tx_h1) if total_tx_h1 > 0 else 0.0
    buy_ratio_h1 = (buys_h1 / total_tx_h1 * 100.0) if total_tx_h1 > 0 else 0.0

    flags: list[str] = []
    if vol_liq_ratio > 20.0 and avg_trade_usd < 10.0:
        flags.append("suspected wash-trading (Vol/Liq >20x with micro-trades <$10)")
    if vol_m5 < 150.0 and vol_h1 > 10_000.0:
        flags.append("momentum faded (5m volume nearly dead after launch candle)")
    if sells_m5 > buys_m5 * 1.5 and sells_m5 >= 5:
        flags.append("heavy selling in last 5m (sells far exceed buys)")
    if liq_mcap_ratio < 8.0:
        flags.append("thin liquidity vs MCap (<8% Liq/MCap — high slippage/dump risk)")
    if profile.get("cto"):
        flags.append("CTO flag (Community Takeover — original dev exited)")

    summary = (
        f"Liq/MCap: {liq_mcap_ratio:.1f}% | Vol1h/Liq: {vol_liq_ratio:.1f}x | "
        f"Avg 1h trade: ${avg_trade_usd:.0f} | 1h buy share: {buy_ratio_h1:.0f}% | "
        f"CTO: {'Yes' if profile.get('cto') else 'No'}"
    )
    if flags:
        summary += "\nAnomaly detector: " + "; ".join(flags)
    return summary


def _short_mc_label(val: float | int | None) -> str:
    if val is None or float(val) <= 0:
        return "MC"
    n = float(val)
    if n >= 1_000_000_000:
        return f"${n / 1_000_000_000:.1f}B"
    if n >= 1_000_000:
        return f"${n / 1_000_000:.1f}M"
    if n >= 100_000:
        return f"${n / 1_000:.0f}K"
    if n >= 1_000:
        return f"${n / 1_000:.1f}K"
    return f"${n:.0f}"


def _format_mc_delta(cur_mcap: float | int | None, entry_mcap: float) -> tuple[str, str]:
    """Единый формат дельты MC для кнопки, <blockquote>, тоста и реплаев: (label, style)."""
    mc_f = float(cur_mcap or 0.0)
    if entry_mcap <= 0 or mc_f <= 0 or not math.isfinite(mc_f):
        return "", ""
    ratio = mc_f / entry_mcap
    if ratio >= 1.20:
        return f"×{ratio:.1f}", "success"
    if ratio >= 1.05:
        return f"+{int(round((ratio - 1.0) * 100))}%", "success"
    if ratio <= 0.95:
        return f"{int(round((ratio - 1.0) * 100))}%", "danger"
    return "", ""


def _is_low_effort_thesis(text: str) -> bool:
    """Отсеивает пустые тезисы, рейд-ссылки и односложный шилл ('lfg', 'send it', 'aping')."""
    raw = str(text or "").strip()
    if not raw:
        return True
    low = raw.lower()
    if "x.com/i/chat/group_join" in low or "twitter.com/i/chat/group_join" in low:
        return True
    cleaned = re.sub(r"https?://\S+", "", raw)
    cleaned = re.sub(r"\$[A-Za-z0-9_.\-]{1,20}", "", cleaned)
    cleaned_alpha = re.sub(r"[^\w\sа-яА-ЯёЁ]", " ", cleaned)
    cleaned_alpha = re.sub(r"\s+", " ", cleaned_alpha).strip()
    if len(cleaned_alpha) < 20:
        return True
    if _THESIS_HYPE_SPAM_RE.match(cleaned_alpha):
        return True
    return False


def build_live_mc_button(
    token_address: str,
    cur_mcap: float | int | None,
    entry_mcap: float = 0.0,
) -> dict[str, Any]:
    """Строит живую кнопку MC с нативной зелёной/красной подсветкой и адаптивной иконкой tgmacicons."""
    ca = token_address.lower() if token_address.startswith("0x") else token_address
    mc_s = _short_mc_label(cur_mcap)
    btn: dict[str, Any] = {
        "text": mc_s,
        "callback_data": f"ref:{ca}",
    }
    delta_s, style = _format_mc_delta(cur_mcap, entry_mcap)
    if delta_s and style:
        btn["text"] = f"{mc_s} {delta_s}"
        btn["style"] = style
    return btn


def extract_buys_sells(pair: dict[str, Any], age_min: float | None = 0.0) -> tuple[int, int, int | None]:
    """Извлекает (buys, sells, buys_pct) из DexScreener txns (m5 для совсем свежих, h1 для остальных)."""
    txns = pair.get("txns") or {}
    use_m5 = age_min is not None and age_min > 0 and age_min < 15.0 and bool(txns.get("m5"))
    bucket = txns.get("m5") if use_m5 else (txns.get("h1") or txns.get("m5") or {})
    buys = int((bucket or {}).get("buys") or 0)
    sells = int((bucket or {}).get("sells") or 0)
    total = buys + sells
    if total <= 0:
        return 0, 0, None
    return buys, sells, int(round(buys / total * 100.0))


def compute_signal_score(
    combo_count: int = 1,
    elapsed_s: float = 9999.0,
    is_vip: bool = False,
    is_conviction: bool = False,
    is_shadow: bool = False,
    buy_usd: float = 0.0,
    liq_usd: float = 0.0,
    mcap_val: float = 0.0,
    buys_pct: int | None = None,
    has_lp_risk: bool = False,
    has_socials: bool = False,
) -> tuple[str, int]:
    """Legacy stub kept for backward compatibility (unused in v8)."""
    _ = (combo_count, elapsed_s, is_vip, is_conviction, is_shadow, buy_usd, liq_usd, mcap_val, buys_pct, has_lp_risk, has_socials)
    return "", 0


def render_buys_emoji_bar(buys_pct: int, width: int = 6) -> str:
    """Полоска Buy/Sell из стандартных Unicode-эмодзи (без Telegram Premium)."""
    pct = max(0, min(100, int(buys_pct)))
    g = int(round(pct / 100.0 * width))
    if 0 < pct < 100:
        g = max(1, min(width - 1, g))
    return ("🟩" * g) + ("🟥" * (width - g))


def _format_age_and_sec_rows(age_lbl: str, sec_text: str = "") -> list[str]:
    """Форматирует Возраст + безопасность строго <= 38 символов на строку (скрывает AGE ?)."""
    sec_clean = sec_text.strip()
    has_age = bool(age_lbl and age_lbl != "?")
    if not has_age:
        if not sec_clean:
            return []
        if len(sec_clean) <= 36:
            return [f"<code>{html.escape(sec_clean)}</code>"]
        chunks = [c.strip() for c in sec_clean.split(" · ") if c.strip()]
        rows: list[str] = []
        cur_line = ""
        for ch in chunks:
            cand = f"{cur_line} · {ch}" if cur_line else ch
            if cur_line and len(cand) > 36:
                rows.append(f"<code>{html.escape(cur_line)}</code>")
                cur_line = ch
            else:
                cur_line = cand
        if cur_line:
            rows.append(f"<code>{html.escape(cur_line)}</code>")
        return rows
    if not sec_clean:
        return [f"<b>AGE</b> <code>{html.escape(age_lbl)}</code>"]
    inline_plain = f"AGE {age_lbl} · {sec_clean}"
    if len(inline_plain) <= 36:
        return [f"<b>AGE</b> <code>{html.escape(age_lbl)}</code> · <code>{html.escape(sec_clean)}</code>"]
    rows = [f"<b>AGE</b> <code>{html.escape(age_lbl)}</code>"]
    if len(sec_clean) <= 36:
        rows.append(f"<code>{html.escape(sec_clean)}</code>")
    else:
        chunks = [c.strip() for c in sec_clean.split(" · ") if c.strip()]
        cur_line = ""
        for ch in chunks:
            cand = f"{cur_line} · {ch}" if cur_line else ch
            if cur_line and len(cand) > 36:
                rows.append(f"<code>{html.escape(cur_line)}</code>")
                cur_line = ch
            else:
                cur_line = cand
        if cur_line:
            rows.append(f"<code>{html.escape(cur_line)}</code>")
    return rows


def extract_risk_flags(sec_text: str) -> str:
    """Dark Cockpit filter: keeps ONLY real ⚠️ warning segments from sec_text."""
    raw = str(sec_text or "").strip()
    if not raw or "⚠️" not in raw:
        return ""
    warns = [part.strip() for part in raw.split(" · ") if "⚠️" in part]
    return " · ".join(warns)


def crossed_x_milestones(mult: float, sent_set: set[int]) -> tuple[int | None, list[int]]:
    """Open-ended 1-2-5 logarithmic X milestone ladder with zero ceiling (2, 5, 10, 20, 50, 100, 200, ...)."""
    try:
        m_f = float(mult or 0.0)
    except (TypeError, ValueError):
        return None, []
    if not math.isfinite(m_f) or m_f < 2.0:
        return None, []
    ladder: list[int] = []
    decade = 1
    while True:
        for step in (2, 5, 10):
            val = step * decade
            if val <= m_f + 1e-9:
                ladder.append(val)
        if 10 * decade > m_f + 1e-9:
            break
        decade *= 10
    newly = [m for m in ladder if m not in sent_set]
    if not newly:
        return None, []
    return max(newly), ladder


def format_gmgn_token_url(chain_id: str, address: str) -> str:
    """Canonical GMGN token URL with chain normalization."""
    ch_map = {
        "sol": "sol",
        "solana": "sol",
        "base": "base",
        "eth": "eth",
        "ethereum": "eth",
        "bnb": "bsc",
        "bsc": "bsc",
        "xlayer": "xlayer",
        "x-layer": "xlayer",
        "ink": "ink",
        "elysium": "elysium",
    }
    raw_ch = str(chain_id or "solana").strip().lower()
    slug = ch_map.get(raw_ch, raw_ch or "sol")
    return f"https://gmgn.ai/{slug}/token/{str(address or '').strip()}"


def _format_pct_int(value: float | int | None) -> str:
    if value is None:
        return "0%"
    try:
        v = float(value)
    except (TypeError, ValueError):
        return "0%"
    if not math.isfinite(v):
        return "0%"
    rv = int(round(v))
    sign = "+" if rv > 0 else ""
    return f"{sign}{rv}%"


def build_metrics_blockquote(
    cur_mcap: float | int | None,
    liq_usd: float | int | None,
    vol_h1: float | int | None = None,
    pc_m5: float | int | None = None,
    pc_h1: float | int | None = None,
    age_min: float | None = None,
    entry_mcap: float = 0.0,
    sec_text: str = "",
    buys: int = 0,
    sells: int = 0,
    buys_pct: int | None = None,
    vol_m5: float | int | None = None,
    holding_status: str = "",
    catalyst: str = "",
    pre_chart: str = "",
    entry_plan: str = "",
) -> str:
    """X Terminal Dark 1-line HUD <blockquote>: ONLY MC · Age · Liq (+ optional ⚠️ risk line)."""
    _ = (vol_h1, pc_m5, pc_h1, buys, sells, buys_pct, vol_m5, holding_status, catalyst, pre_chart, entry_plan)
    delta_s, _ = _format_mc_delta(cur_mcap, entry_mcap)
    delta_html = f" (<b>{delta_s}</b>)" if delta_s else ""
    age_lbl = format_age(age_min)
    age_part = f" · <b>Age</b> <code>{html.escape(age_lbl)}</code>" if age_lbl and age_lbl != "?" else ""
    line1 = (
        f"<b>MC</b> <code>{format_usd(cur_mcap)}</code>{delta_html}"
        f"{age_part} · <b>Liq</b> <code>{format_usd(liq_usd)}</code>"
    )
    rows = [line1]
    risk_line = extract_risk_flags(sec_text)
    if risk_line:
        chunks = [c.strip() for c in risk_line.split(" · ") if c.strip()]
        cur_line = ""
        for ch in chunks:
            cand = f"{cur_line} · {ch}" if cur_line else ch
            if cur_line and len(cand) > 38:
                rows.append(f"<code>{html.escape(cur_line)}</code>")
                cur_line = ch
            else:
                cur_line = cand
        if cur_line:
            rows.append(f"<code>{html.escape(cur_line)}</code>")
    return "<blockquote>" + "\n".join(rows) + "</blockquote>"


def _pack_lines_38(items: list[str]) -> list[str]:
    """Упаковывает до 2 элементов на строку, только если видимая длина <= 38 символов (для мобильного <blockquote>)."""
    out: list[str] = []
    idx = 0
    while idx < len(items):
        if idx + 1 < len(items):
            cand = f"{items[idx]} · {items[idx + 1]}"
            if len(html.unescape(re.sub(r"<[^>]+>", "", cand))) <= 38:
                out.append(cand)
                idx += 2
                continue
        out.append(items[idx])
        idx += 1
    return out


def _is_valid_http_url(url: str) -> bool:
    u = str(url or "").strip().lower()
    return u.startswith("https://") or u.startswith("http://")


def format_socials_inline(links: dict[str, str], tw_line: str | None = None) -> str | None:
    """Компактная строка X + Site над CA, чтобы соцсети не плодили 3-й ряд кнопок."""
    parts: list[str] = []
    if tw_line:
        # Чистим ведущую иконку (<tg-emoji> или обычный fallback-эмодзи) и '<b>X:</b> '
        cleaned = re.sub(r"^(?:<tg-emoji[^>]*>.*?</tg-emoji>\s*|[^\w<]{1,4}\s*)?(?:<b>X:</b>\s*)?", "", tw_line).strip()
        if cleaned:
            parts.append(f"X {cleaned}")
    elif links.get("twitter") and _is_valid_http_url(links["twitter"]):
        tw_u = links["twitter"].strip()
        tw_low = tw_u.lower()
        if "/i/chat/" in tw_low or "/i/flow/" in tw_low:
            pass
        elif re.search(r"/i/communities/\d{10,}", tw_low):
            parts.append(f'<a href="{html.escape(tw_u, quote=True)}">X Community</a>')
        else:
            m = re.search(r"(?:x\.com|twitter\.com)/([A-Za-z0-9_]+)(?:/|\?|$)", tw_u, re.I)
            if m:
                h_tw = m.group(1)
                if h_tw.lower() not in (
                    "i", "intent", "search", "communities", "home", "explore", "share", "login", "signup", "settings", "notifications", "messages", "compose",
                ) and 1 <= len(h_tw) <= 15:
                    parts.append(f'<a href="{html.escape(tw_u, quote=True)}">X @{html.escape(h_tw)}</a>')

    if links.get("website") and _is_valid_http_url(links["website"]):
        site_u = links["website"].strip()
        dom = urlparse(site_u).netloc.lower().removeprefix("www.") or "Site"
        parts.append(f'<a href="{html.escape(site_u, quote=True)}">{html.escape(dom[:24])}</a>')

    return " · ".join(parts) if parts else None


def _extract_metrics_blockquote(html_text: str) -> str | None:
    """Извлекает основной <blockquote>...</blockquote> (не трогая <blockquote expandable>)."""
    m = re.search(r"<blockquote>.*?</blockquote>", html_text, flags=re.DOTALL)
    return m.group(0) if m else None


def _replace_metrics_blockquote(html_text: str, new_bq: str) -> str:
    """Заменяет строго основной <blockquote> (не трогая <blockquote expandable> со списком китов!)."""
    return re.sub(r"<blockquote>.*?</blockquote>", lambda _: new_bq, html_text, count=1, flags=re.DOTALL)


def patch_metrics_blockquote_live(
    html_text: str,
    cur_mcap: float | int | None,
    liq_usd: float | int | None,
    *,
    entry_mcap: float = 0.0,
    age_min: float | None = None,
    sec_text: str = "",
) -> str:
    """Atomically updates primary <blockquote> MC · Age · Liq while preserving ⚠️ risk lines & expandable blocks."""
    cur_bq = _extract_metrics_blockquote(html_text)
    if not cur_bq:
        return html_text
    if any(
        marker in cur_bq
        for marker in ("<b>HOLDERS", "HOLDERS ·", "<b>ХОЛДЕРЫ", "ХОЛДЕРЫ ·", "ПОТОК FOMO")
    ):
        return html_text
    inner = cur_bq[len("<blockquote>") : -len("</blockquote>")]
    existing_lines = inner.splitlines()
    first_line = existing_lines[0] if existing_lines else ""

    delta_s, _ = _format_mc_delta(cur_mcap, entry_mcap)
    delta_html = f" (<b>{delta_s}</b>)" if delta_s else ""
    if age_min is not None:
        age_lbl = format_age(age_min)
        age_part = f" · <b>Age</b> <code>{html.escape(age_lbl)}</code>" if age_lbl and age_lbl != "?" else ""
    else:
        m_age = re.search(r"<b>(?:Age|AGE|Возраст)</b>\s*<code>([^<]+)</code>", first_line)
        age_lbl = html.unescape(m_age.group(1)).strip() if m_age else ""
        age_part = f" · <b>Age</b> <code>{html.escape(age_lbl)}</code>" if age_lbl and age_lbl != "?" else ""

    line0 = (
        f"<b>MC</b> <code>{format_usd(cur_mcap)}</code>{delta_html}"
        f"{age_part} · <b>Liq</b> <code>{format_usd(liq_usd)}</code>"
    )
    rows = [line0]
    risk_line = extract_risk_flags(sec_text) if sec_text else ""
    if risk_line:
        chunks = [c.strip() for c in risk_line.split(" · ") if c.strip()]
        cur_line = ""
        for ch in chunks:
            cand = f"{cur_line} · {ch}" if cur_line else ch
            if cur_line and len(cand) > 38:
                rows.append(f"<code>{html.escape(cur_line)}</code>")
                cur_line = ch
            else:
                cur_line = cand
        if cur_line:
            rows.append(f"<code>{html.escape(cur_line)}</code>")
    else:
        for ln in existing_lines[1:]:
            if "⚠️" in ln:
                rows.append(ln)
    return _replace_metrics_blockquote(html_text, "<blockquote>" + "\n".join(rows) + "</blockquote>")


def _strip_raw_urls(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"https?://\S+", "", str(text or ""))).strip()


def _risk_gauge_label(top10_pct: float = 0.0, bundle_pct: float = 0.0, dev_pct: float = 0.0, mcap_usd: float = 0.0, liq_usd: float = 0.0, is_pre_bond: bool = False) -> str:
    if is_pre_bond or (0.0 < mcap_usd < 30_000.0) or (0.0 < liq_usd < 12_000.0) or bundle_pct >= 18.0 or dev_pct >= 8.0 or top10_pct >= 26.0:
        return "🔴 ULTRA DEGEN"
    if (0.0 < mcap_usd < 100_000.0) or bundle_pct >= 8.0 or dev_pct >= 4.0 or top10_pct >= 20.0:
        return "🟡 SPECULATIVE"
    return "🟢 CLEAN"


def _truncate_dos_handle(handle: str, max_bytes: int = 56) -> str:
    return str(handle or "").strip().lower().lstrip("@").encode("utf-8")[:max_bytes].decode("utf-8", "ignore")


def format_fomo_token_url(chain_id: str, address: str, fomo_ref: str = "") -> str:
    """Deprecated compatibility alias — returns canonical GMGN token URL (zero fomo.family links)."""
    _ = fomo_ref
    return format_gmgn_token_url(chain_id, address)


_NOISY_HEADER_TAG_PREFIXES = (
    "🔴 ULTRA DEGEN",
    "🟡 SPECULATIVE",
    "🟢 CLEAN",
    "🔥 STRONG",
    "⚡ EARLY",
    "🔥 VOL ",
)


def _header_tag_priority(tag: str) -> int:
    t = tag.upper()
    if t.startswith("⚠️ COPYCAT"):
        return 0
    if "PRE-BOND" in t:
        return 1
    if "PROVEN DEV" in t:
        return 2
    if "DEX PAID" in t:
        return 3
    if "CTO" in t:
        return 4
    if "INSIDER" in t:
        return 5
    if "SIDEWAYS + WHALE" in t:
        return 6
    if "× SIZE" in t or "X SIZE" in t:
        return 7
    if "BOOST " in t:
        return 8
    if "90S HOLD" in t:
        return 9
    return 10


def cap_header_tags(chain_tag: str, extra_tags: list[str], *, max_extra: int = 2) -> list[str]:
    """Deduplicates, drops noisy tags, and caps header to [chain_tag] + top max_extra tags."""
    out: list[str] = []
    ch_clean = str(chain_tag or "").strip()
    if ch_clean:
        out.append(ch_clean)
    ch_low = ch_clean.lower()
    seen: set[str] = {ch_low} if ch_low else set()
    kept: list[tuple[int, int, str]] = []
    for idx, raw in enumerate(extra_tags or []):
        tag = str(raw or "").strip()
        if not tag:
            continue
        tag_up = tag.upper()
        if any(tag_up.startswith(pfx) for pfx in _NOISY_HEADER_TAG_PREFIXES):
            continue
        tag_low = tag.lower()
        if tag_low in seen:
            continue
        seen.add(tag_low)
        kept.append((_header_tag_priority(tag), idx, tag))
    kept.sort(key=lambda item: (item[0], item[1]))
    out.extend(tag for _, _, tag in kept[: max(0, int(max_extra))])
    return out


def format_thesis_quote_block(
    thesis_text: str,
    *,
    translated_text: str = "",
    max_inline: int = 600,
    max_expand: int = 1200,
) -> str:
    """Formats a thesis quote: open inline up to max_inline chars, expandable up to max_expand (no bogus ellipsis)."""
    tr_clean = str(translated_text or "").strip()
    if tr_clean:
        src = tr_clean
        is_tr = True
    else:
        src = _strip_raw_urls(thesis_text)
        is_tr = False
    if not src:
        return ""
    if len(src) <= max_inline:
        if is_tr:
            return f"💬 🌐 {html.escape(src)}"
        return f'💬 <i>"{html.escape(src)}"</i>'
    if len(src) <= max_expand:
        trimmed = src
    else:
        window = src[:max_expand]
        cut = window.rfind(" ")
        min_cut = max(int(max_expand * 0.65), max_inline)
        trimmed = window[: cut if cut >= min_cut else max_expand].rstrip(" ,;:-") + "…"
    if is_tr:
        return f"<blockquote expandable>💬 🌐 {html.escape(trimmed)}</blockquote>"
    return f'<blockquote expandable>💬 <i>"{html.escape(trimmed)}"</i></blockquote>'


def _patch_keyboard_action_row(
    markup: dict[str, Any] | None,
    ca: str,
    new_mc_btn: dict[str, Any] | None = None,
    tab: str | None = None,  # "overview" | "holders" | "dossier"
    dossier_handle: str = "",
) -> dict[str, Any] | None:
    """Обновляет кнопку MC и/или legacy-переключатель (поддерживает v7 1-row [GMGN, MC] и legacy 2-row)."""
    if not isinstance(markup, dict):
        return markup
    ca_low = ca.lower()
    kb = markup.get("inline_keyboard") or []
    new_kb: list[list[dict[str, Any]]] = []
    for row in kb:
        mc_idx = next(
            (
                i
                for i, btn in enumerate(row)
                if str((btn or {}).get("callback_data") or "").lower() == f"ref:{ca_low}"
            ),
            -1,
        )
        if mc_idx < 0:
            new_kb.append([dict(btn) for btn in row])
            continue
        new_row = [dict(btn) for btn in row]
        if new_mc_btn is not None:
            new_row[mc_idx] = dict(new_mc_btn)
        if mc_idx == 0 and tab is not None and len(new_row) >= 2:
            existing_dos_h = ""
            for btn in new_row:
                cb_s = str(btn.get("callback_data") or "")
                if cb_s.lower().startswith("dos:"):
                    existing_dos_h = cb_s[4:].strip()
                    break
            eff_dos_h = _truncate_dos_handle(existing_dos_h or dossier_handle)
            if len(new_row) >= 3:
                if tab == "holders":
                    new_row[1] = {"text": "Overview", "callback_data": f"ref:{ca}", "style": "primary"}
                else:
                    new_row[1] = {"text": "Holders", "callback_data": f"hld:{ca}"}
                if tab == "dossier":
                    new_row[2] = {"text": "Overview", "callback_data": f"ref:{ca}", "style": "primary"}
                elif eff_dos_h:
                    new_row[2] = {"text": "Dossier", "callback_data": f"dos:{eff_dos_h}"}
            else:
                cb1_low = str(new_row[1].get("callback_data") or "").lower()
                if cb1_low.startswith("dos:") or (cb1_low == f"ref:{ca_low}" and eff_dos_h):
                    if tab == "overview":
                        if eff_dos_h:
                            new_row[1] = {"text": "Dossier", "callback_data": f"dos:{eff_dos_h}"}
                    else:
                        new_row[1] = {"text": "Overview", "callback_data": f"ref:{ca}", "style": "primary"}
                elif cb1_low in (f"hld:{ca_low}", f"flw:{ca_low}", f"ref:{ca_low}"):
                    if tab == "overview":
                        new_row[1] = {"text": "Holders", "callback_data": f"hld:{ca}"}
                    else:
                        new_row[1] = {"text": "Overview", "callback_data": f"ref:{ca}", "style": "primary"}
        new_kb.append(new_row)
    return {"inline_keyboard": new_kb}


def _visible_html_len(text: str) -> int:
    """Считает видимую длину HTML в UTF-16 code units (Telegram проверяет лимит 1024 именно в UTF-16)."""
    plain = html.unescape(re.sub(r"<[^>]+>", "", text))
    return len(plain.encode("utf-16-le")) // 2


def _balance_html_tags(text: str) -> str:
    """Закрывает любые случайно незакрытые Telegram HTML-теги (защита от 400 parse entities)."""
    stack: list[str] = []
    for m in re.finditer(r"<(/?)(b|i|code|pre|s|u|a|blockquote|tg-emoji)\b[^>]*>", text, re.IGNORECASE):
        is_close = bool(m.group(1))
        tag = m.group(2).lower()
        if not is_close:
            stack.append(tag)
        else:
            for idx in range(len(stack) - 1, -1, -1):
                if stack[idx] == tag:
                    stack.pop(idx)
                    break
    if not stack:
        return text
    return text + "".join(f"</{t}>" for t in reversed(stack))


def _trim_caption_html(text: str, limit: int = 1000) -> str:
    """
    Безопасно подрезает подпись фото под лимит Telegram 1024 UTF-16 code units:
    1) сначала убирает AI-хвост (если есть);
    2) затем сокращает строки внутри основного <blockquote> (сохраняя <code>CA</code> и шапку!);
    3) затем построчно с конца (не трогая <code>0x...</code> CA, если возможно) и балансирует HTML-теги.
    """
    if _visible_html_len(text) <= limit:
        return text

    cur = text
    # 1. Пробуем убрать AI-хвост (курсивный последний абзац вне <blockquote>)
    if "\n\n" in cur:
        head, tail = cur.rsplit("\n\n", 1)
        if "<i>" in tail and "</i>" in tail and "<blockquote>" not in tail:
            cur = head
            if _visible_html_len(cur) <= limit:
                return _balance_html_tags(cur)

    # 2. Пробуем подрезать строки снизу внутри основного <blockquote> (сохраняя CA и соцсети)
    m_bq = re.search(r"<blockquote>(.*?)</blockquote>", cur, flags=re.DOTALL)
    if m_bq:
        bq_lines = m_bq.group(1).splitlines()
        while len(bq_lines) > 2 and _visible_html_len(cur) > limit:
            bq_lines.pop()
            new_bq = "<blockquote>" + "\n".join(bq_lines) + "</blockquote>"
            cur = _replace_metrics_blockquote(cur, new_bq)
        if _visible_html_len(cur) <= limit:
            return _balance_html_tags(cur)

    # 3. Подрезаем с конца, сохраняя строку CA (<code>0x...</code> или Solana Base58), если она есть
    lines = cur.splitlines()
    ca_pat = re.compile(r"^<code>(?:0x[0-9a-fA-F]{40}|[1-9A-HJ-NP-Za-km-z]{32,44})</code>$")
    while len(lines) > 1 and _visible_html_len("\n".join(lines)) > limit:
        drop_idx = len(lines) - 1
        if ca_pat.match(lines[drop_idx].strip()) and len(lines) > 2:
            drop_idx = len(lines) - 2
        removed = lines.pop(drop_idx)
        if "</blockquote>" in removed and "<blockquote>" not in removed and drop_idx > 0:
            lines[drop_idx - 1] = lines[drop_idx - 1] + "</blockquote>"
    out = _balance_html_tags("\n".join(lines))
    if _visible_html_len(out) <= limit:
        return out

    # 4. Жёсткий фоллбэк на случай одной гигантской строки > limit
    plain = html.unescape(re.sub(r"<[^>]+>", "", out))
    trimmed = plain[: max(1, limit - 2)]
    while len(trimmed.encode("utf-16-le")) // 2 > limit - 1 and len(trimmed) > 1:
        trimmed = trimmed[:-1]
    return html.escape(trimmed + "…")


def is_sane_mcap_for_liq(mcap: float, liq_usd: float) -> bool:
    """Rejects non-finite, >$5B, or physically implausible MC/Liq glitch ticks."""
    try:
        mc = float(mcap or 0.0)
        liq = float(liq_usd or 0.0)
    except (TypeError, ValueError):
        return False
    if not math.isfinite(mc) or mc <= 0.0 or mc > 5_000_000_000.0:
        return False
    if not math.isfinite(liq):
        return False
    if liq > 0.0:
        if liq < 100_000.0 and (mc / liq) > 100.0:
            return False
        if (mc / liq) > 250.0:
            return False
    return True


def confirm_peak_mcap_tick(
    rec: dict[str, Any],
    cur_mcap: float,
    entry_mcap: float,
    liq_usd: float,
    *,
    min_liq: float = 3_000.0,
    jump_ratio: float = 2.5,
) -> tuple[bool, float]:
    """2-tick confirmation for big MC jumps (>jump_ratio) to kill 1-tick DexScreener spikes."""
    try:
        cur = float(cur_mcap or 0.0)
        ent = float(entry_mcap or 0.0)
        liq = float(liq_usd or 0.0)
    except (TypeError, ValueError):
        rec["pending_spike_mcap"] = 0.0
        return False, 0.0
    if cur <= 0.0 or ent <= 0.0 or liq < min_liq or not is_sane_mcap_for_liq(cur, liq):
        rec["pending_spike_mcap"] = 0.0
        return False, 0.0
    anchor = max(
        float(rec.get("confirmed_mcap") or 0.0),
        float(rec.get("peak_mcap") or 0.0),
        ent,
    )
    if cur <= anchor * jump_ratio:
        rec["confirmed_mcap"] = cur
        rec["pending_spike_mcap"] = 0.0
        return True, cur
    pending = float(rec.get("pending_spike_mcap") or 0.0)
    if pending > 0.0 and cur >= pending * 0.70:
        confirmed = min(pending, cur)
        rec["confirmed_mcap"] = confirmed
        rec["pending_spike_mcap"] = 0.0
        return True, confirmed
    rec["pending_spike_mcap"] = cur
    return False, 0.0


def _is_sane_pair_mcap(pair: dict[str, Any]) -> bool:
    """Rejects DexScreener pools with glitched $5B+ / inflated MC-to-liquidity ratios."""
    try:
        mc = float(pair.get("marketCap") or pair.get("fdv") or 0.0)
        liq = float((pair.get("liquidity") or {}).get("usd") or 0.0)
    except (TypeError, ValueError):
        return False
    if mc <= 0.0:
        return math.isfinite(mc)
    return is_sane_mcap_for_liq(mc, liq)


def _pair_metric(pair: dict[str, Any], section: str, key: str) -> float:
    obj = pair.get(section)
    if not isinstance(obj, dict):
        return 0.0
    try:
        v = float(obj.get(key) or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return v if math.isfinite(v) and v > 0.0 else 0.0


def _pair_txns_count(pair: dict[str, Any], tf: str) -> int:
    txns = pair.get("txns")
    if not isinstance(txns, dict):
        return 0
    bucket = txns.get(tf)
    if not isinstance(bucket, dict):
        return 0
    try:
        return max(0, int(bucket.get("buys") or 0)) + max(0, int(bucket.get("sells") or 0))
    except (TypeError, ValueError):
        return 0


def is_one_sided_dex_pair(p: dict[str, Any] | None) -> bool:
    """Returns True when DexScreener liquidity is heavily one-sided (<20% quote token, e.g. empty DLMM bins)."""
    if not isinstance(p, dict):
        return False
    liq_obj = p.get("liquidity") if isinstance(p.get("liquidity"), dict) else {}
    liq = float(liq_obj.get("usd") or 0.0) if liq_obj else 0.0
    q_amt = float(liq_obj.get("quote") or 0.0) if liq_obj else 0.0
    b_amt = float(liq_obj.get("base") or 0.0) if liq_obj else 0.0
    try:
        px_usd = float(p.get("priceUsd") or 0.0)
        px_nat = float(p.get("priceNative") or 0.0)
    except (TypeError, ValueError):
        return False
    if liq > 0.0 and q_amt > 0.0 and b_amt > 0.0 and px_usd > 0.0 and px_nat > 0.0:
        q_usd_val = q_amt * (px_usd / px_nat)
        b_usd_val = b_amt * px_usd
        tot_est = b_usd_val + q_usd_val
        if 0.5 * liq <= tot_est <= 2.0 * liq and (q_usd_val / max(tot_est, 1.0)) < 0.20:
            return True
    return False


def evaluate_weak_5m_signal(
    rec: dict[str, Any],
    best_pair: dict[str, Any] | None,
    cur_mcap: float,
    liq_usd: float,
    age_since_alert_min: float,
) -> dict[str, Any] | None:
    """Anti-casino 5m reality check for early (<$200K) entries fading with weak buy flow."""
    if not isinstance(rec, dict) or not isinstance(best_pair, dict):
        return None
    if rec.get("weak_5m_alerted") or rec.get("lead_exit_alerted"):
        return None
    if not (4.5 <= float(age_since_alert_min or 0.0) <= 12.0):
        return None
    entry_mcap = float(rec.get("entry_mcap") or 0.0)
    peak_mcap = max(float(rec.get("peak_mcap") or 0.0), entry_mcap)
    if entry_mcap <= 0.0 or entry_mcap >= 200_000.0:
        return None
    if peak_mcap >= entry_mcap * 1.35 or cur_mcap <= 0.0 or cur_mcap > entry_mcap * 0.88:
        return None
    if is_one_sided_dex_pair(best_pair):
        return None
    tx_m5 = (best_pair.get("txns") or {}).get("m5") or {}
    b5 = int(tx_m5.get("buys") or 0)
    s5 = int(tx_m5.get("sells") or 0)
    tot5 = b5 + s5
    m5_buys_pct = (b5 / tot5) if tot5 > 0 else 0.0
    vol_m5 = float((best_pair.get("volume") or {}).get("m5") or 0.0)
    weak_buys = tot5 >= 4 and m5_buys_pct <= 0.48
    weak_vol = vol_m5 < max(2_000.0, float(liq_usd or 0.0) * 0.12)
    if not (weak_buys or weak_vol):
        return None
    reason = f"{m5_buys_pct * 100.0:.0f}% buys" if weak_buys else "vol fading"
    return {
        "pct": (cur_mcap / entry_mcap - 1.0) * 100.0,
        "reason": reason,
        "entry_mcap": entry_mcap,
        "cur_mcap": cur_mcap,
    }


def evaluate_lp_drain_signal(
    rec: dict[str, Any],
    best_pair: dict[str, Any] | None,
    cur_mcap: float,
    liq_usd: float,
    age_since_alert_min: float,
    *,
    dead_side_pool: bool = False,
) -> dict[str, Any] | None:
    """AMM sqrt(P)-adjusted LP removal alarm requiring 2 consecutive ticks."""
    if not isinstance(rec, dict) or not isinstance(best_pair, dict):
        return None
    if rec.get("lp_drain_alerted") or float(age_since_alert_min or 0.0) > 24.0 * 60.0:
        return None
    ref_liq = max(float(rec.get("entry_liq") or 0.0), float(rec.get("peak_liq") or 0.0))
    liq_f = float(liq_usd or 0.0)
    if ref_liq < 10_000.0 or liq_f <= 0.0 or dead_side_pool or is_one_sided_dex_pair(best_pair):
        rec["_lp_drain_ticks"] = 0
        return None
    ref_mc = float(rec.get("peak_liq_mcap") or rec.get("peak_mcap") or rec.get("entry_mcap") or 0.0)
    drop_pct = (1.0 - liq_f / ref_liq) * 100.0
    price_ratio = max(0.01, min(1.0, float(cur_mcap or 0.0) / max(ref_mc, 1.0)))
    expected_liq = ref_liq * math.sqrt(price_ratio)
    real_lp_ratio = liq_f / max(expected_liq, 1.0)
    cond = bool(
        (drop_pct >= 40.0 and real_lp_ratio <= 0.68)
        or (liq_f < 3_000.0 and ref_liq >= 12_000.0)
    )
    if not cond:
        rec["_lp_drain_ticks"] = 0
        return None
    ticks = int(rec.get("_lp_drain_ticks") or 0) + 1
    rec["_lp_drain_ticks"] = ticks
    if ticks < 2:
        return None
    return {
        "ref_liq": ref_liq,
        "cur_liq": liq_f,
        "drop_pct": drop_pct,
        "real_lp_ratio": real_lp_ratio,
    }


def evaluate_revival_signal(
    rec: dict[str, Any],
    best_pair: dict[str, Any] | None,
    cur_mcap: float,
    liq_usd: float,
    age_since_alert_min: float,
    *,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Detects live second-wave reclaim after a deep pit without LP drain."""
    if not isinstance(rec, dict) or not isinstance(best_pair, dict):
        return None
    if rec.get("revival_alerted") or rec.get("lp_drain_alerted"):
        return None
    age_f = float(age_since_alert_min or 0.0)
    liq_f = float(liq_usd or 0.0)
    if not (25.0 <= age_f <= 48.0 * 60.0) or liq_f < 15_000.0 or is_one_sided_dex_pair(best_pair):
        return None
    now = float(now_ts if now_ts is not None else time.time())
    last_sw = float(rec.get("second_wave_alerted_at") or 0.0)
    if last_sw > 0.0 and (now - last_sw) < 900.0:
        return None
    entry_mcap = float(rec.get("entry_mcap") or 0.0)
    peak_mcap = max(float(rec.get("peak_mcap") or 0.0), entry_mcap)
    min_mc = float(rec.get("min_mcap") or entry_mcap)
    if entry_mcap <= 0.0 or min_mc <= 0.0 or cur_mcap <= 0.0:
        return None
    had_pit = bool(
        min_mc <= entry_mcap * 0.65
        or (peak_mcap >= entry_mcap * 1.8 and min_mc <= peak_mcap * 0.50)
    )
    if not had_pit or cur_mcap < min_mc * 1.45 or cur_mcap < entry_mcap * 0.85:
        return None
    vol_m5 = float((best_pair.get("volume") or {}).get("m5") or 0.0)
    if vol_m5 < max(5_000.0, liq_f * 0.30):
        return None
    tx_m5 = (best_pair.get("txns") or {}).get("m5") or {}
    b5 = int(tx_m5.get("buys") or 0)
    s5 = int(tx_m5.get("sells") or 0)
    tot5 = b5 + s5
    if tot5 < 15 or (b5 / tot5) < 0.62:
        return None
    try:
        pc_m5 = float((best_pair.get("priceChange") or {}).get("m5") or 0.0)
        pc_h1 = float((best_pair.get("priceChange") or {}).get("h1") or 0.0)
    except (TypeError, ValueError):
        return None
    if pc_m5 < 8.0 or pc_h1 < 15.0:
        return None
    return {
        "bounce_pct": (cur_mcap / min_mc - 1.0) * 100.0,
        "min_mcap": min_mc,
        "vol_m5": vol_m5,
        "buys_pct": (b5 / tot5) * 100.0,
    }


def format_weak_5m_reply(chain_id: str, ca: str, sym_raw: str, sig: dict[str, Any]) -> str:
    g_url = html.escape(format_gmgn_token_url(chain_id, ca), quote=True)
    sym = html.escape(str(sym_raw or "TOKEN").lstrip("$"))
    return (
        f'⚠️ <b>WEAK 5M</b> · <a href="{g_url}"><b>${sym}</b></a> · '
        f'<code>{float(sig["pct"]):+.0f}%</code> '
        f'(<code>{format_usd(sig["entry_mcap"])} → {format_usd(sig["cur_mcap"])}</code>) · '
        f'<i>{html.escape(str(sig["reason"]))}</i>'
    )


def format_lp_drain_reply(chain_id: str, ca: str, sym_raw: str, cur_mcap: float, sig: dict[str, Any]) -> str:
    g_url = html.escape(format_gmgn_token_url(chain_id, ca), quote=True)
    sym = html.escape(str(sym_raw or "TOKEN").lstrip("$"))
    return (
        f'🚨 <b>LP DRAIN</b> · <a href="{g_url}"><b>${sym}</b></a> · '
        f'Liq <code>{format_usd(sig["ref_liq"])} → {format_usd(sig["cur_liq"])}</code> '
        f'(<code>-{float(sig["drop_pct"]):.0f}%</code>) · MC <code>{format_usd(cur_mcap)}</code>'
    )


def format_revival_reply(chain_id: str, ca: str, sym_raw: str, cur_mcap: float, sig: dict[str, Any]) -> str:
    g_url = html.escape(format_gmgn_token_url(chain_id, ca), quote=True)
    sym = html.escape(str(sym_raw or "TOKEN").lstrip("$"))
    return (
        f'♻️ <b>REVIVAL</b> · <a href="{g_url}"><b>${sym}</b></a> · '
        f'<code>+{float(sig["bounce_pct"]):.0f}% off low</code> · '
        f'MC <code>{format_usd(cur_mcap)}</code> · '
        f'5m <code>{format_usd(sig["vol_m5"])}</code> (<code>{float(sig["buys_pct"]):.0f}% B</code>)'
    )


def evaluate_fading_peak_signal(
    rec: dict[str, Any],
    best_pair: dict[str, Any] | None,
    cur_mcap: float,
    liq_usd: float,
    age_since_alert_min: float,
) -> dict[str, Any] | None:
    """Early take-profit warning on a 2x+ runner showing real distribution (-22..-34% off ATH, >=62% sells)."""
    if not isinstance(rec, dict) or not isinstance(best_pair, dict):
        return None
    if rec.get("fading_peak_alerted") or float(age_since_alert_min or 0.0) > 24.0 * 60.0:
        return None
    entry_mcap = float(rec.get("entry_mcap") or 0.0)
    peak_mcap = float(rec.get("peak_mcap") or 0.0)
    liq_f = float(liq_usd or 0.0)
    if entry_mcap <= 0.0 or peak_mcap < entry_mcap * 2.0 or cur_mcap < entry_mcap * 1.15:
        return None
    if liq_f < 10_000.0 or is_one_sided_dex_pair(best_pair):
        return None
    drawdown_pct = ((peak_mcap - cur_mcap) / peak_mcap) * 100.0
    if not (22.0 <= drawdown_pct <= 34.0):
        return None
    tx_m5 = (best_pair.get("txns") or {}).get("m5") or {}
    b5 = int(tx_m5.get("buys") or 0)
    s5 = int(tx_m5.get("sells") or 0)
    tot5 = b5 + s5
    if tot5 < 10:
        return None
    buys_pct_m5 = b5 / tot5
    if buys_pct_m5 > 0.38:
        return None
    vol_m5 = float((best_pair.get("volume") or {}).get("m5") or 0.0)
    if vol_m5 < max(5_000.0, liq_f * 0.15):
        return None
    return {
        "drawdown_pct": drawdown_pct,
        "peak_mult": peak_mcap / entry_mcap,
        "buys_pct": buys_pct_m5 * 100.0,
        "vol_m5": vol_m5,
    }


def format_fading_peak_reply(chain_id: str, ca: str, sym_raw: str, cur_mcap: float, sig: dict[str, Any]) -> str:
    g_url = html.escape(format_gmgn_token_url(chain_id, ca), quote=True)
    sym = html.escape(str(sym_raw or "TOKEN").lstrip("$"))
    return (
        f'⚠️ <b>FADING PEAK</b> · <a href="{g_url}"><b>${sym}</b></a> · '
        f'<code>-{float(sig["drawdown_pct"]):.0f}% off ×{float(sig["peak_mult"]):.1f}</code> · '
        f'<code>{float(sig["buys_pct"]):.0f}% B</code> · MC <code>{format_usd(cur_mcap)}</code>'
    )


def evaluate_midcap_accumulation(
    accum_rec: dict[str, Any] | None,
    best_pair: dict[str, Any] | None,
    mcap_val: float,
    liq_usd: float,
    age_min: float | None,
    *,
    now_ts: float | None = None,
    chain: str = "",
) -> dict[str, Any] | None:
    """Detects 24h multi-wave stealth whale accumulation on liquid midcaps (L2: $100K+/$20K+, Core: $200K+/$50K+)."""
    if not isinstance(accum_rec, dict) or not isinstance(best_pair, dict):
        return None
    ch_l = str(chain or best_pair.get("chainId") or "").strip().lower()
    is_l2 = ch_l in ("xlayer", "x-layer", "ink")
    mc_f = float(mcap_val or 0.0)
    liq_f = float(liq_usd or 0.0)
    min_mc = 100_000.0 if is_l2 else 200_000.0
    min_liq = 20_000.0 if is_l2 else 50_000.0
    if not (min_mc <= mc_f <= 10_000_000.0) or liq_f < min_liq:
        return None
    if age_min is not None and float(age_min) < 30.0:
        return None
    if is_one_sided_dex_pair(best_pair):
        return None
    pc = best_pair.get("priceChange") or {}
    try:
        pc_h1 = float(pc.get("h1") or 0.0)
        pc_m5 = float(pc.get("m5") or 0.0)
    except (TypeError, ValueError):
        return None
    if pc_h1 >= 35.0 or pc_m5 >= 18.0:
        return None
    now = float(now_ts if now_ts is not None else time.time())
    buyers_map = accum_rec.get("buyers") if isinstance(accum_rec.get("buyers"), dict) else {}
    fresh_buyers: list[dict[str, Any]] = []
    for b in buyers_map.values():
        if not isinstance(b, dict):
            continue
        last_t = float(b.get("last_ts") or 0.0)
        if last_t <= 0.0 or (now - last_t) > 86_400.0:
            continue
        usd_v = float(b.get("usd") or 0.0)
        if usd_v < 300.0:
            continue
        fresh_buyers.append(b)
    if len(fresh_buyers) < 2:
        return None
    min_ts = min(float(b.get("first_ts") or b.get("last_ts") or now) for b in fresh_buyers)
    max_ts = max(float(b.get("last_ts") or now) for b in fresh_buyers)
    span_min = max(0.0, (max_ts - min_ts) / 60.0)
    if span_min < 10.0:
        return None
    whale_cnt = len(fresh_buyers)
    proven_cnt = sum(1 for b in fresh_buyers if b.get("is_proven"))
    total_usd = sum(float(b.get("usd") or 0.0) for b in fresh_buyers)
    if not ((whale_cnt >= 3 and total_usd >= 4_000.0) or (proven_cnt >= 2 and total_usd >= 2_500.0)):
        return None
    w_mc_num = sum(float(b.get("usd") or 0.0) * float(b.get("entry_mcap") or 0.0) for b in fresh_buyers if float(b.get("entry_mcap") or 0.0) > 0.0)
    w_mc_den = sum(float(b.get("usd") or 0.0) for b in fresh_buyers if float(b.get("entry_mcap") or 0.0) > 0.0)
    avg_entry_mc = (w_mc_num / w_mc_den) if w_mc_den > 0.0 else 0.0
    return {
        "whale_cnt": whale_cnt,
        "proven_cnt": proven_cnt,
        "total_usd": round(total_usd, 1),
        "span_hours": round(span_min / 60.0, 1),
        "first_ts": round(min_ts, 1),
        "avg_entry_mcap": round(avg_entry_mc, 1),
        "buyers": {str(b.get("handle") or "whale"): float(b.get("usd") or 0.0) for b in fresh_buyers},
    }


def compute_whale_entry_gap_pct(cur_mcap: float, whale_entry_mcap: float) -> float | None:
    """Returns % price/MC gap from whale's entry MC to current alert MC."""
    cm = float(cur_mcap or 0.0)
    wm = float(whale_entry_mcap or 0.0)
    if cm <= 0.0 or wm <= 0.0 or not math.isfinite(cm) or not math.isfinite(wm):
        return None
    return (cm / wm - 1.0) * 100.0


def format_whale_gap_badge(cur_mcap: float, whale_entry_mcap: float) -> str:
    """Human-readable gap label vs whale entry (warns when chasing >+20%)."""
    gap = compute_whale_entry_gap_pct(cur_mcap, whale_entry_mcap)
    if gap is None:
        return ""
    if gap > 20.0:
        return f"⚠️ +{gap:.0f}% vs whale · wait dip"
    if abs(gap) < 1.0:
        return "vs whale ~0%"
    return f"vs whale {gap:+.0f}%"


def evaluate_conviction_entry_badge(
    *,
    setup: str,
    mcap_val: float,
    liq_usd: float,
    best_pair: dict[str, Any] | None = None,
    whale_entry_mcap: float = 0.0,
    hold_60s_confirmed: bool = False,
    whale_count: int = 1,
    proven_count: int = 0,
    top10_pct: float = 0.0,
    bundle_pct: float = 0.0,
    dev_pct: float = 0.0,
) -> dict[str, Any]:
    """Unified 1-line entry-quality verdict across all 4 alert sources."""
    st_l = str(setup or "").strip().lower()
    liq_f = float(liq_usd or 0.0)
    gap_pct = compute_whale_entry_gap_pct(mcap_val, whale_entry_mcap)
    pc_m5 = 0.0
    is_sell_dumping = False
    if isinstance(best_pair, dict):
        try:
            pc_m5 = float((best_pair.get("priceChange") or {}).get("m5") or 0.0)
        except (TypeError, ValueError):
            pc_m5 = 0.0
        tx_m5 = (best_pair.get("txns") or {}).get("m5") or {}
        b5 = int(tx_m5.get("buys") or 0)
        s5 = int(tx_m5.get("sells") or 0)
        tot5 = b5 + s5
        if tot5 >= 10 and (b5 / tot5) < 0.48:
            is_sell_dumping = True

    overheated = bool(
        (gap_pct is not None and gap_pct > 20.0)
        or pc_m5 >= 35.0
        or is_sell_dumping
    )
    if overheated:
        reason = "whale_gap" if (gap_pct is not None and gap_pct > 20.0) else ("pc_m5" if pc_m5 >= 35.0 else "sell_flow")
        return {
            "tier": "wait_dip",
            "label": "⏳ WAIT DIP",
            "whale_gap_pct": gap_pct,
            "pc_m5": pc_m5,
            "liq_usd": liq_f,
            "reason": reason,
        }

    safety_ok = bool(
        (top10_pct <= 0.0 or top10_pct <= 28.0)
        and bundle_pct < 15.0
        and dev_pct <= 5.0
    )
    high_conv_source = bool(
        st_l in ("pre_pump", "smart_dip_reclaim", "midcap_accum", "god", "vip2", "shadow_swing_combo")
        or (st_l in ("volume_breakout", "sideways_whale") and liq_f >= 40_000.0)
        or proven_count >= 1
        or whale_count >= 2
    )
    if liq_f >= 30_000.0 and hold_60s_confirmed and safety_ok and high_conv_source:
        return {
            "tier": "buy_1x",
            "label": "🟢 BUY · 1×",
            "whale_gap_pct": gap_pct,
            "pc_m5": pc_m5,
            "liq_usd": liq_f,
            "reason": "conviction_ok",
        }
    return {
        "tier": "buy_05x",
        "label": "🟡 BUY · 0.5×",
        "whale_gap_pct": gap_pct,
        "pc_m5": pc_m5,
        "liq_usd": liq_f,
        "reason": "thin_liq" if liq_f < 30_000.0 else "partial_confirm",
    }


def format_conviction_entry_line(ev: dict[str, Any] | None) -> str:
    """Renders crisp 1-line HTML entry verdict (zero nested blockquotes or [S]/[A]/[B])."""
    if not isinstance(ev, dict):
        return ""
    tier = str(ev.get("tier") or "")
    gap = ev.get("whale_gap_pct")
    pc_m5 = float(ev.get("pc_m5") or 0.0)
    liq_f = float(ev.get("liq_usd") or 0.0)
    if tier == "buy_1x":
        tail = ""
        if gap is not None:
            gap_s = "~0%" if abs(float(gap)) < 1.0 else f"{float(gap):+.0f}%"
            tail = f" · <code>vs whale {gap_s}</code>"
        return f"🟢 <b>BUY · 1×</b>{tail}"
    if tier == "buy_05x":
        if gap is not None:
            gap_s = "~0%" if abs(float(gap)) < 1.0 else f"{float(gap):+.0f}%"
            return f"🟡 <b>BUY · 0.5×</b> · <code>vs whale {gap_s}</code>"
        if 0.0 < liq_f < 30_000.0:
            return f"🟡 <b>BUY · 0.5×</b> · <code>Liq {format_usd(liq_f)}</code>"
        return "🟡 <b>BUY · 0.5×</b>"
    if tier == "wait_dip":
        parts: list[str] = []
        if gap is not None and float(gap) > 20.0:
            parts.append(f"<code>⚠️ +{float(gap):.0f}% vs whale</code>")
        if pc_m5 >= 35.0:
            parts.append(f"<code>5m +{pc_m5:.0f}%</code>")
        if not parts:
            parts.append("<code>sell flow</code>")
        return "⏳ <b>WAIT DIP</b> · " + " · ".join(parts)
    return ""


def estimate_dip_drawdown_pct(
    best_pair: dict[str, Any] | None,
    *,
    candles: list[list[float]] | None = None,
    cur_price: float = 0.0,
    tracked_peak_mcap: float = 0.0,
    cur_mcap: float = 0.0,
) -> float | None:
    """Estimates real % drawdown from recent high (prefers wick-capped OHLCV candles)."""
    if isinstance(candles, list) and len(candles) >= 4 and float(cur_price or 0.0) > 0.0:
        valid_c = [c for c in candles if isinstance(c, (list, tuple)) and len(c) >= 5 and float(c[2] or 0.0) > 0.0]
        if len(valid_c) >= 4:
            max_body = max(max(float(c[1]), float(c[4])) for c in valid_c)
            peak_hi = max(float(c[2]) for c in valid_c)
            peak_ref = min(peak_hi, max_body * 1.35) if max_body > 0.0 else peak_hi
            if peak_ref > 0.0:
                return max(0.0, (1.0 - float(cur_price) / peak_ref) * 100.0)
    candidates: list[float] = []
    tp = float(tracked_peak_mcap or 0.0)
    cm = float(cur_mcap or 0.0)
    if cm <= 0.0 and isinstance(best_pair, dict):
        cm = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
    if tp > cm > 0.0:
        candidates.append((1.0 - cm / tp) * 100.0)
    if isinstance(best_pair, dict):
        pc = best_pair.get("priceChange") or {}
        for k in ("h1", "h6", "h24"):
            try:
                v = float(pc.get(k) or 0.0)
            except (TypeError, ValueError):
                continue
            if v < 0.0 and math.isfinite(v):
                candidates.append(abs(v))
    return max(candidates) if candidates else None


def evaluate_smart_dip_reclaim(
    best_pair: dict[str, Any] | None,
    mcap_val: float,
    liq_usd: float,
    age_min: float | None,
    *,
    candles: list[list[float]] | None = None,
    cur_price: float = 0.0,
    tracked_peak_mcap: float = 0.0,
    has_proven_whale: bool = False,
    whale_buy_usd: float = 0.0,
    min_dd: float = 20.0,
    max_dd: float = 55.0,
    chain: str = "",
) -> dict[str, Any] | None:
    """Detects survivor token reclaiming a dip with calibrated Core vs L2 liquidity/flow floors."""
    if not isinstance(best_pair, dict):
        return None
    ch_l = str(chain or best_pair.get("chainId") or "").strip().lower()
    is_l2 = ch_l in ("xlayer", "x-layer", "ink")
    mc_f = float(mcap_val or 0.0)
    liq_f = float(liq_usd or 0.0)
    min_mc = 60_000.0 if is_l2 else 100_000.0
    max_mc = 5_000_000.0
    min_liq = 15_000.0 if is_l2 else 25_000.0
    if not (min_mc <= mc_f <= max_mc) or liq_f < min_liq:
        return None
    if mc_f < 150_000.0:
        min_ratio = 0.10 if is_l2 else 0.12
    elif mc_f < 500_000.0:
        min_ratio = 0.05 if is_l2 else 0.07
    elif mc_f < 2_000_000.0:
        min_ratio = 0.04
    else:
        min_ratio = 0.025
    if (liq_f / max(mc_f, 1.0)) < min_ratio:
        return None
    if age_min is None or float(age_min) < 30.0:
        return None
    if is_one_sided_dex_pair(best_pair) or not is_sane_mcap_for_liq(mc_f, liq_f):
        return None
    dd = estimate_dip_drawdown_pct(
        best_pair,
        candles=candles,
        cur_price=cur_price,
        tracked_peak_mcap=tracked_peak_mcap,
        cur_mcap=mc_f,
    )
    if dd is None or not (float(min_dd) <= dd <= float(max_dd)):
        return None
    tx_m5 = (best_pair.get("txns") or {}).get("m5") or {}
    b5 = int(tx_m5.get("buys") or 0)
    s5 = int(tx_m5.get("sells") or 0)
    tot5 = b5 + s5
    b5_ratio = (b5 / tot5) if tot5 > 0 else 0.0
    vol_m5 = float((best_pair.get("volume") or {}).get("m5") or 0.0)
    try:
        pc_m5 = float((best_pair.get("priceChange") or {}).get("m5") or 0.0)
    except (TypeError, ValueError):
        pc_m5 = 0.0
    min_tot5 = 6 if is_l2 else 10
    min_b5 = 4 if is_l2 else 6
    min_v5 = max(2_000.0, liq_f * 0.08) if is_l2 else max(6_000.0, liq_f * 0.15)
    flow_ok = bool(
        tot5 >= min_tot5
        and b5 >= min_b5
        and b5_ratio >= 0.58
        and vol_m5 >= min_v5
        and 1.5 <= pc_m5 < 40.0
    )
    proven_ok = bool(
        has_proven_whale
        and float(whale_buy_usd or 0.0) >= 500.0
        and -8.0 <= pc_m5 < 40.0
        and (tot5 < 8 or b5_ratio >= 0.50)
    )
    if not (flow_ok or proven_ok):
        return None
    return {
        "drawdown_pct": round(dd, 1),
        "vol_m5": round(vol_m5, 1),
        "buys_pct": round(b5_ratio * 100.0, 1),
        "pc_m5": round(pc_m5, 1),
        "mode": "proven_dip" if (proven_ok and not flow_ok) else "flow_reclaim",
    }


def build_position_guard_keyboard(chain_id: str, ca: str) -> dict[str, Any]:
    """1-row DM keyboard for Personal Position Guard alerts: [⚡ GMGN] [✅ Close]."""
    return {
        "inline_keyboard": [
            [
                {"text": "⚡ GMGN", "url": format_gmgn_token_url(chain_id, ca)},
                {"text": "✅ Close", "callback_data": f"posc:{ca}"},
            ]
        ]
    }


def evaluate_position_guard_alerts(
    pos: dict[str, Any],
    best_pair: dict[str, Any] | None,
    cur_mcap: float,
    liq_usd: float,
    *,
    confirm_state: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Evaluates a user's tracked position for ×2.0 TP, FADING PEAK, and LP DRAIN."""
    if not isinstance(pos, dict) or not isinstance(best_pair, dict):
        return ([], {})
    entry_mc = float(pos.get("entry_mcap") or 0.0)
    cm = float(cur_mcap or 0.0)
    liq_f = float(liq_usd or 0.0)
    if entry_mc <= 0.0 or cm <= 0.0 or not is_sane_mcap_for_liq(cm, liq_f):
        return ([], {})
    if is_one_sided_dex_pair(best_pair):
        return ([], {})

    now = float(now_ts if now_ts is not None else time.time())
    opened_at = float(pos.get("opened_at") or now)
    age_min = max(0.0, (now - opened_at) / 60.0)
    sym_raw = str(pos.get("symbol") or "TOKEN").lstrip("$")
    sym_esc = html.escape(sym_raw)
    chain_id = str(pos.get("chain") or "solana").lower()
    ca = str(pos.get("ca") or "")
    gmgn_u = html.escape(format_gmgn_token_url(chain_id, ca), quote=True)

    changed: dict[str, Any] = {}
    alerts: list[dict[str, Any]] = []

    rec_tmp: dict[str, Any] = {
        "entry_mcap": entry_mc,
        "peak_mcap": float(pos.get("peak_mcap") or entry_mc),
        "entry_liq": float(pos.get("entry_liq") or 0.0),
        "peak_liq": float(pos.get("peak_liq") or pos.get("entry_liq") or 0.0),
        "peak_liq_mcap": float(pos.get("peak_liq_mcap") or entry_mc),
        "fading_peak_alerted": bool(pos.get("alerted_fading")),
        "lp_drain_alerted": bool(pos.get("alerted_lp")),
        "_lp_drain_ticks": int(pos.get("_lp_drain_ticks") or 0),
    }
    if isinstance(confirm_state, dict):
        if "confirmed_mcap" in confirm_state:
            rec_tmp["confirmed_mcap"] = confirm_state["confirmed_mcap"]
        if "pending_spike_mcap" in confirm_state:
            rec_tmp["pending_spike_mcap"] = confirm_state["pending_spike_mcap"]

    prev_peak = float(rec_tmp["peak_mcap"])
    ok_peak, confirmed_mc = confirm_peak_mcap_tick(rec_tmp, cm, entry_mc, liq_f, min_liq=3_000.0)
    if isinstance(confirm_state, dict):
        if "confirmed_mcap" in rec_tmp:
            confirm_state["confirmed_mcap"] = rec_tmp["confirmed_mcap"]
        if "pending_spike_mcap" in rec_tmp:
            confirm_state["pending_spike_mcap"] = rec_tmp["pending_spike_mcap"]
    if ok_peak and confirmed_mc > prev_peak:
        rec_tmp["peak_mcap"] = confirmed_mc
        changed["peak_mcap"] = round(confirmed_mc, 2)

    if liq_f > float(rec_tmp["peak_liq"]):
        rec_tmp["peak_liq"] = liq_f
        rec_tmp["peak_liq_mcap"] = cm
        changed["peak_liq"] = round(liq_f, 2)
        changed["peak_liq_mcap"] = round(cm, 2)

    if not pos.get("alerted_2x") and ok_peak and confirmed_mc >= entry_mc * 2.0:
        mult = confirmed_mc / entry_mc
        changed["alerted_2x"] = True
        alerts.append({
            "kind": "target_2x",
            "text": (
                f'🚀 <b>×{mult:.1f} TARGET · <a href="{gmgn_u}">${sym_esc}</a></b>\n'
                f'↳ Entry <code>{format_usd(entry_mc)}</code> → <code>{format_usd(confirmed_mc)}</code> · Liq <code>{format_usd(liq_f)}</code>\n'
                f'💡 <b>Снимай тело, оставляй moonbag</b>'
            ),
        })

    if not pos.get("alerted_fading"):
        fp_sig = evaluate_fading_peak_signal(rec_tmp, best_pair, cm, liq_f, age_min)
        if fp_sig is not None:
            changed["alerted_fading"] = True
            alerts.append({
                "kind": "fading_peak",
                "text": (
                    f'⚠️ <b>FADING PEAK · <a href="{gmgn_u}">${sym_esc}</a></b>\n'
                    f'↳ <code>-{float(fp_sig["drawdown_pct"]):.0f}% off ×{float(fp_sig["peak_mult"]):.1f}</code> · '
                    f'<code>{float(fp_sig["buys_pct"]):.0f}% B</code> · MC <code>{format_usd(cm)}</code>\n'
                    f'<i>Your entry: {format_usd(entry_mc)}</i>'
                ),
            })

    if not pos.get("alerted_lp"):
        prev_lp_ticks = int(pos.get("_lp_drain_ticks") or 0)
        lp_sig = evaluate_lp_drain_signal(rec_tmp, best_pair, cm, liq_f, age_min)
        next_lp_ticks = int(rec_tmp.get("_lp_drain_ticks") or 0)
        if next_lp_ticks != prev_lp_ticks:
            changed["_lp_drain_ticks"] = next_lp_ticks
        if lp_sig is not None:
            changed["alerted_lp"] = True
            alerts.append({
                "kind": "lp_drain",
                "text": (
                    f'🚨 <b>LP DRAIN · <a href="{gmgn_u}">${sym_esc}</a></b>\n'
                    f'↳ Liq <code>{format_usd(lp_sig["ref_liq"])} → {format_usd(lp_sig["cur_liq"])}</code> '
                    f'(<code>-{float(lp_sig["drop_pct"]):.0f}%</code>) · MC <code>{format_usd(cm)}</code>\n'
                    f'<i>Your entry: {format_usd(entry_mc)}</i>'
                ),
            })

    return (alerts, changed)


def format_position_guard_event_dm(
    pos: dict[str, Any],
    *,
    kind: str,
    detail: str,
    cur_mcap: float = 0.0,
) -> str:
    """Formats loud DM alert for LEAD OUT / DEV DUMP on a user's tracked position."""
    sym_esc = html.escape(str(pos.get("symbol") or "TOKEN").lstrip("$"))
    chain_id = str(pos.get("chain") or "solana").lower()
    ca = str(pos.get("ca") or "")
    entry_mc = float(pos.get("entry_mcap") or 0.0)
    cm = float(cur_mcap or 0.0)
    gmgn_u = html.escape(format_gmgn_token_url(chain_id, ca), quote=True)
    hdr = "🚨 <b>DEV DUMP</b>" if kind == "dev_dump" else "🚪 <b>LEAD OUT</b>"
    delta_s, _ = _format_mc_delta(cm, entry_mc)
    delta_bit = f" (<b>{delta_s}</b>)" if delta_s else ""
    mc_bit = f" · MC <code>{format_usd(cm)}</code>{delta_bit}" if cm > 0.0 else ""
    entry_bit = f"Your entry: <code>{format_usd(entry_mc)}</code>" if entry_mc > 0.0 else ""
    return (
        f'{hdr} · <a href="{gmgn_u}"><b>${sym_esc}</b></a>\n'
        f'↳ {html.escape(str(detail or "Exit detected"))}{mc_bit}\n'
        f'<i>{entry_bit}</i>'
    )


def select_best_pair(pairs: list[dict[str, Any]], chain_id: str, token_address: str) -> dict[str, Any] | None:
    """Выбирает основной ЖИВОЙ и сбалансированный пул строго этого токена в нужной сети (защита от мёртвых/односторонних пулов)."""
    target_addr = token_address.lower()
    target_chain = chain_id.lower()
    matching = [
        p
        for p in pairs
        if isinstance(p, dict)
        and str(p.get("chainId") or "").lower() == target_chain
        and str((p.get("baseToken") or {}).get("address") or "").lower() == target_addr
    ]
    if not matching:
        return None
    sane = [p for p in matching if _is_sane_pair_mcap(p)]
    if not sane:
        return None

    def _rank_key(p: dict[str, Any]) -> tuple[float, float, int]:
        return (
            _pair_metric(p, "liquidity", "usd"),
            _pair_metric(p, "volume", "h1"),
            _pair_txns_count(p, "h1"),
        )

    # Prefer balanced pools whenever balanced liquid pools (>= $5K) exist
    balanced_liquid = [
        p for p in sane
        if _pair_metric(p, "liquidity", "usd") >= 5_000.0 and not is_one_sided_dex_pair(p)
    ]
    pool_space = balanced_liquid if balanced_liquid else sane

    active_liquid = [
        p
        for p in pool_space
        if _pair_metric(p, "liquidity", "usd") >= 1_000.0
        and (
            _pair_txns_count(p, "h1") >= 1
            or _pair_txns_count(p, "m5") >= 1
            or _pair_metric(p, "volume", "h1") >= 100.0
            or _pair_metric(p, "volume", "m5") >= 50.0
        )
    ]
    if active_liquid:
        top = max(active_liquid, key=_rank_key)
        top_liq = _pair_metric(top, "liquidity", "usd")
        top_vol_h1 = _pair_metric(top, "volume", "h1")
        top_vol_h24 = _pair_metric(top, "volume", "h24")
        top_tx_h1 = _pair_txns_count(top, "h1")
        top_tx_m5 = _pair_txns_count(top, "m5")
        if top_tx_m5 == 0 and (top_vol_h1 < 1_000.0 or top_tx_h1 == 0):
            override = [
                p
                for p in active_liquid
                if p is not top
                and _pair_metric(p, "liquidity", "usd") >= max(5_000.0, top_liq * 0.25)
                and _pair_txns_count(p, "m5") >= 2
                and _pair_metric(p, "volume", "h1") >= max(5_000.0, top_vol_h1 * 5.0)
            ]
            if override:
                return max(override, key=lambda p: (_pair_metric(p, "volume", "h1"), _pair_txns_count(p, "m5"), _pair_metric(p, "liquidity", "usd")))
        if top_vol_h1 < 500.0 and top_vol_h24 < 5_000.0:
            dead_override = [
                p
                for p in pool_space
                if p is not top
                and not is_one_sided_dex_pair(p)
                and _pair_metric(p, "liquidity", "usd") >= max(10_000.0, top_liq * 0.20)
                and _pair_metric(p, "volume", "h24") >= max(5_000.0, top_vol_h24 * 5.0)
            ]
            if dead_override:
                return max(dead_override, key=lambda p: (_pair_metric(p, "volume", "h24"), _pair_metric(p, "volume", "h1"), _pair_metric(p, "liquidity", "usd")))
        return top

    quiet_liquid = [p for p in pool_space if _pair_metric(p, "liquidity", "usd") >= 1_000.0]
    if quiet_liquid:
        return max(quiet_liquid, key=_rank_key)
    return max(pool_space, key=_rank_key)


def apply_jupiter_price_overlay(
    best_pair: dict[str, Any],
    jup_entry: dict[str, Any] | None,
) -> dict[str, Any]:
    """Overlays Jupiter v3 real-time USD price onto a DexScreener Solana pair via implied supply."""
    if not isinstance(best_pair, dict) or not isinstance(jup_entry, dict):
        return best_pair
    try:
        ds_mc = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
        ds_px = float(best_pair.get("priceUsd") or 0.0)
        ds_liq = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
        jup_px = float(jup_entry.get("usdPrice") or 0.0)
        jup_liq = float(jup_entry.get("liquidity") or 0.0)
    except (TypeError, ValueError):
        return best_pair
    if (
        ds_mc <= 0.0
        or ds_px <= 0.0
        or jup_px <= 0.0
        or not math.isfinite(ds_mc)
        or not math.isfinite(ds_px)
        or not math.isfinite(jup_px)
        or not math.isfinite(jup_liq)
        or jup_liq < 2_000.0
    ):
        return best_pair
    implied_supply = ds_mc / ds_px
    jup_mc = jup_px * implied_supply
    if not math.isfinite(jup_mc) or jup_mc <= 0.0:
        return best_pair
    ratio = jup_mc / ds_mc
    if ratio < 0.20 or ratio > 5.0:
        return best_pair
    if not is_sane_mcap_for_liq(jup_mc, ds_liq):
        return best_pair
    out = dict(best_pair)
    out["marketCap"] = round(jup_mc, 2)
    out["priceUsd"] = f"{jup_px:.12g}"
    out["_price_source"] = "jup_v3+ds"
    return out


def _is_mature_token(mcap_val: float, age_min: float | None) -> bool:
    """Тяжёлая или старая монета (MC >= $300K или возраст > 24ч) требует повышенного порога входа."""
    return (float(mcap_val or 0.0) >= 300_000.0) or (age_min is not None and float(age_min) > 1440.0)


def _early_badge(mcap_val: float) -> str:
    """Ранний тег (< $50K MC) без запрещённых тир-плашек [S]/[A]/[B]."""
    mc = float(mcap_val or 0.0)
    return "⚡ EARLY" if (0.0 < mc < 50_000.0) else ""


def _is_sideways_accumulation_entry(
    best_pair: dict[str, Any],
    age_min: float | None,
    liq_usd: float,
    total_buy_usd: float,
    single_buy_usd: float,
    top10_pct: float = 0.0,
    dev_pct: float = 0.0,
) -> bool:
    """Детектор сетапа «боковик + тяжёлый кит» (как кейс $善绵绵 на BSC до пампа)."""
    if age_min is None or float(age_min) < 120.0 or float(liq_usd or 0.0) < 40_000.0:
        return False
    if float(single_buy_usd or 0.0) < 8_000.0 and float(total_buy_usd or 0.0) < 15_000.0:
        return False
    pc = best_pair.get("priceChange") or {}
    try:
        pc_h1 = float(pc.get("h1") or 0.0)
        pc_m5 = float(pc.get("m5") or 0.0)
    except (TypeError, ValueError):
        return False
    if not (-25.0 <= pc_h1 <= 40.0) or abs(pc_m5) > 25.0:
        return False
    if top10_pct > 25.0 or dev_pct > 3.0:
        return False
    return True


def _has_volume_breakout(best_pair: dict[str, Any], liq_usd: float) -> bool:
    """Проверяет импульсный пробой объёмом (vol_5m >= 0.5*Liq и преобладание покупок)."""
    if liq_usd <= 0.0:
        return False
    vol_m5 = float((best_pair.get("volume") or {}).get("m5") or 0.0)
    tx_m5 = (best_pair.get("txns") or {}).get("m5") or {}
    b5 = int(tx_m5.get("buys") or 0)
    s5 = int(tx_m5.get("sells") or 0)
    tot5 = b5 + s5
    if tot5 < 12:
        return False
    return (vol_m5 >= liq_usd * 0.5) and ((b5 / tot5) >= 0.58)


def compute_alpha_score(
    *,
    whale_count: int = 1,
    ultra_count: int = 0,
    vip_count: int = 0,
    has_synergy: bool = False,
    conv_ratio: float = 0.0,
    total_buy_usd: float = 0.0,
    elapsed_s: float = 9999.0,
    top10_pct: float = 0.0,
    bundle_pct: float = 0.0,
    dev_pct: float = 0.0,
    buys_pct: int | None = None,
    has_breakout: bool = False,
    is_dex_paid: bool = False,
    is_fresh_migration: bool = False,
    shadow_hits: int = 0,
) -> int:
    """
    Внутренний Alpha Score (0..100) для фильтрации шума, звука HIGH CONVICTION (78+)
    и калибровки в ежедневном дайджесте (без каких-либо запрещённых [S]/[A]/[B] плашек).
    """
    score = 25
    if ultra_count >= 1:
        score += 14
    if vip_count >= 2:
        score += 10
    elif vip_count >= 1:
        score += 5
    if whale_count >= 3:
        score += 10
    elif whale_count >= 2:
        score += 5
    if has_synergy:
        score += 12

    if conv_ratio >= 2.5:
        score += 12
    if total_buy_usd >= 3000.0:
        score += 8
    elif total_buy_usd >= 1000.0:
        score += 4

    if whale_count >= 2:
        if elapsed_s <= 180.0:
            score += 10
        elif elapsed_s <= 600.0:
            score += 5

    if 0.0 < top10_pct <= 25.0:
        score += 8
    elif top10_pct > 36.0:
        score -= 10
    if bundle_pct < 10.0:
        score += 6
    elif bundle_pct >= 22.0:
        score -= 12
    if dev_pct >= 8.0:
        score -= 8

    if has_breakout:
        score += 8
    if buys_pct is not None and buys_pct >= 58:
        score += 5
    if is_dex_paid:
        score += 8
    if is_fresh_migration:
        score += 6
    if shadow_hits >= 1:
        score += 8

    return max(0, min(100, int(score)))


def _check_anti_chase(
    best_pair: dict[str, Any],
    age_min: float | None,
    *,
    is_solo: bool = False,
) -> tuple[bool, str]:
    """Отсекает входы в перегретый памп или явный слив (exit-liquidity protection)."""
    pc_raw = best_pair.get("priceChange") or {}
    try:
        pc_m5 = float(pc_raw.get("m5") or 0.0)
    except Exception:
        pc_m5 = 0.0
    try:
        pc_h1 = float(pc_raw.get("h1") or 0.0)
    except Exception:
        pc_h1 = 0.0
    buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)
    tot_tx = buys + sells
    if is_solo:
        if pc_m5 >= 120.0:
            return True, f"5m +{pc_m5:.0f}%"
        if pc_h1 >= 300.0:
            return True, f"1h +{pc_h1:.0f}%"
        if tot_tx >= 20 and buys_pct is not None and buys_pct < 48:
            return True, f"sell pressure ({buys_pct}% buys)"
    else:
        # 2+ whale confluence: never block solely on high 1h gain (early runners like +250% 1h are normal);
        # only guard against vertical 5m blowoff, dead-cat dumps, or heavy sell walls.
        if pc_m5 >= 250.0:
            return True, f"5m +{pc_m5:.0f}%"
        if pc_m5 <= -35.0:
            return True, f"5m dump {pc_m5:.0f}%"
        if pc_h1 <= -55.0:
            return True, f"1h dump {pc_h1:.0f}%"
        if tot_tx >= 25 and buys_pct is not None and buys_pct < 40:
            return True, f"heavy sell wall ({buys_pct}% buys)"
    return False, ""


_GMGN_CHAIN_SLUG: dict[str, str] = {
    "solana": "sol",
    "sol": "sol",
    "base": "base",
    "bsc": "bsc",
    "ethereum": "eth",
    "eth": "eth",
    "xlayer": "xlayer",
    "x-layer": "xlayer",
    "ink": "ink",
}


_SYNTHETIC_LABEL_PREFIXES = (
    "shadow ",
    "insider_",
    "alt_",
    "cand_",
    "cand ",
    "dev ",
    "devhop",
    "dev_ins:",
    "hop ",
    "🕵",
    "🏆",
)


_VERIFIED_X_PROFILE_RE = re.compile(r"^https://x\.com/([A-Za-z0-9_]{2,24})$", re.IGNORECASE)
_RESERVED_X_PROFILE_HANDLES = {"home", "i", "search", "explore", "intent", "share", "status"}


def is_synthetic_wallet_label(label: str) -> bool:
    """True for synthetic on-chain labels that must NEVER get @ or fabricated social/FOMO links."""
    s = str(label or "").strip().lower().lstrip("@")
    if not s:
        return True
    if s.startswith(_SYNTHETIC_LABEL_PREFIXES):
        return True
    if ".." in s and (" " in s or s.startswith(("0x", "insider", "alt", "cand", "shadow", "hop"))):
        return True
    return False


def _sanitize_verified_x_url(raw_url: str) -> str:
    u = str(raw_url or "").strip()
    if not u:
        return ""
    m = _VERIFIED_X_PROFILE_RE.match(u)
    if not m:
        return ""
    if m.group(1).lower() in _RESERVED_X_PROFILE_HANDLES:
        return ""
    return f"https://x.com/{m.group(1)}"


def resolve_trader_links(
    chain: str,
    wallet: str,
    *,
    handle: str = "",
    verified_x_url: str = "",
    source: str = "",
    role: str = "",
    token_ca: str = "",
) -> tuple[str, list[tuple[str, str]]]:
    """
    Smart chain/role-aware trader link router (ZERO fabricated fomo.family or guessed x.com URLs).
    Returns (primary_url, [(label, url), ...]) with up to 2 compact secondary badges.
    """
    w = str(wallet or "").strip()
    ch = str(chain or "").strip().lower()
    slug = _GMGN_CHAIN_SLUG.get(ch, "")
    w_valid = bool(
        w
        and (
            (slug == "sol" and len(w) >= 32 and not w.startswith("0x"))
            or (slug in ("base", "bsc", "eth", "xlayer", "ink") and w.lower().startswith("0x") and len(w) == 42)
        )
    )
    if not w_valid:
        return "", []

    x_clean = _sanitize_verified_x_url(verified_x_url)
    src_l = str(source or "").strip().lower()
    role_l = str(role or "").strip().lower()
    is_ins = (role_l == "insider") or is_synthetic_wallet_label(handle)
    ca_l = str(token_ca or "").strip().lower()

    gmgn_u = f"https://gmgn.ai/{slug}/address/{w}"
    cielo_u = f"https://app.cielo.finance/profile/{w}"
    arkm_u = f"https://intel.arkm.com/explorer/address/{w}"
    debank_u = f"https://debank.com/profile/{w}"
    solscan_u = f"https://solscan.io/account/{w}"
    pf_u = f"https://pump.fun/profile/{w}"

    if slug == "sol":
        if src_l == "pumpfun":
            secondary = [("𝕏", x_clean), ("Cielo", cielo_u)] if x_clean else [("Cielo", cielo_u), ("GMGN", gmgn_u)]
            return pf_u, secondary
        if is_ins:
            return solscan_u, [("ArkM", arkm_u), ("Cielo", cielo_u)]
        if x_clean:
            return gmgn_u, [("𝕏", x_clean), ("Cielo", cielo_u)]
        if ca_l.endswith("pump"):
            return gmgn_u, [("Cielo", cielo_u), ("PF", pf_u)]
        return gmgn_u, [("Cielo", cielo_u), ("Solscan", solscan_u)]

    if slug in ("base", "bsc", "eth"):
        if is_ins:
            return arkm_u, [("DeBank", debank_u), ("GMGN", gmgn_u)]
        if x_clean:
            return debank_u, [("𝕏", x_clean), ("GMGN", gmgn_u)]
        return debank_u, [("Cielo", cielo_u), ("GMGN", gmgn_u)]

    if slug == "ink":
        return debank_u, [("InkScan", f"https://explorer.inkonchain.com/address/{w}"), ("GMGN", gmgn_u)]
    return debank_u, [("OKLink", f"https://www.oklink.com/xlayer/address/{w}"), ("GMGN", gmgn_u)]


def format_buyer_links_html(
    handle: str,
    *,
    profile_url: str = "",
    chain: str = "",
    wallet: str = "",
    bold_handle: bool = True,
    include_wallet_links: bool = True,
    verified_x_url: str = "",
    source: str = "",
    role: str = "",
    token_ca: str = "",
) -> str:
    """
    Zero-fabrication buyer link formatter:
    - NEVER links to fomo.family or unverified legacy profile_url / guessed x.com/{handle} URLs.
    - Synthetic on-chain labels never get '@'.
    - Valid on-chain wallet -> smart chain/role router (Pump.fun/Solscan/DeBank/ArkM/Cielo/GMGN/𝕏).
    - No verified wallet -> plain text (no broken/fabricated link!).
    """
    _ = profile_url
    h_raw = str(handle or "").strip()
    is_synth = is_synthetic_wallet_label(h_raw)
    h_clean = h_raw.lstrip("@").replace("🕵️", "").replace("🏆", "").strip() if is_synth else h_raw.lstrip("@").strip()
    if not h_clean:
        h_clean = "Wallet"
    primary_url, secondary_links = resolve_trader_links(
        chain,
        wallet,
        handle=h_raw,
        verified_x_url=verified_x_url,
        source=source,
        role=role,
        token_ca=token_ca,
    )
    if not primary_url:
        # Never emit bare '@handle' outside <a> — Telegram auto-links it to non-existent t.me/handle!
        return f"<b>{html.escape(h_clean)}</b>" if bold_handle else html.escape(h_clean)
    disp_raw = h_clean if is_synth else f"@{h_clean}"
    disp = f"<b>{html.escape(disp_raw)}</b>" if bold_handle else html.escape(disp_raw)
    base = f'<a href="{html.escape(primary_url, quote=True)}">{disp}</a>'
    if not include_wallet_links or not secondary_links:
        return base
    badges = " · ".join(
        f'<a href="{html.escape(u, quote=True)}">{html.escape(lbl)}</a>'
        for lbl, u in secondary_links[:2]
    )
    return f"{base} ({badges})"


def detect_onchain_catalyst(
    pair: dict[str, Any] | None,
    liq_usd: float | int | None,
    buys_pct: int | None,
    *,
    is_dex_paid: bool = False,
    boost_amt: int = 0,
    insider_cnt: int = 0,
    whale_cnt: int = 1,
    is_migration: bool = False,
    pre_chart: str = "",
) -> str:
    """Returns a concise non-duplicate 1-line catalyst (V/L & buy% already live in metrics rows)."""
    _ = (pair, liq_usd, buys_pct)
    bits: list[str] = []
    if is_migration:
        bits.append("Fresh graduation")
    if insider_cnt >= 1:
        bits.append(f"Insider ×{int(insider_cnt)}" if insider_cnt > 1 else "Insider flow")
    elif whale_cnt >= 2:
        bits.append(f"{int(whale_cnt)}-whale cluster")
    if is_dex_paid:
        bits.append("DEX Paid")
    if boost_amt and int(boost_amt) > 0:
        bits.append(f"Boost {int(boost_amt)}")
    pc_clean = str(pre_chart or "").strip()
    if pc_clean:
        bits.append(pc_clean)
    return " · ".join(bits[:3])


def build_digest_keyboard(active_tab: str = "coins") -> dict[str, Any]:
    """Чистые 3 вкладки утреннего отчёта: Coins, Traders, Macro & PM."""
    specs = [
        ("coins", "Coins"),
        ("traders", "Traders"),
        ("macro", "Macro & PM"),
    ]
    row: list[dict[str, Any]] = []
    for key, label in specs:
        btn: dict[str, Any] = {
            "text": label,
            "callback_data": f"dig:{key}",
        }
        if key == active_tab:
            btn["style"] = "primary"
        row.append(btn)
    return {"inline_keyboard": [row]}


def detect_pre_chart_vol_ignition(
    best_pair: dict[str, Any] | None,
    liq_usd: float | int | None,
) -> bool:
    """
    Orderflow Ignition BEFORE the green candle:
    5m volume >= 1.5x liquidity, buys >= 68%, >= 15 txns, while 5m price move is still < +35%.
    """
    if not isinstance(best_pair, dict):
        return False
    liq_f = float(liq_usd or 0.0)
    if liq_f < 8_000.0:
        return False
    vol_m5 = float((best_pair.get("volume") or {}).get("m5") or 0.0)
    if vol_m5 < liq_f * 1.5:
        return False
    tx_m5 = (best_pair.get("txns") or {}).get("m5") or {}
    b5 = int(tx_m5.get("buys") or 0)
    s5 = int(tx_m5.get("sells") or 0)
    tot5 = b5 + s5
    if tot5 < 15 or (b5 / tot5) < 0.68:
        return False
    try:
        pc_m5 = float((best_pair.get("priceChange") or {}).get("m5") or 0.0)
    except (TypeError, ValueError):
        pc_m5 = 0.0
    return -15.0 <= pc_m5 < 35.0


def detect_pre_chart_holder_surge(
    best_pair: dict[str, Any] | None,
    liq_usd: float | int | None,
) -> bool:
    """
    Sustained organic buyer breadth across 1h + 5m before breakout
    (distinct from a pure 5m volume spike).
    """
    if not isinstance(best_pair, dict):
        return False
    liq_f = float(liq_usd or 0.0)
    if liq_f < 25_000.0:
        return False
    txns = best_pair.get("txns") or {}
    tx_h1 = txns.get("h1") or {}
    tx_m5 = txns.get("m5") or {}
    h1_b = int(tx_h1.get("buys") or 0)
    h1_s = int(tx_h1.get("sells") or 0)
    m5_b = int(tx_m5.get("buys") or 0)
    m5_s = int(tx_m5.get("sells") or 0)
    if h1_b < 120 or (h1_b / max(1, h1_b + h1_s)) < 0.56:
        return False
    if m5_b < 25 or (m5_b / max(1, m5_b + m5_s)) < 0.62:
        return False
    vol_m5 = float((best_pair.get("volume") or {}).get("m5") or 0.0)
    if vol_m5 < liq_f * 0.35:
        return False
    try:
        pc_m5 = float((best_pair.get("priceChange") or {}).get("m5") or 0.0)
    except (TypeError, ValueError):
        pc_m5 = 0.0
    return -12.0 <= pc_m5 < 35.0


def build_entry_plan_html(
    *,
    mcap_val: float,
    liq_usd: float,
    pc_m5: float | int | None,
    top10_pct: float = 0.0,
    bundle_pct: float = 0.0,
    dev_pct: float = 0.0,
    whale_cnt: int = 1,
) -> str:
    """Crisp 1-line Anti-Anxiety entry verdict + risk size guidance."""
    try:
        m5_f = float(pc_m5 or 0.0)
    except (TypeError, ValueError):
        m5_f = 0.0
    mc_f = float(mcap_val or 0.0)
    liq_f = float(liq_usd or 0.0)

    if m5_f >= 45.0:
        return f"⚠️ <b>Entry:</b> Extended (<code>+{m5_f:.0f}% 5m</code>) · <i>Wait dip</i>"

    is_clean = (
        (top10_pct <= 0.0 or top10_pct <= 24.0)
        and bundle_pct < 12.0
        and dev_pct <= 3.0
    )
    if is_clean and liq_f >= 25_000.0 and mc_f >= 60_000.0 and whale_cnt >= 2:
        size_lbl = "Normal"
        head = "🛡 <b>Entry:</b> SAFE"
    elif mc_f < 60_000.0 or liq_f < 20_000.0:
        size_lbl = "0.5× Early"
        head = "⚡ <b>Entry:</b> EARLY"
    else:
        size_lbl = "0.7× Normal"
        head = "🛡 <b>Entry:</b> CLEAN"

    m5_s = f"{m5_f:+.0f}%" if abs(m5_f) >= 1.0 else "flat"
    return f"{head} (<code>{m5_s} 5m</code>) · Size: <b>{size_lbl}</b>"


class PreChartEventEngine:
    """
    Silent in-memory Pre-Chart Event Engine (Mode 1 — high precision, ~6-9 alerts/day):
    Collects micro-events per token over a 60m rolling window without spamming Telegram,
    then fires `ready=True` ONLY when >= 3 distinct pre-chart signals align (score >= 60)
    and all hard safety/anti-chase vetoes pass.
    """

    WINDOW_SEC: float = 3600.0
    READY_SCORE: int = 60
    READY_MIN_SIGNALS: int = 3
    WEIGHTS: dict[str, int] = {
        "whale_buy": 25,
        "insider_buy": 25,
        "migration": 20,
        "dex_paid": 20,
        "vol_ignition": 20,
        "proven_dev": 15,
        "proven_buy": 35,
        "whale_add": 20,
        "holder_surge": 15,
    }

    def __init__(self) -> None:
        # (chain, ca_low) -> { kind: (ts, short_label) }
        self._events: dict[tuple[str, str], dict[str, tuple[float, str]]] = {}

    def record_event(
        self,
        chain: str,
        ca: str,
        kind: str,
        label: str = "",
        ts: float | None = None,
    ) -> None:
        ch = str(chain or "").strip().lower()
        ca_l = str(ca or "").strip().lower()
        k = str(kind or "").strip().lower()
        if not ch or not ca_l or k not in self.WEIGHTS:
            return
        now = float(ts if ts is not None else time.time())
        key = (ch, ca_l)
        bucket = self._events.setdefault(key, {})
        # Prune expired entries inside bucket
        for ek in [ek for ek, (ets, _) in bucket.items() if (now - ets) > self.WINDOW_SEC]:
            bucket.pop(ek, None)
        if k not in bucket:
            default_lbl = {
                "migration": "Migration",
                "dex_paid": "DEX Paid",
                "whale_buy": "Whale",
                "insider_buy": "Insider",
                "vol_ignition": "Vol Ignition",
                "proven_dev": "Proven Dev",
                "proven_buy": "Proven",
                "whale_add": "Whale Add",
                "holder_surge": "Breadth",
            }.get(k, k)
            bucket[k] = (now, str(label or default_lbl)[:20])
        if len(self._events) > 1200:
            oldest_k = next(iter(self._events))
            self._events.pop(oldest_k, None)

    def evaluate(
        self,
        chain: str,
        ca: str,
        *,
        best_pair: dict[str, Any] | None = None,
        liq_usd: float = 0.0,
        top10_pct: float = 0.0,
        bundle_pct: float = 0.0,
        lp_locked_pct: float | None = None,
        is_rugger: bool = False,
        is_fade_lead: bool = False,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        ch = str(chain or "").strip().lower()
        ca_l = str(ca or "").strip().lower()
        now = float(now_ts if now_ts is not None else time.time())
        bucket = self._events.get((ch, ca_l)) or {}
        fresh = {
            k: v for k, v in bucket.items()
            if (now - float(v[0])) <= self.WINDOW_SEC
        }
        if not fresh and (ch, ca_l) in self._events:
            self._events.pop((ch, ca_l), None)

        score = min(100, sum(self.WEIGHTS.get(k, 0) for k in fresh))
        sig_cnt = len(fresh)

        # Hard safety & anti-chase vetoes
        pc_m5 = 0.0
        if isinstance(best_pair, dict):
            try:
                pc_m5 = float((best_pair.get("priceChange") or {}).get("m5") or 0.0)
            except (TypeError, ValueError):
                pc_m5 = 0.0
        min_liq_pc = 15_000.0 if ch in ("xlayer", "x-layer", "ink") else 20_000.0
        vetoed = bool(
            is_rugger
            or is_fade_lead
            or bundle_pct >= 18.0
            or (top10_pct > 30.0)
            or (lp_locked_pct is not None and float(lp_locked_pct) < 80.0)
            or pc_m5 >= 80.0
            or (liq_usd > 0.0 and liq_usd < min_liq_pc)
        )
        conviction_tier = "conviction" if float(liq_usd or 0.0) >= 40_000.0 else ("standard" if float(liq_usd or 0.0) >= 20_000.0 else "thin")
        ready = bool(
            not vetoed
            and score >= self.READY_SCORE
            and sig_cnt >= self.READY_MIN_SIGNALS
        )

        # Compact chronological timeline string (when >= 2 signals exist)
        ordered = sorted(fresh.items(), key=lambda kv: float(kv[1][0]))
        timeline_str = ""
        if len(ordered) >= 2:
            parts = []
            for _, (ets, lbl) in ordered[:4]:
                hm = time.strftime("%H:%M", time.gmtime(ets))
                parts.append(f"{hm} {lbl}")
            timeline_str = " → ".join(parts)

        return {
            "score": score,
            "signal_count": sig_cnt,
            "kinds": [k for k, _ in ordered],
            "ready": ready,
            "vetoed": vetoed,
            "conviction_tier": conviction_tier,
            "timeline": timeline_str,
        }

    def export_state(self, now_ts: float | None = None) -> dict[str, dict[str, list[Any]]]:
        """Serializes fresh (< WINDOW_SEC) pre-chart buckets so Edge KV persists them across handovers."""
        now = float(now_ts if now_ts is not None else time.time())
        fresh_items: list[tuple[float, str, dict[str, list[Any]]]] = []
        for (ch, ca_l), bucket in list(self._events.items()):
            if not isinstance(bucket, dict):
                continue
            kept: dict[str, list[Any]] = {}
            max_ts = 0.0
            for k, val in bucket.items():
                if not isinstance(val, (tuple, list)) or len(val) < 2 or k not in self.WEIGHTS:
                    continue
                ets = float(val[0] or 0.0)
                if ets > 0.0 and (now - ets) <= self.WINDOW_SEC:
                    kept[str(k)] = [round(ets, 1), str(val[1] or k)[:20]]
                    if ets > max_ts:
                        max_ts = ets
            if kept:
                fresh_items.append((max_ts, f"{ch}:{ca_l}", kept))
            else:
                self._events.pop((ch, ca_l), None)
        fresh_items.sort(key=lambda item: item[0], reverse=True)
        return {key_s: bkt for _ts, key_s, bkt in fresh_items[:400]}

    def merge_state(self, data: Any, now_ts: float | None = None) -> int:
        """Merges persisted Edge KV pre-chart buckets without overwriting newer local timestamps."""
        if not isinstance(data, dict):
            return 0
        now = float(now_ts if now_ts is not None else time.time())
        merged = 0
        for raw_key, bucket in data.items():
            key_s = str(raw_key or "").strip().lower()
            if ":" not in key_s or not isinstance(bucket, dict):
                continue
            ch, ca_l = key_s.split(":", 1)
            ch, ca_l = ch.strip(), ca_l.strip()
            if not ch or not ca_l:
                continue
            dst = self._events.setdefault((ch, ca_l), {})
            for k, val in bucket.items():
                k_l = str(k or "").strip().lower()
                if k_l not in self.WEIGHTS or not isinstance(val, (list, tuple)) or len(val) < 2:
                    continue
                try:
                    ets = float(val[0] or 0.0)
                except (TypeError, ValueError):
                    continue
                if ets <= 0.0 or (now - ets) > self.WINDOW_SEC:
                    continue
                cur = dst.get(k_l)
                if cur is None or ets > float(cur[0] or 0.0):
                    dst[k_l] = (ets, str(val[1] or k_l)[:20])
                    merged += 1
            if not dst:
                self._events.pop((ch, ca_l), None)
        if len(self._events) > 1200:
            ranked = sorted(
                self._events.items(),
                key=lambda kv: max((float(v[0]) for v in kv[1].values()), default=0.0),
                reverse=True,
            )[:1200]
            self._events = dict(ranked)
        return merged
