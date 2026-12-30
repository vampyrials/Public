from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import html
import inspect
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx

from chart_renderer import render_hl_perp_card_png, render_pm_odds_card_png

from tools.hyperliquid_insiders import (
    ARB_NATIVE_USDC_ADDR,
    AggregatedDepositor,
    CoinMarketInfo,
    DEFAULT_ARB_RPCS,
    ERC20_TRANSFER_TOPIC0,
    HL_BRIDGE2_TOPIC,
    MAJOR_COINS,
    WalletForensicResult,
    aggregate_deposits,
    classify_hl_wallet,
    decode_usdc_transfer_log,
    extract_outgoing_hl_sends,
    fmt_age_hours,
    parse_meta_and_asset_ctxs,
    parse_perp_positions,
)

logger = logging.getLogger("hex-oracle")

HL_TOPIC_SLOT = "hyperliquid"
HL_TOPIC_TITLE = "HYPERLIQUID"
PM_TOPIC_SLOT = "polymarket"
PM_TOPIC_TITLE = "POLYMARKET"

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
PM_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
PM_TRADES_URL = "https://data-api.polymarket.com/v2/trades"
PM_LEADERBOARD_URL = "https://data-api.polymarket.com/v2/leaderboard"
PM_ACTIVITY_URL = "https://data-api.polymarket.com/v2/activity"
PM_POSITIONS_URL = "https://data-api.polymarket.com/v2/positions"
PM_VALUE_URL = "https://data-api.polymarket.com/v2/value"
PM_HOLDERS_URL = "https://data-api.polymarket.com/v2/holders"
PM_PRICES_HISTORY_URL = "https://data-api.polymarket.com/v2/prices-history"
PM_CLOB_BOOK_URL = "https://clob.polymarket.com/book"

HL_WHALES_INTERVAL_SEC = 45.0
HL_MARKET_INTERVAL_SEC = 300.0
HL_INSIDERS_INTERVAL_SEC = 90.0
HL_ARMED_INTERVAL_SEC = 45.0
PM_POLL_INTERVAL_SEC = 180.0
PM_WHALES_INTERVAL_SEC = 45.0
PM_OUTCOME_INTERVAL_SEC = 300.0
PM_FUNDER_MAX_PER_HOUR = 5
HL_LEADERBOARD_TTL_SEC = 12 * 3600.0
POLYGON_BLOCKSCOUT_API = "https://polygon.blockscout.com/api"
_PM_IGNORED_FUNDERS = {
    "0x0000000000000000000000000000000000000000",
    "0x000000000000000000000000000000000000dead",
    "0x4bfb41d5b3570defd03c39a9a4d8de6bd8b8982e",  # Polymarket CTF Exchange
    "0xc5d563a36ae78145c45a50134d48a1215220f80a",  # NegRisk CTF Exchange
    "0xd91e80cf2e7be2e162c6513ced06f1dd0da35296",  # NegRisk Adapter
    "0x2791bca1f2de4661ed88a30c99a7a9449aa84174",  # USDC.e
    "0x3c499c542cef5e3811e1192ce70d8cc03d5c3359",  # Native USDC
    "0x4d97dcd97ec945f40cf65f87097ace5ea0476045",  # Conditional Tokens
}
PM_LEADERBOARD_TTL_SEC = 12 * 3600.0

HL_WHALE_MIN_ACCOUNT_USD = 250_000.0
HL_WHALE_MIN_MONTH_PNL_USD = 50_000.0
HL_WHALE_MIN_MONTH_ROI = 0.05
HL_WHALE_MONTH_LIMIT = 25
HL_WHALE_WEEK_EXTRA = 15
HL_WHALE_MIN_WEEK_PNL_USD = 35_000.0
HL_WHALE_MIN_WEEK_ROI = 0.08
HL_WHALE_LIMIT = HL_WHALE_MONTH_LIMIT + HL_WHALE_WEEK_EXTRA
HL_ORDER_WALL_MIN_USD = 50_000.0
HL_POS_MIN_USD = 150_000.0
HL_MAJOR_COINS = {"BTC", "ETH", "SOL"}
HL_MAJOR_POS_MIN_USD = 400_000.0
HL_MAJOR_PCT_ACCT_MIN = 0.10
HL_MAJOR_ABS_OVERRIDE_USD = 1_500_000.0
HL_WHALE_COIN_COOLDOWN_SEC = 2 * 3600.0
HL_WHALE_GLOBAL_COOLDOWN_SEC = 3600.0  # 60m global solo cooldown per whale
HL_LIQ_MAGNET_MIN_USD = 1_000_000.0
HL_LIQ_MAGNET_MAJOR_MIN_USD = 5_000_000.0
HL_LIQ_MAGNET_PCT = 0.030
HL_LIQ_MAGNET_COOLDOWN_SEC = 24 * 3600.0
HL_FUNDING_ARB_SPREAD_APR = 60.0
HL_FUNDING_ARB_COOLDOWN_SEC = 8 * 3600.0
HL_EXIT_MIN_PNL_USD = 15_000.0
HL_EXIT_MIN_PCT = 0.005
HL_BIAS_MIN_POS_USD = 25_000.0
HL_CLOSE_MIN_PREV_USD = 250_000.0
HL_CLOSE_REMAIN_RATIO = 0.25
HL_POS_COOLDOWN_SEC = 3 * 3600.0
HL_CONFLUENCE_WINDOW_SEC = 2 * 3600.0
HL_FLIP_WINDOW_SEC = 4 * 3600.0

HL_MARKET_MIN_VOL24_USD = 20_000_000.0
HL_MARKET_MIN_OI_USD = 10_000_000.0
HL_HIP3_DEXS: tuple[str, ...] = ("xyz", "io")
HL_HIP3_WHALE_DEXS: tuple[str, ...] = ("xyz",)
HL_HIP3_MIN_VOL24_USD = 5_000_000.0
HL_HIP3_MIN_OI_USD = 5_000_000.0
HL_HIP3_OI_SURGE_MIN_DELTA_USD = 5_000_000.0
HL_HIP3_WHALE_MIN_USD = 250_000.0
HL_HIP3_EXTREME_FUNDING_APR = 85.0
HL_HIP3_POS_COOLDOWN_SEC = 6 * 3600.0
HL_EXTREME_FUNDING_APR = 60.0
HL_FUNDING_COOLDOWN_SEC = 6 * 3600.0
HL_OI_SURGE_RATIO = 1.25
HL_OI_SURGE_MIN_DELTA_USD = 10_000_000.0
HL_OI_COOLDOWN_SEC = 6 * 3600.0
HL_PREMIUM_DISLOC_PCT = 0.60
HL_PREMIUM_COOLDOWN_SEC = 6 * 3600.0


def hl_api_coin(coin: str) -> str:
    """Preserves lowercase HIP-3 dex prefix (e.g. 'xyz:ANT'); uppercases native symbols."""
    s = str(coin or "").strip()
    if ":" in s:
        dex, sym = s.split(":", 1)
        return f"{dex.strip().lower()}:{sym.strip().upper()}"
    return s.upper()


def hl_coin_dex(coin: str) -> str:
    s = hl_api_coin(coin)
    return s.split(":", 1)[0] if ":" in s else ""


def hl_coin_display(coin: str) -> tuple[str, str]:
    api = hl_api_coin(coin)
    if ":" in api:
        _dex, sym = api.split(":", 1)
        return sym, "HL · STOCK"
    return api, "HL"


def hl_trade_url(coin: str) -> str:
    return f"https://app.hyperliquid.xyz/trade/{quote(hl_api_coin(coin), safe=':')}"


def select_hl_timeframe(coin: str, badge: str = "", notional_usd: float = 0.0) -> tuple[str, int]:
    """Selects adaptive Hyperliquid chart timeframe: 4h (8d) for swings/majors/clusters, 1h (2d) otherwise."""
    b_up = str(badge or "").strip().upper()
    c_disp, _ = hl_coin_display(coin)
    c_up = c_disp.upper()
    is_non_fresh_cluster = "CLUSTER" in b_up and "FRESH CLUSTER" not in b_up
    if (
        is_non_fresh_cluster
        or "FLIP" in b_up
        or "ADD" in b_up
        or c_up in ("BTC", "ETH", "SOL")
        or float(notional_usd or 0.0) >= 1_500_000.0
    ):
        return ("4h", 192)
    return ("1h", 48)

HL_FRESH_MIN_DEPOSIT_USD = 15_000.0
HL_FRESH_ALT_MIN_NOTIONAL_USD = 35_000.0
HL_FRESH_ALT_STRONG_NOTIONAL_USD = 75_000.0
HL_FRESH_ALT_MIN_OI_PCT = 0.15
HL_FRESH_ALT_APEX_NOTIONAL_USD = 150_000.0
HL_FRESH_ALT_APEX_OI_PCT = 0.50
HL_FRESH_MAJOR_MIN_DEPOSIT_USD = 50_000.0
HL_FRESH_MAJOR_MIN_NOTIONAL_USD = 250_000.0
HL_FRESH_CLUSTER_WINDOW_SEC = 4 * 3600.0
HL_FRESH_CLUSTER_ALT_MIN_USD = 100_000.0
HL_FRESH_CLUSTER_MAJOR_MIN_USD = 500_000.0
HL_ARMED_WATCH_TTL_SEC = 30 * 60.0
HL_BRIDGE_MAX_CATCHUP_BLOCKS = 12_000
HL_FRESH_COOLDOWN_SEC = 12 * 3600.0
HL_FRESH_COIN_COOLDOWN_SEC = 2 * 3600.0
HL_KNOWN_BRIDGE_SOLVERS: set[str] = {
    "0xf70da97812cb96acdf810712aa562db8dfa3dbef",  # Relay Solver
}

PM_MIN_LIQ_USD = 50_000.0
PM_MIN_VOL24_USD = 100_000.0
PM_MIN_PROB_DELTA = 0.14
PM_COOLDOWN_SEC = 4 * 3600.0
PM_REFIRE_DELTA = 0.25
PM_MAX_SHOCKS_24H = 1
PM_WHALE_MIN_USD = 25_000.0
PM_SMART_OR_FRESH_MIN_USD = 15_000.0
PM_FRESH_INSIDER_MIN_USD = 10_000.0
PM_NICHE_FRESH_INSIDER_MIN_USD = 6_000.0
PM_NICHE_INSIDER_MIN_USD = 15_000.0
PM_NICHE_MAX_VOL24_USD = 500_000.0
PM_NICHE_SNIPER_MIN_USD = 5_000.0
PM_NICHE_SNIPER_MAX_MKTS = 15
PM_NICHE_SNIPER_MIN_PNL_USD = 10_000.0
PM_NICHE_SNIPER_MIN_VOL_USD = 20_000.0
PM_NICHE_SNIPER_MIN_ROI = 0.10
PM_NICHE_SNIPER_MIN_CONV_PCT = 40
PM_SNIPER_SELL_MIN_USD = 5_000.0
PM_RESONANCE_WINDOW_SEC = 24 * 3600.0
PM_RESONANCE_MIN_TOTAL_USD = 15_000.0
PM_RESONANCE_COOLDOWN_SEC = 12 * 3600.0
PM_SHARK_MIN_USD = 10_000.0
PM_SHARK_SELL_MIN_USD = 20_000.0
PM_ALLIN_CONVICTION_MIN_USD = 10_000.0
PM_BIG_BET_MIN_USD = 15_000.0
PM_BIG_POS_TOTAL_MIN_USD = 50_000.0
PM_CLUSTER_TRACK_MIN_USD = 8_000.0
PM_CLUSTER_TOTAL_MIN_USD = 25_000.0
PM_EV_COOLDOWN_SEC = 3 * 3600.0
PM_LADDER_COOLDOWN_SEC = 4 * 3600.0
PM_ARB_COOLDOWN_SEC = 6 * 3600.0
PM_PRICE_MIN = 0.08
PM_PRICE_MAX = 0.85

_VALID_EVM_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_SPORTS_SLUG_PREFIXES = (
    "nba-",
    "nfl-",
    "nhl-",
    "mlb-",
    "epl-",
    "ucl-",
    "uel-",
    "uecl-",
    "atp-",
    "wta-",
    "cs2-",
    "lol-",
    "dota-",
    "val-",
    "valorant-",
    "ufc-",
    "mma-",
    "ncaa-",
    "ncaab-",
    "ncaaf-",
    "cfb-",
    "cbb-",
    "wbb-",
    "bkcba-",
    "cba-",
    "spl-",
    "khl-",
    "ipl-",
    "kbo-",
    "npb-",
    "f1-",
    "f2-",
    "motogp-",
    "nascar-",
    "pga-",
    "mls-",
    "serie-a-",
    "la-liga-",
    "laliga-",
    "bundesliga-",
    "ligue-1-",
    "soccer-",
    "football-",
    "rugby-",
    "cricket-",
    "boxing-",
    "tennis-",
    "golf-",
    "esports-",
    "rl-",
    "cod-",
    "r6-",
    "pubg-",
    "olympics-",
    "wb-",
    "super-bowl-",
    "world-cup-",
)
_SPORTS_TITLE_RE = re.compile(
    r"(?:\b(?:vs\.?|o/u|over/under|moneyline|nba|nfl|nhl|mlb|ufc|mma|atp|wta|epl|ucl|uel|cs2|ncaa|ncaab|ncaaf|cfb|cbb|khl|ipl|valorant|barcelona|villarreal|real madrid|atletico|arsenal|chelsea|liverpool|manchester|tottenham|bayern|borussia|psg|juventus|inter milan|ac milan|napoli|aaron rodgers|sign with a team|end in a draw|super bowl|world cup|playoffs|finals|championship|grand prix|boxing|tennis|golf|soccer|football|cricket|rugby|la liga|europa league|conference league|highest temperature|lowest temperature|degrees fahrenheit|degrees celsius|precipitation|snowfall|rainfall|weather|tweets|box office|opening weekend|top grossing|rotten tomatoes|grammy|grammys|oscar|oscars|emmy|emmys|views on youtube|spotify)\b|\bpost\s+\d+.*tweets\b|\belon musk.*tweets\b|\bfc\s+|\((?:bo3|bo5)\)|\bspread:|\bwin on 202\d\b|counter-strike|premier league|champions league|dota 2|league of legends)",
    re.IGNORECASE,
)

SendAlertFn = Callable[..., Awaitable[Any]]


def _fmt_usd(val: float) -> str:
    sign = "-" if val < 0 else ""
    av = abs(float(val or 0.0))
    if av >= 1_000_000_000:
        return f"{sign}${av / 1_000_000_000:.2f}B"
    if av >= 1_000_000:
        return f"{sign}${av / 1_000_000:.2f}M"
    if av >= 100_000:
        return f"{sign}${av / 1_000:.0f}K"
    if av >= 1_000:
        return f"{sign}${av / 1_000:.1f}K"
    return f"{sign}${av:.0f}"


def _fmt_price(px: float) -> str:
    p = float(px or 0.0)
    if p <= 0:
        return "—"
    if p >= 1_000:
        return f"${p:,.0f}"
    if p >= 1.0:
        return f"${p:,.2f}"
    if p >= 0.01:
        return f"${p:.4f}"
    return f"${p:.6f}"


def _fmt_price_pair(p1: float, p2: float) -> tuple[str, str]:
    """Форматирует пару цен так, чтобы разные Mark и Oracle никогда не выглядели одинаково."""
    s1 = _fmt_price(p1)
    s2 = _fmt_price(p2)
    if p1 > 0 and p2 > 0 and p1 != p2 and s1 == s2:
        for dec in (5, 6, 7, 8):
            c1 = f"${p1:,.{dec}f}" if p1 >= 1.0 else f"${p1:.{dec}f}"
            c2 = f"${p2:,.{dec}f}" if p2 >= 1.0 else f"${p2:.{dec}f}"
            if c1 != c2:
                return c1, c2
    return s1, s2


def _fmt_apr(apr: float) -> str:
    """Форматирует APR без артефакта '-0%'."""
    if abs(apr) < 0.5:
        return "0%"
    return f"{apr:+.0f}%"


def _ru_plural_pm(n: int, one: str, few: str, many: str) -> str:
    k = abs(int(n))
    if 11 <= (k % 100) <= 14:
        return f"{k} {many}"
    last = k % 10
    if last == 1:
        return f"{k} {one}"
    if last in (2, 3, 4):
        return f"{k} {few}"
    return f"{k} {many}"


def _fmt_wallet_age_ru(age_sec: float) -> str:
    """Formats Polymarket account age."""
    s = max(0.0, float(age_sec or 0.0))
    if s < 3600.0:
        return f"age {max(1, int(round(s / 60.0)))}m"
    if s < 48 * 3600.0:
        return f"age {max(1, int(round(s / 3600.0)))}h"
    return f"age {max(1, int(round(s / 86400.0)))}d"


def _pm_outcome_ru(outcome: str) -> str:
    o = str(outcome or "Yes").strip()
    ol = o.lower()
    if ol == "yes":
        return "YES"
    if ol == "no":
        return "NO"
    return o[:32]


def _short_addr(addr: str) -> str:
    s = str(addr or "").strip()
    if len(s) >= 12:
        return f"{s[:6]}…{s[-4:]}"
    return s


def _prob_bar(prob: float, up: bool = True, width: int = 5) -> str:
    _ = up
    p = max(0.0, min(1.0, float(prob or 0.0)))
    w = max(1, int(width))
    filled = max(0, min(w, round(p * w)))
    if 0.0 < p < 1.0:
        filled = max(1, min(w - 1, filled))
    return ("▓" * filled) + ("░" * (w - filled))


_PM_CAT_CRYPTO_RE = re.compile(
    r"\b(bitcoin|btc|ethereum|eth|solana|sol|crypto|token|coinbase|binance|etf|hyperliquid|polymarket)\b",
    re.IGNORECASE,
)
_PM_CAT_MACRO_RE = re.compile(
    r"\b(fed|fomc|rate|rates|bps|inflation|cpi|gdp|recession|tariff|tariffs|treasury|oil|gold)\b",
    re.IGNORECASE,
)
_PM_CAT_TECH_RE = re.compile(
    r"\b(openai|gpt|claude|gemini|ai|nvidia|apple|tesla|spacex)\b",
    re.IGNORECASE,
)


def _pm_category_badge(question: str, slug: str) -> str:
    hay = f"{question} {slug}"
    if _PM_CAT_CRYPTO_RE.search(hay):
        return "🪙 CRYPTO"
    if _PM_CAT_MACRO_RE.search(hay):
        return "🏛 MACRO"
    if _PM_CAT_TECH_RE.search(hay):
        return "🤖 TECH"
    return "🌍 WORLD"


def _parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _is_sports_market(item: dict[str, Any]) -> bool:
    if item.get("sportsMarketType"):
        return True
    slug = str(item.get("slug") or "").strip().lower()
    if slug.startswith(_SPORTS_SLUG_PREFIXES):
        return True
    ev_slug_direct = str(item.get("event_slug") or "").strip().lower()
    if ev_slug_direct.startswith(_SPORTS_SLUG_PREFIXES):
        return True
    evs = item.get("events") or []
    if isinstance(evs, list) and evs and isinstance(evs[0], dict):
        ev_slug = str(evs[0].get("slug") or "").strip().lower()
        if ev_slug.startswith(_SPORTS_SLUG_PREFIXES):
            return True
    title = str(item.get("question") or item.get("title") or "").strip()
    if title and _SPORTS_TITLE_RE.search(title):
        return True
    return False


def _save_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp_path, path)


def _format_end_date(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return "—"
    return s[:10] if len(s) >= 10 else s


def _format_hours_to_end(raw: Any, now_ts: float | None = None) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_val = time.time() if now_ts is None else now_ts
        hours = (dt.timestamp() - now_val) / 3600.0
        if 0.0 < hours <= 48.0:
            h_int = max(1, int(round(hours)))
            return f"⏳ {h_int}h"
    except Exception:
        pass
    return ""


async def _send_macro_card(
    send_fn: SendAlertFn,
    client: httpx.AsyncClient,
    cfg: Any,
    slot: str,
    text: str,
    *,
    reply_markup: dict[str, Any] | None = None,
    disable_notification: bool = False,
    reply_to_message_id: int | None = None,
    photo_bytes: bytes | None = None,
) -> Any:
    """Signature-safe send wrapper so legacy test mocks without photo_bytes keep passing."""
    kw: dict[str, Any] = {}
    try:
        sig = inspect.signature(send_fn)
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        has_varkw = True
    if reply_markup is not None and (has_varkw or "reply_markup" in params):
        kw["reply_markup"] = reply_markup
    if disable_notification and (has_varkw or "disable_notification" in params):
        kw["disable_notification"] = True
    if reply_to_message_id is not None and (has_varkw or "reply_to_message_id" in params):
        kw["reply_to_message_id"] = reply_to_message_id
    if photo_bytes is not None and (has_varkw or "photo_bytes" in params):
        kw["photo_bytes"] = photo_bytes
    return await send_fn(client, cfg, slot, text, **kw)


def compute_hl_liq_magnet_zone(
    whale_positions: dict[str, dict[str, dict[str, Any]]],
    coin: str,
    mark_px: float,
) -> dict[str, Any] | None:
    """Detects tight cluster of whale liquidations within 3-9% of mark price."""
    mk = float(mark_px or 0.0)
    c_u = str(coin or "").strip().upper()
    if mk <= 0.0 or not c_u or not isinstance(whale_positions, dict):
        return None
    below: list[tuple[float, float]] = []
    above: list[tuple[float, float]] = []
    for pos_map in whale_positions.values():
        if not isinstance(pos_map, dict):
            continue
        p = pos_map.get(c_u)
        if not isinstance(p, dict):
            continue
        liq_p = float(p.get("liq_px") or 0.0)
        ntl = abs(float(p.get("notional") or 0.0))
        if liq_p <= 0.0 or ntl <= 0.0:
            continue
        dist_pct = (liq_p - mk) / mk * 100.0
        if -9.0 <= dist_pct <= -3.0:
            below.append((liq_p, ntl))
        elif 3.0 <= dist_pct <= 9.0:
            above.append((liq_p, ntl))
    min_tot = HL_LIQ_MAGNET_MAJOR_MIN_USD if c_u in HL_MAJOR_COINS else HL_LIQ_MAGNET_MIN_USD
    best: dict[str, Any] | None = None
    for side_lbl, rows in (("below", below), ("above", above)):
        if len(rows) < 2:
            continue
        tot_ntl = sum(n for _, n in rows)
        if tot_ntl < min_tot:
            continue
        w_px = sum(lp * n for lp, n in rows) / max(tot_ntl, 1.0)
        if w_px <= 0.0:
            continue
        spread_pct = max(abs(lp - w_px) / w_px * 100.0 for lp, _ in rows)
        if spread_pct > 3.0:
            continue
        cand = {
            "side": side_lbl,
            "liq_px": w_px,
            "dist_pct": (w_px - mk) / mk * 100.0,
            "count": len(rows),
            "notional_usd": tot_ntl,
            "spread_pct": round(spread_pct, 2),
        }
        if best is None or tot_ntl > best["notional_usd"]:
            best = cand
    return best


def encode_pm_odds_callback(token_id: str, entry_px: float) -> str:
    """Encodes numeric <=256-bit Polymarket token_id into compact pmo:<b64u>:<entry_c> (<=51B)."""
    tid = str(token_id or "").strip()
    if not tid.isdigit():
        return ""
    try:
        n = int(tid)
        if n <= 0 or n.bit_length() > 256:
            return ""
        b_len = max(1, (n.bit_length() + 7) // 8)
        raw_b = n.to_bytes(b_len, byteorder="big")
        b64u = base64.urlsafe_b64encode(raw_b).decode("ascii").rstrip("=")
        ent_c = max(0, min(99, int(round(float(entry_px or 0.0) * 100.0))))
        cb = f"pmo:{b64u}:{ent_c}"
        return cb if len(cb.encode("utf-8")) <= 64 else ""
    except Exception:
        return ""


def compute_pm_book_fill(
    asks: list[tuple[float, float]],
    target_usd: float = 10_000.0,
    max_slip_c: float = 3.0,
) -> dict[str, Any]:
    """Walks sorted asks to report real fill depth within +max_slip_c and VWAP slippage."""
    if not asks:
        return {"fill_usd_3c": 0.0, "vwap_c": 0.0, "slip_c": 0.0, "is_thin": True, "tag": ""}
    sorted_asks = sorted((float(p), float(s)) for p, s in asks if float(p) > 0.0 and float(s) > 0.0)
    if not sorted_asks:
        return {"fill_usd_3c": 0.0, "vwap_c": 0.0, "slip_c": 0.0, "is_thin": True, "tag": ""}
    best_ask = sorted_asks[0][0]
    cap_px = best_ask + max(0.001, float(max_slip_c) / 100.0)
    fill_usd = 0.0
    filled_target_usd = 0.0
    filled_target_sh = 0.0
    for px, sz in sorted_asks:
        if px > cap_px:
            break
        lvl_usd = px * sz
        fill_usd += lvl_usd
        if filled_target_usd < target_usd:
            take_usd = min(lvl_usd, target_usd - filled_target_usd)
            filled_target_usd += take_usd
            filled_target_sh += take_usd / px
    vwap_px = (filled_target_usd / filled_target_sh) if filled_target_sh > 0.0 else best_ask
    slip_c = max(0.0, (vwap_px - best_ask) * 100.0)
    is_thin = fill_usd < target_usd
    if is_thin:
        tag = f"⚠️ Thin book ({_fmt_usd(fill_usd)} ≤ +{int(round(max_slip_c))}¢)"
    else:
        tgt_lbl = _fmt_usd(target_usd).replace(".0", "")
        tag = f"Fill {tgt_lbl} ≤ {vwap_px * 100.0:.0f}¢ (+{slip_c:.1f}¢)"
    return {
        "fill_usd_3c": round(fill_usd, 1),
        "vwap_c": round(vwap_px * 100.0, 2),
        "slip_c": round(slip_c, 2),
        "is_thin": is_thin,
        "tag": tag,
    }


def format_pm_resolution_tag(end_date_iso: str, now_ts: float | None = None) -> str:
    """Compact resolution countdown highlighting fast-turnaround capital vs long lockups."""
    raw = str(end_date_iso or "").strip()
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now = float(now_ts if now_ts is not None else time.time())
        rem_sec = dt.timestamp() - now
        if rem_sec <= 0.0:
            return ""
        rem_h = rem_sec / 3600.0
        rem_d = rem_h / 24.0
        if rem_h < 48.0:
            return f"⏱ {max(1, int(round(rem_h)))}h"
        if rem_d <= 120.0:
            return f"⏱ {int(round(rem_d))}d"
        return f"🗓 {max(1, int(round(rem_d / 30.0)))}mo"
    except Exception:
        return ""


async def _fetch_clob_details(
    client: httpx.AsyncClient,
    token_id: str,
    outcome_label: str = "YES",
) -> dict[str, Any]:
    out: dict[str, Any] = {"line": "", "bid_usd": 0.0, "ask_usd": 0.0, "spread_c": 0.0, "bid_pct": 50, "best_ask": 0.0, "total_usd": 0.0}
    tid = str(token_id or "").strip()
    if not tid:
        return out
    try:
        resp = await client.get(PM_CLOB_BOOK_URL, params={"token_id": tid}, timeout=4.0)
        if resp.status_code != 200:
            return out
        data = resp.json() or {}
        raw_bids = data.get("bids") or []
        raw_asks = data.get("asks") or []
        bids: list[tuple[float, float]] = []
        asks: list[tuple[float, float]] = []
        for row in raw_bids:
            try:
                px = float(row["price"])
                sz = float(row["size"])
                if px > 0 and sz > 0:
                    bids.append((px, sz))
            except (TypeError, ValueError, KeyError):
                continue
        for row in raw_asks:
            try:
                px = float(row["price"])
                sz = float(row["size"])
                if px > 0 and sz > 0:
                    asks.append((px, sz))
            except (TypeError, ValueError, KeyError):
                continue
        if not bids or not asks:
            return out
        best_bid = max(px for px, _ in bids)
        best_ask = min(px for px, _ in asks)
        spread_c = max(0.0, (best_ask - best_bid) * 100.0)
        bid_5c = sum(px * sz for px, sz in bids if (best_bid - px) <= 0.05)
        ask_5c = sum(px * sz for px, sz in asks if (px - best_ask) <= 0.05)
        total_5c = bid_5c + ask_5c
        if total_5c <= 0.0:
            return out
        bid_pct = int(round((bid_5c / total_5c) * 100.0))
        ask_pct = 100 - bid_pct
        safe_out = html.escape(_pm_outcome_ru(outcome_label))
        thin_tag = " · ⚠️ Thin book" if total_5c < 500.0 else ""
        fill_info = compute_pm_book_fill(asks, target_usd=10_000.0, max_slip_c=3.0)
        out["bid_usd"] = bid_5c
        out["ask_usd"] = ask_5c
        out["spread_c"] = spread_c
        out["bid_pct"] = bid_pct
        out["best_ask"] = best_ask
        out["total_usd"] = total_5c
        out["fill_usd_3c"] = fill_info["fill_usd_3c"]
        out["fill_tag"] = fill_info["tag"]
        out["line"] = (
            f"📖 <b>Book ({safe_out}):</b> <code>{bid_pct}% Bid {_fmt_usd(bid_5c)}</code> / "
            f"<code>{ask_pct}% Ask {_fmt_usd(ask_5c)}</code> · Spread <code>{spread_c:.1f}¢</code>{thin_tag}"
        )
        return out
    except Exception:
        return out


_PM_LADDER_ASSET_RE = re.compile(
    r"\b(bitcoin|btc|ethereum|eth|solana|sol|xrp|doge|dogecoin|hype|hyperliquid|bnb|cardano|ada|sui)\b",
    re.IGNORECASE,
)
_PM_LADDER_DIR_RE = re.compile(
    r"\b(above|below|under|over|reach|hit|dip to|between|price of)\b",
    re.IGNORECASE,
)
_SPARK_BLOCKS = "▁▂▃▄▅▆▇█"


def _is_crypto_price_ladder(question: str, slug: str = "") -> bool:
    """Returns True for noisy crypto strike-price ladder markets (e.g. BTC above $47,500)."""
    q = str(question or "")
    s = str(slug or "").lower()
    if "$" in q and _PM_LADDER_ASSET_RE.search(q) and _PM_LADDER_DIR_RE.search(q):
        return True
    if any(
        tok in s
        for tok in (
            "-above-on-",
            "-below-on-",
            "what-price-will-bitcoin",
            "what-price-will-ethereum",
            "what-price-will-solana",
            "what-price-will-xrp",
            "bitcoin-up-or-down",
            "ethereum-up-or-down",
            "solana-up-or-down",
            "xrp-up-or-down",
        )
    ):
        return True
    return False


def _sparkline(values: list[float], width: int = 6) -> str:
    pts = [float(v) for v in values if isinstance(v, (int, float))]
    if len(pts) < 2:
        return ""
    lo = min(pts)
    hi = max(pts)
    if (hi - lo) < 0.01:
        return ""
    if len(pts) > width:
        sampled = [
            pts[min(len(pts) - 1, int(round(i * (len(pts) - 1) / (width - 1))))]
            for i in range(width)
        ]
    else:
        sampled = pts
    span = hi - lo
    out = []
    max_idx = len(_SPARK_BLOCKS) - 1
    for v in sampled:
        idx = int(round(((v - lo) / span) * max_idx))
        out.append(_SPARK_BLOCKS[max(0, min(max_idx, idx))])
    return "".join(out)


def _format_end_countdown(raw_end: Any, now_ts: float | None = None) -> str:
    s = str(raw_end or "").strip()
    if not s:
        return ""
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        now_val = time.time() if now_ts is None else now_ts
        diff_sec = dt.timestamp() - now_val
        date_lbl = dt.strftime("%b %d").replace(" 0", " ")
        if diff_sec <= 0.0:
            return f"{date_lbl} (ending)"
        hours = diff_sec / 3600.0
        if hours < 24.0:
            return f"Today ({max(1, int(round(hours)))}h)"
        days = max(1, int(round(hours / 24.0)))
        return f"{date_lbl} ({days}d)"
    except Exception:
        return _format_end_date(raw_end) if len(s) >= 10 else ""


def _fmt_wallet_age_simple(age_sec: float | None) -> str:
    if age_sec is None:
        return ""
    s = max(0.0, float(age_sec))
    if s < 3600.0:
        return f"{max(1, int(round(s / 60.0)))}m old"
    if s < 48 * 3600.0:
        return f"{max(1, int(round(s / 3600.0)))}h old"
    return f"{max(1, int(round(s / 86400.0)))}d old"


def _pm_bet_direction_line(outcome: str, bet_px: float, side: str = "BUY") -> tuple[str, float]:
    """
    Returns (bar_and_direction_html, event_yes_prob) so NO bets never confuse beginners.
    """
    o = str(outcome or "Yes").strip()
    ol = o.lower()
    px = max(0.01, min(0.99, float(bet_px or 0.5)))
    is_sell = str(side or "BUY").upper() == "SELL"
    if ol == "no":
        yes_prob = max(0.01, min(0.99, 1.0 - px))
        bar = _prob_bar(yes_prob, up=False)
        verb = "Exiting" if is_sell else "Betting"
        return (
            f"{bar} <b>{int(round(yes_prob * 100.0))}% chance</b> · {verb} <b>NO</b>",
            yes_prob,
        )
    if ol == "yes":
        yes_prob = px
        bar = _prob_bar(yes_prob, up=(not is_sell))
        verb = "Exiting" if is_sell else "Betting"
        return (
            f"{bar} <b>{int(round(yes_prob * 100.0))}% chance</b> · {verb} <b>YES</b>",
            yes_prob,
        )
    safe_out = html.escape(o[:32])
    bar = _prob_bar(px, up=(not is_sell))
    verb = "Exiting" if is_sell else "Betting"
    return (
        f'{bar} <b>{int(round(px * 100.0))}% chance</b> · {verb} <b>"{safe_out}"</b>',
        px,
    )


def _pm_crypto_ladder_key(question: str) -> str:
    q = str(question or "")
    if "$" not in q:
        return ""
    m_asset = _PM_LADDER_ASSET_RE.search(q)
    m_dir = _PM_LADDER_DIR_RE.search(q)
    if not m_asset or not m_dir:
        return ""
    a_raw = m_asset.group(1).lower()
    asset = {"bitcoin": "btc", "ethereum": "eth", "solana": "sol"}.get(a_raw, a_raw)
    d_raw = m_dir.group(1).lower()
    direction = "down" if d_raw in ("below", "under", "dip to") else "up"
    return f"pm_ladder:{asset}:{direction}"


async def _fetch_clob_summary(
    client: httpx.AsyncClient,
    token_id: str,
    outcome_label: str = "YES",
) -> str:
    det = await _fetch_clob_details(client, token_id, outcome_label=outcome_label)
    return str(det.get("line") or "")


def _build_hl_live_pnl_cb(addr: str, coin: str) -> str:
    raw = f"hlpnl:{str(addr or '').strip().lower()}:{hl_api_coin(coin)}"
    return raw.encode("utf-8")[:64].decode("utf-8", "ignore")


def _extract_primary_msg_target(targets: Any) -> tuple[str, int] | None:
    if not isinstance(targets, list) or not targets:
        return None
    chosen = None
    for t in targets:
        if isinstance(t, (tuple, list)) and len(t) >= 2 and int(t[1] or 0) > 0:
            if len(t) >= 3 and t[2] is not None:
                chosen = t
                break
            if chosen is None:
                chosen = t
    if chosen is None:
        return None
    return (str(chosen[0]), int(chosen[1]))


def _classify_hl_portfolio_conviction(
    curr_positions: dict[str, dict[str, Any]],
    coin: str,
    side: str,
) -> dict[str, Any]:
    """Classifies whether a whale position is directional conviction or a hedge."""
    tot_long = 0.0
    tot_short = 0.0
    this_side = str(side or "LONG").upper()
    this_coin = str(coin or "").upper()
    this_ntl = float((curr_positions.get(this_coin) or {}).get("notional") or 0.0)
    counter_coin, counter_side, counter_ntl = "", ("SHORT" if this_side == "LONG" else "LONG"), 0.0
    for c, pos in curr_positions.items():
        if not isinstance(pos, dict):
            continue
        ntl = max(0.0, float(pos.get("notional") or 0.0))
        ps = str(pos.get("side") or "").upper()
        if ps == "LONG":
            tot_long += ntl
        elif ps == "SHORT":
            tot_short += ntl
        if str(c).upper() != this_coin and ps and ps != this_side and ntl > counter_ntl:
            counter_coin = str(c).upper()
            counter_side = ps
            counter_ntl = ntl
    tot = tot_long + tot_short
    if tot <= 0.0:
        return {"kind": "conviction", "label": "", "same_share_pct": 100, "counter_coin": "", "counter_side": "", "counter_ntl": 0.0}
    same_ntl = tot_long if this_side == "LONG" else tot_short
    same_share = same_ntl / tot
    pct = int(round(same_share * 100.0))
    if same_share >= 0.72 or (this_ntl > 0.0 and counter_ntl < this_ntl * 0.30):
        return {
            "kind": "conviction",
            "label": f"🎯 <b>Book:</b> Conviction ({pct}% {this_side})",
            "same_share_pct": pct,
            "counter_coin": counter_coin,
            "counter_side": counter_side,
            "counter_ntl": counter_ntl,
        }
    if same_share >= 0.30 and counter_coin and (this_ntl <= 0.0 or counter_ntl >= this_ntl * 0.40):
        return {
            "kind": "pair_hedge",
            "label": f"⚖️ <b>Book:</b> Pair-Hedge (vs {_fmt_usd(counter_ntl)} {counter_side} ${html.escape(counter_coin)})",
            "same_share_pct": pct,
            "counter_coin": counter_coin,
            "counter_side": counter_side,
            "counter_ntl": counter_ntl,
        }
    opp_side = "SHORT" if this_side == "LONG" else "LONG"
    return {
        "kind": "hedge",
        "label": f"⚠️ <b>Book:</b> Hedge / Counter (book {100 - pct}% {opp_side})",
        "same_share_pct": pct,
        "counter_coin": counter_coin,
        "counter_side": counter_side,
        "counter_ntl": counter_ntl,
    }


async def _fetch_hl_whale_orders(
    client: httpx.AsyncClient,
    addr: str,
    coin: str,
    side: str,
    entry_px: float,
) -> dict[str, Any]:
    """Fetches resting TP/SL triggers and limit walls for a single whale+coin ($0, on alert only)."""
    api_coin = hl_api_coin(coin)
    dex = hl_coin_dex(api_coin)
    req_body: dict[str, Any] = {"type": "frontendOpenOrders", "user": addr}
    if dex:
        req_body["dex"] = dex
    try:
        resp = await client.post(
            HL_INFO_URL,
            json=req_body,
            timeout=5.0,
        )
        if resp.status_code != 200:
            return {}
        orders = resp.json()
        if not isinstance(orders, list) or not orders:
            return {}
    except Exception:
        return {}
    is_long = str(side or "LONG").upper() == "LONG"
    close_side = "A" if is_long else "B"
    open_side = "B" if is_long else "A"
    tp_px = 0.0
    sl_px = 0.0
    wall_usd = 0.0
    wall_px = 0.0
    for o in orders:
        if not isinstance(o, dict) or hl_api_coin(str(o.get("coin") or "")) != api_coin:
            continue
        o_side = str(o.get("side") or "").upper()
        try:
            lim_px = float(o.get("limitPx") or 0.0)
            trig_px = float(o.get("triggerPx") or 0.0)
            sz = float(o.get("sz") or o.get("origSz") or 0.0)
        except (TypeError, ValueError):
            continue
        is_trig = bool(o.get("isTrigger") or o.get("isPositionTpsl"))
        is_ro = bool(o.get("reduceOnly"))
        ref_px = trig_px if (is_trig and trig_px > 0.0) else lim_px
        if ref_px <= 0.0:
            continue
        if (is_trig or is_ro) and (o_side == close_side or not o_side):
            if entry_px > 0.0:
                if is_long:
                    if ref_px > entry_px and (tp_px <= 0.0 or ref_px < tp_px):
                        tp_px = ref_px
                    elif ref_px < entry_px and (sl_px <= 0.0 or ref_px > sl_px):
                        sl_px = ref_px
                else:
                    if ref_px < entry_px and (tp_px <= 0.0 or ref_px > tp_px):
                        tp_px = ref_px
                    elif ref_px > entry_px and (sl_px <= 0.0 or ref_px < sl_px):
                        sl_px = ref_px
        elif not is_ro and not is_trig and o_side == open_side and sz > 0.0 and lim_px > 0.0:
            ntl = sz * lim_px
            if ntl >= HL_ORDER_WALL_MIN_USD and ntl > wall_usd:
                wall_usd = ntl
                wall_px = lim_px
    if tp_px <= 0.0 and sl_px <= 0.0 and wall_usd <= 0.0:
        return {}
    return {"tp_px": tp_px, "sl_px": sl_px, "limit_wall_usd": round(wall_usd, 2), "limit_wall_px": wall_px}


def _format_hl_orders_line(orders_info: dict[str, Any], entry_px: float, side: str) -> str:
    if not isinstance(orders_info, dict) or not orders_info:
        return ""
    bits: list[str] = []
    tp_px = float(orders_info.get("tp_px") or 0.0)
    sl_px = float(orders_info.get("sl_px") or 0.0)
    wall_usd = float(orders_info.get("limit_wall_usd") or 0.0)
    wall_px = float(orders_info.get("limit_wall_px") or 0.0)
    is_long = str(side or "LONG").upper() == "LONG"
    if tp_px > 0.0:
        if entry_px > 0.0:
            dp = ((tp_px - entry_px) / entry_px * 100.0) * (1.0 if is_long else -1.0)
            bits.append(f"TP <code>{_fmt_price(tp_px)} ({dp:+.1f}%)</code>")
        else:
            bits.append(f"TP <code>{_fmt_price(tp_px)}</code>")
    if sl_px > 0.0:
        if entry_px > 0.0:
            ds = ((sl_px - entry_px) / entry_px * 100.0) * (1.0 if is_long else -1.0)
            bits.append(f"SL <code>{_fmt_price(sl_px)} ({ds:+.1f}%)</code>")
        else:
            bits.append(f"SL <code>{_fmt_price(sl_px)}</code>")
    if wall_usd >= HL_ORDER_WALL_MIN_USD and wall_px > 0.0:
        bits.append(f"🧱 Limit <code>{_fmt_usd(wall_usd)} @ {_fmt_price(wall_px)}</code>")
    return ("<b>Orders:</b> " + " · ".join(bits)) if bits else ""


async def _fetch_hl_close_pnl(
    client: httpx.AsyncClient,
    addr: str,
    coin: str,
    now_ts: float,
    *,
    since_ts: float = 0.0,
) -> tuple[float, float, bool]:
    try:
        if since_ts > 0.0:
            start_s = max(now_ts - 7 * 86400.0, since_ts - 60.0)
        else:
            start_s = now_ts - 3600.0
        start_ms = int(start_s * 1000.0)
        resp = await client.post(
            HL_INFO_URL,
            json={"type": "userFillsByTime", "user": addr, "startTime": start_ms},
            timeout=6.0,
        )
        if resp.status_code != 200:
            return 0.0, 0.0, False
        fills = resp.json()
        if not isinstance(fills, list):
            return 0.0, 0.0, False
        target = str(coin or "").strip().lower()
        close_fills: list[tuple[int, float, float, float, bool]] = []
        for f in fills:
            if not isinstance(f, dict):
                continue
            if str(f.get("coin") or "").strip().lower() != target:
                continue
            dir_s = str(f.get("dir") or "")
            try:
                cpnl = float(f.get("closedPnl") or 0.0)
                px = float(f.get("px") or 0.0)
                sz = abs(float(f.get("sz") or 0.0))
                t_ms = int(f.get("time") or 0)
            except (TypeError, ValueError):
                continue
            has_liq = bool(f.get("liquidation"))
            if "Close" in dir_s or cpnl != 0.0 or has_liq:
                close_fills.append((t_ms, cpnl, px, sz, has_liq))
        if not close_fills:
            return 0.0, 0.0, False
        # Group latest closing burst (within 60m of most recent close fill) so earlier scalps don't pollute
        max_t = max(x[0] for x in close_fills)
        if max_t > 0:
            burst = [x for x in close_fills if (max_t - x[0]) <= 3600_000]
        else:
            burst = close_fills
        total_pnl = 0.0
        weighted_px_num = 0.0
        total_sz = 0.0
        is_liq = False
        for _t_ms, cpnl, px, sz, has_liq in burst:
            total_pnl += cpnl
            if px > 0.0 and sz > 0.0:
                weighted_px_num += px * sz
                total_sz += sz
            if has_liq:
                is_liq = True
        exit_px = (weighted_px_num / total_sz) if total_sz > 0.0 else 0.0
        return total_pnl, exit_px, is_liq
    except Exception:
        return 0.0, 0.0, False


def qualifies_hl_fresh_insider_alert(res: WalletForensicResult) -> tuple[bool, bool]:
    """Returns (should_alert, is_apex_worthy) for a freshly bridged or dormant HL insider."""
    if res.verdict not in ("FRESH_INSIDER", "DORMANT_INSIDER"):
        return False, False
    coin = str(res.top_coin or "").strip().upper()
    direction = str(res.top_direction or "").strip().upper()
    if not coin or not direction or float(res.top_coin_notional_pct or 0.0) < 70.0:
        return False, False
    dep = float(res.deposit_usd or 0.0)
    ntl = float(res.top_notional_usd or 0.0)
    oi_pct = res.top_oi_impact_pct
    is_alt = coin not in MAJOR_COINS
    if is_alt:
        should = (
            dep >= HL_FRESH_MIN_DEPOSIT_USD
            and ntl >= HL_FRESH_ALT_MIN_NOTIONAL_USD
            and (
                ntl >= HL_FRESH_ALT_STRONG_NOTIONAL_USD
                or (oi_pct is not None and float(oi_pct) >= HL_FRESH_ALT_MIN_OI_PCT)
            )
        )
        is_apex = bool(
            should
            and (
                ntl >= HL_FRESH_ALT_APEX_NOTIONAL_USD
                or (oi_pct is not None and float(oi_pct) >= HL_FRESH_ALT_APEX_OI_PCT)
            )
        )
        return should, is_apex
    should_maj = dep >= HL_FRESH_MAJOR_MIN_DEPOSIT_USD and ntl >= HL_FRESH_MAJOR_MIN_NOTIONAL_USD
    return should_maj, False


def _hl_fresh_route_label(source: str) -> str:
    s = str(source or "").strip().lower()
    if s == "relay_send":
        return "Relay"
    if s == "hl_forward":
        return "HL 1-hop"
    return "Bridge2"


def format_hl_fresh_insider_card(
    res: WalletForensicResult,
    *,
    badge: str = "",
    armed_delay_min: float | None = None,
    bias_line: str = "",
) -> tuple[str, dict[str, Any]]:
    coin = str(res.top_coin or "").strip().upper()
    side = str(res.top_direction or "LONG").strip().upper()
    addr = str(res.wallet or "").strip().lower()
    safe_coin = html.escape(coin)
    side_icon = "🟢" if side == "LONG" else "🔴"
    if badge:
        badge_lbl = badge.upper()
    elif res.verdict == "DORMANT_INSIDER":
        badge_lbl = "DORMANT INSIDER"
    else:
        badge_lbl = "FRESH INSIDER"

    top_pos = next(
        (p for p in (res.positions or []) if p.coin.upper() == coin),
        res.positions[0] if res.positions else None,
    )
    ntl = float(res.top_notional_usd or (top_pos.notional_usd if top_pos else 0.0))
    lev_v = int(top_pos.leverage or 0) if top_pos else 0
    lev_t = f" {html.escape(str(top_pos.leverage_type or ''))}" if (top_pos and top_pos.leverage_type) else ""
    ent_px = float(top_pos.entry_px or 0.0) if top_pos else 0.0
    liq_px = float(top_pos.liquidation_px or 0.0) if (top_pos and top_pos.liquidation_px) else 0.0
    if liq_px > 0.0 and ent_px > 0.0:
        liq_dist = ((liq_px - ent_px) / ent_px) * 100.0
        liq_str = f"<code>{_fmt_price(liq_px)}</code> ({liq_dist:+.0f}%)"
    elif liq_px > 0.0:
        liq_str = f"<code>{_fmt_price(liq_px)}</code>"
    else:
        liq_str = "far"

    size_bits = [f"<b>Size</b> <code>{_fmt_usd(ntl)}</code>"]
    if lev_v > 0:
        size_bits.append(f"<code>{lev_v}x{lev_t}</code>")
    size_bits.append(f"<code>{float(res.top_coin_notional_pct or 0.0):.0f}% book</code>")
    if res.top_oi_impact_pct is not None and float(res.top_oi_impact_pct) >= 0.05:
        size_bits.append(f"<code>{float(res.top_oi_impact_pct):.2f}% OI</code>")

    if res.verdict == "DORMANT_INSIDER":
        id_tag = f"dormant {float(res.prior_dormancy_days or 0.0):.0f}d"
    else:
        id_tag = f"age {fmt_age_hours(res.account_age_hours)}"
    route_lbl = _hl_fresh_route_label(res.source)
    delay_s = f" · <code>+{armed_delay_min:.0f}m to entry</code>" if armed_delay_min is not None else ""
    scan_url = f"https://hypurrscan.io/address/{addr}#perps"
    trade_url = f"https://app.hyperliquid.xyz/trade/{quote(coin, safe='')}"

    bq_lines = [
        " · ".join(size_bits),
        f"<b>Entry</b> <code>{_fmt_price(ent_px)}</code> · <b>Liq</b> {liq_str}",
        f'↳ <a href="{scan_url}"><b>{_short_addr(addr)}</b></a> (<a href="https://hyperdash.info/trader/{addr}">HD</a>) · <code>{html.escape(id_tag)}</code> · <code>{int(res.total_fills or 0)} fills</code>',
        f"↳ <b>Funded</b> <code>{_fmt_usd(float(res.deposit_usd or 0.0))}</code> via <code>{route_lbl}</code>{delay_s}",
    ]
    if bias_line:
        bq_lines.append(bias_line)
    text = (
        f"{side_icon} <b>${safe_coin} {side}</b> · <code>HL</code> · <b>{badge_lbl}</b>\n"
        "<blockquote>" + "\n".join(bq_lines) + "</blockquote>"
    )
    kb = {
        "inline_keyboard": [
            [
                {"text": f"HL · {coin}", "url": trade_url},
                {"text": "🔄 Live PnL", "callback_data": _build_hl_live_pnl_cb(addr, coin)},
            ]
        ]
    }
    return text, kb


def format_hl_fresh_cluster_card(
    coin: str,
    side: str,
    entries: list[dict[str, Any]],
    *,
    oi_usd: float = 0.0,
) -> tuple[str, dict[str, Any]]:
    coin_u = str(coin or "").strip().upper()
    side_u = str(side or "LONG").strip().upper()
    safe_coin = html.escape(coin_u)
    side_icon = "🟢" if side_u == "LONG" else "🔴"
    ordered = sorted(entries, key=lambda e: float(e.get("notional") or 0.0), reverse=True)
    total_ntl = sum(float(e.get("notional") or 0.0) for e in ordered)
    total_dep = sum(float(e.get("deposit_usd") or 0.0) for e in ordered)
    oi_s = ""
    if oi_usd > 0.0:
        oi_pct = (total_ntl / oi_usd) * 100.0
        if oi_pct >= 0.05:
            oi_s = f" · <code>{oi_pct:.2f}% OI</code>"
    w_lines: list[str] = []
    for e in ordered[:4]:
        ea = str(e.get("addr") or "").strip().lower()
        rt = _hl_fresh_route_label(str(e.get("source") or ""))
        w_lines.append(
            f'• <a href="https://hypurrscan.io/address/{ea}#perps"><b>{_short_addr(ea)}</b></a>: '
            f'<code>{_fmt_usd(float(e.get("notional") or 0.0))}</code> via <code>{rt}</code>'
        )
    bq_lines = [
        f"<b>4h</b> <code>{len(ordered)} fresh wallets</code> · <b>Total</b> <code>{_fmt_usd(total_ntl)}</code>{oi_s}",
        f"<b>Bridged</b> <code>{_fmt_usd(total_dep)}</code>",
    ] + w_lines
    text = (
        f"🔥 <b>${safe_coin} {side_icon} {side_u}</b> · <code>HL</code> · <b>FRESH INSIDER CLUSTER</b>\n"
        "<blockquote>" + "\n".join(bq_lines) + "</blockquote>"
    )
    lead_addr = str(ordered[0].get("addr") or "").strip().lower() if ordered else ""
    trade_url = f"https://app.hyperliquid.xyz/trade/{quote(coin_u, safe='')}"
    kb = {
        "inline_keyboard": [
            [
                {"text": f"HL · {coin_u}", "url": trade_url},
                {"text": "🔄 Live PnL", "callback_data": _build_hl_live_pnl_cb(lead_addr, coin_u)},
            ]
        ]
    }
    return text, kb


def is_pm_niche_sniper(
    intel: dict[str, Any],
    *,
    total_usd: float,
    avg_px: float,
) -> tuple[bool, float]:
    """Detector C: High-calibration focused Polymarket specialist outside top volume."""
    if not isinstance(intel, dict) or intel.get("is_mm"):
        return False, 0.0
    if not (0.05 <= float(avg_px or 0.0) <= 0.80) or float(total_usd or 0.0) < PM_NICHE_SNIPER_MIN_USD:
        return False, 0.0
    n_mkts = int(intel.get("n_mkts") or 0)
    conv_pct = int(intel.get("conviction_pct") or 0)
    if not (0 < n_mkts <= PM_NICHE_SNIPER_MAX_MKTS) or conv_pct < PM_NICHE_SNIPER_MIN_CONV_PCT:
        return False, 0.0
    pnl_raw = intel.get("all_time_pnl")
    if pnl_raw is None:
        return False, 0.0
    pnl = float(pnl_raw)
    vol = float(intel.get("all_time_vol") or 0.0)
    if pnl < PM_NICHE_SNIPER_MIN_PNL_USD or vol < PM_NICHE_SNIPER_MIN_VOL_USD:
        return False, 0.0
    roi = pnl / vol
    if roi < PM_NICHE_SNIPER_MIN_ROI:
        return False, 0.0
    return True, round(roi * 100.0, 1)


class MacroRadarsEngine:
    """
    Autonomous $0-cost Hyperliquid Whale + Extremes Radar and Polymarket Odds + Whale Tape Radar.
    Posts directly to dedicated HEX // 00 forum topics with zero cold-start spam.
    """

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.hl_whales: list[dict[str, Any]] = []
        self.hl_leaderboard_ts: float = 0.0
        self.hl_whale_positions: dict[str, dict[str, dict[str, Any]]] = {}
        self.hl_recent_opens: dict[str, list[dict[str, Any]]] = {}
        self.hl_recent_flips: dict[str, list[dict[str, Any]]] = {}
        self.hl_oi_snapshots: dict[str, dict[str, Any]] = {}
        self.hl_known_perps: list[str] = []
        self.hl_known_hip3_perps: list[str] = []
        self.hl_coin_bias: dict[str, dict[str, Any]] = {}
        self.hl_tracked_alerts: dict[str, dict[str, Any]] = {}
        self.hl_closed_keys: dict[str, float] = {}
        self.hl_outcomes: list[dict[str, Any]] = []
        self.hl_bridge_last_block: int = 0
        self.hl_relay_last_ts: int = 0
        self.hl_known_solvers: list[str] = []
        self.hl_armed_wallets: dict[str, dict[str, Any]] = {}
        self.hl_recent_fresh_entries: dict[str, list[dict[str, Any]]] = {}
        self.pm_snapshots: dict[str, dict[str, Any]] = {}
        self.pm_leaderboard: dict[str, dict[str, Any]] = {}
        self.pm_leaderboard_ts: float = 0.0
        self.pm_last_trade_ts: int = 0
        self.pm_seen_txs: list[str] = []
        self.cooldowns: dict[str, float] = {}
        self.pm_last_alert_prob: dict[str, float] = {}
        self.pm_shock_count_24h: dict[str, list[float]] = {}
        self.pm_recent_buys: dict[str, list[dict[str, Any]]] = {}
        self.pm_niche_snipers: dict[str, dict[str, Any]] = {}
        self.pm_resonance_buys: dict[str, list[dict[str, Any]]] = {}
        self.pm_wallet_funders: dict[str, str] = {}
        self.pm_funder_wallets: dict[str, list[str]] = {}
        self.pm_tracked_bets: dict[str, dict[str, Any]] = {}
        self.pm_resolved_keys: dict[str, float] = {}
        self.pm_outcomes: list[dict[str, Any]] = []
        self.last_market_pulse_slot: str = ""
        self.last_market_pulse_msg_id: int = 0
        self._pm_funder_ts: list[float] = []
        self._hl_mark_prices: dict[str, float] = {}
        self._hl_mids_ts: float = 0.0
        self._pm_market_meta: dict[str, dict[str, Any]] = {}

        self._dirty: bool = False
        self._last_save_mono: float = 0.0
        self._last_hl_whales_mono: float = 0.0
        self._last_hl_market_mono: float = 0.0
        self._last_hl_insiders_mono: float = 0.0
        self._last_hl_armed_mono: float = 0.0
        self._last_pm_mono: float = 0.0
        self._last_pm_whales_mono: float = 0.0
        self._last_pm_outcomes_mono: float = 0.0
        self._busy_hl_whales: bool = False
        self._busy_hl_market: bool = False
        self._busy_hl_insiders: bool = False
        self._busy_hl_armed: bool = False
        self._busy_pm: bool = False
        self._busy_pm_whales: bool = False
        self._busy_pm_outcomes: bool = False
        self._hl_coin_markets: dict[str, CoinMarketInfo] = {}
        self._hl_coin_markets_ts: float = 0.0
        self._hl_fresh_profiled_ts: dict[str, float] = {}
        self._pm_exit_cursor: int = 0
        self._hl_pred_fund_cache: tuple[float, dict[str, dict[str, dict[str, Any]]]] = (0.0, {})
        self._hl_pred_fund_fail_mono: float = 0.0
        self._hl_candle_cache: dict[str, tuple[float, list[list[float]]]] = {}
        self._pm_series_cache: dict[str, tuple[float, list[tuple[float, float]], str]] = {}
        self.on_paper_event: Any = None

        self.load()

    def _emit_paper_event(self, payload: dict[str, Any]) -> None:
        cb = getattr(self, "on_paper_event", None)
        if not callable(cb):
            return
        try:
            cb(payload)
        except Exception:
            pass

    def load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            self.hl_whales = [w for w in (raw.get("hl_whales") or []) if isinstance(w, dict) and w.get("addr")]
            self.hl_leaderboard_ts = float(raw.get("hl_leaderboard_ts") or 0.0)
            if isinstance(raw.get("hl_whale_positions"), dict):
                self.hl_whale_positions = raw["hl_whale_positions"]
            if isinstance(raw.get("hl_recent_opens"), dict):
                self.hl_recent_opens = raw["hl_recent_opens"]
            if isinstance(raw.get("hl_recent_flips"), dict):
                self.hl_recent_flips = raw["hl_recent_flips"]
            if isinstance(raw.get("hl_oi_snapshots"), dict):
                self.hl_oi_snapshots = raw["hl_oi_snapshots"]
            if isinstance(raw.get("hl_known_perps"), list):
                self.hl_known_perps = [str(c).upper() for c in raw["hl_known_perps"] if c]
            if isinstance(raw.get("hl_known_hip3_perps"), list):
                self.hl_known_hip3_perps = [hl_api_coin(c) for c in raw["hl_known_hip3_perps"] if c]
            if isinstance(raw.get("hl_coin_bias"), dict):
                self.hl_coin_bias = raw["hl_coin_bias"]
            if isinstance(raw.get("hl_closed_keys"), dict):
                now_hl_ld = time.time()
                self.hl_closed_keys = {
                    str(k): float(v) for k, v in raw["hl_closed_keys"].items()
                    if (now_hl_ld - float(v or 0.0)) <= 14 * 86400.0
                }
            if isinstance(raw.get("hl_tracked_alerts"), dict):
                self.hl_tracked_alerts = {
                    str(k): dict(v)
                    for k, v in raw["hl_tracked_alerts"].items()
                    if isinstance(v, dict)
                    and int(v.get("msg_id") or 0) > 0
                    and float(v.get("entry_ts") or 0.0) > float(self.hl_closed_keys.get(str(k)) or 0.0)
                }
            if isinstance(raw.get("hl_outcomes"), list):
                self.hl_outcomes = [
                    dict(x) for x in raw["hl_outcomes"] if isinstance(x, dict) and "won" in x
                ][-300:]
            self.hl_bridge_last_block = int(raw.get("hl_bridge_last_block") or 0)
            self.hl_relay_last_ts = int(raw.get("hl_relay_last_ts") or 0)
            if isinstance(raw.get("hl_known_solvers"), list):
                self.hl_known_solvers = [
                    str(s).strip().lower()
                    for s in raw["hl_known_solvers"]
                    if isinstance(s, str) and _VALID_EVM_RE.match(s.strip())
                ][:20]
            if isinstance(raw.get("hl_armed_wallets"), dict):
                now_ld_hl = time.time()
                self.hl_armed_wallets = {
                    str(k).strip().lower(): dict(v)
                    for k, v in raw["hl_armed_wallets"].items()
                    if isinstance(v, dict) and float(v.get("expires_at") or 0.0) > now_ld_hl
                }
            if isinstance(raw.get("hl_recent_fresh_entries"), dict):
                now_ld_fr = time.time()
                self.hl_recent_fresh_entries = {
                    str(k): [
                        dict(e) for e in v
                        if isinstance(e, dict) and (now_ld_fr - float(e.get("ts") or 0.0)) <= HL_FRESH_CLUSTER_WINDOW_SEC
                    ][-10:]
                    for k, v in raw["hl_recent_fresh_entries"].items()
                    if isinstance(v, list)
                }
            if isinstance(raw.get("pm_snapshots"), dict):
                self.pm_snapshots = raw["pm_snapshots"]
            if isinstance(raw.get("pm_leaderboard"), dict):
                self.pm_leaderboard = raw["pm_leaderboard"]
            self.pm_leaderboard_ts = float(raw.get("pm_leaderboard_ts") or 0.0)
            self.pm_last_trade_ts = int(raw.get("pm_last_trade_ts") or 0)
            if isinstance(raw.get("pm_seen_txs"), list):
                self.pm_seen_txs = [str(tx) for tx in raw["pm_seen_txs"] if tx][-300:]
            if isinstance(raw.get("cooldowns"), dict):
                self.cooldowns = {str(k): float(v) for k, v in raw["cooldowns"].items()}
            if isinstance(raw.get("pm_last_alert_prob"), dict):
                self.pm_last_alert_prob = {str(k): float(v) for k, v in raw["pm_last_alert_prob"].items()}
            if isinstance(raw.get("pm_shock_count_24h"), dict):
                self.pm_shock_count_24h = {
                    str(k): [float(x) for x in v if isinstance(x, (int, float))]
                    for k, v in raw["pm_shock_count_24h"].items()
                    if isinstance(v, list)
                }
            if isinstance(raw.get("pm_recent_buys"), dict):
                self.pm_recent_buys = {
                    str(k): [dict(x) for x in v if isinstance(x, dict)]
                    for k, v in raw["pm_recent_buys"].items()
                    if isinstance(v, list)
                }
            if isinstance(raw.get("pm_niche_snipers"), dict):
                now_ld_ns = time.time()
                self.pm_niche_snipers = {
                    str(k).strip().lower(): dict(v)
                    for k, v in raw["pm_niche_snipers"].items()
                    if isinstance(v, dict) and (now_ld_ns - float(v.get("ts") or 0.0)) <= 30 * 86400.0
                }
            if isinstance(raw.get("pm_resonance_buys"), dict):
                now_ld_rb = time.time()
                self.pm_resonance_buys = {
                    str(k): [
                        dict(x) for x in v
                        if isinstance(x, dict) and (now_ld_rb - float(x.get("ts") or 0.0)) <= PM_RESONANCE_WINDOW_SEC
                    ][-12:]
                    for k, v in raw["pm_resonance_buys"].items()
                    if isinstance(v, list)
                }
            if isinstance(raw.get("pm_wallet_funders"), dict):
                self.pm_wallet_funders = {str(k).lower(): str(v).lower() for k, v in raw["pm_wallet_funders"].items() if k and isinstance(v, str)}
            if isinstance(raw.get("pm_funder_wallets"), dict):
                self.pm_funder_wallets = {
                    str(k).lower(): [str(w).lower() for w in v if isinstance(w, str)][:20]
                    for k, v in raw["pm_funder_wallets"].items()
                    if isinstance(v, list)
                }
            if isinstance(raw.get("pm_resolved_keys"), dict):
                now_ld = time.time()
                rk_items: list[tuple[str, float]] = []
                for k, v in raw["pm_resolved_keys"].items():
                    try:
                        ts_v = float(v)
                    except (TypeError, ValueError):
                        continue
                    if (now_ld - ts_v) <= 14 * 86400.0:
                        rk_items.append((str(k), ts_v))
                rk_items.sort(key=lambda kv: kv[1], reverse=True)
                self.pm_resolved_keys = dict(rk_items[:400])
            if isinstance(raw.get("pm_tracked_bets"), dict):
                loaded_bets: dict[str, dict[str, Any]] = {}
                for k, v in raw["pm_tracked_bets"].items():
                    if isinstance(v, dict) and v.get("cond_id"):
                        bv = dict(v)
                        if "ts" not in bv and "entry_ts" in bv:
                            bv["ts"] = bv["entry_ts"]
                        loaded_bets[str(k)] = bv
                for bk in list(self.pm_resolved_keys.keys()):
                    loaded_bets.pop(bk, None)
                self.pm_tracked_bets = loaded_bets
            if isinstance(raw.get("pm_outcomes"), list):
                self.pm_outcomes = [
                    dict(x) for x in raw["pm_outcomes"] if isinstance(x, dict) and "won" in x
                ][-300:]
            self.last_market_pulse_slot = str(raw.get("last_market_pulse_slot") or "")
            self.last_market_pulse_msg_id = int(raw.get("last_market_pulse_msg_id") or 0)
        except Exception as exc:
            logger.warning("Не удалось загрузить %s: %s", self.state_path.name, exc)

    def _prune_state(self, now: float) -> None:
        stale_cd = [k for k, ts in self.cooldowns.items() if (now - float(ts)) > 48 * 3600.0]
        for k in stale_cd:
            self.cooldowns.pop(k, None)

        for key in list(self.hl_recent_opens.keys()):
            entries = [e for e in (self.hl_recent_opens.get(key) or []) if (now - float(e.get("ts") or 0)) <= HL_CONFLUENCE_WINDOW_SEC]
            if entries:
                self.hl_recent_opens[key] = entries
            else:
                self.hl_recent_opens.pop(key, None)
        for key in list(self.hl_recent_flips.keys()):
            flips_p = [e for e in (self.hl_recent_flips.get(key) or []) if (now - float(e.get("ts") or 0)) <= HL_FLIP_WINDOW_SEC]
            if flips_p:
                self.hl_recent_flips[key] = flips_p
            else:
                self.hl_recent_flips.pop(key, None)

        stale_pm = [mid for mid, rec in self.pm_snapshots.items() if (now - float(rec.get("ts") or 0)) > 6 * 3600.0]
        for mid in stale_pm:
            self.pm_snapshots.pop(mid, None)
            self.pm_last_alert_prob.pop(mid, None)
        if len(self.pm_snapshots) > 400:
            ordered = sorted(self.pm_snapshots.items(), key=lambda kv: float(kv[1].get("ts") or 0), reverse=True)
            keep_ids = {k for k, _ in ordered[:400]}
            self.pm_snapshots = {k: v for k, v in ordered[:400]}
            self.pm_last_alert_prob = {k: v for k, v in self.pm_last_alert_prob.items() if k in keep_ids}

        if len(self.pm_seen_txs) > 300:
            self.pm_seen_txs = self.pm_seen_txs[-300:]

        for mid in list(self.pm_shock_count_24h.keys()):
            fresh_ts = [float(t) for t in (self.pm_shock_count_24h.get(mid) or []) if (now - float(t)) <= 86400.0]
            if fresh_ts:
                self.pm_shock_count_24h[mid] = fresh_ts[-6:]
            else:
                self.pm_shock_count_24h.pop(mid, None)

        for ck in list(self.pm_recent_buys.keys()):
            fresh_b = [b for b in (self.pm_recent_buys.get(ck) or []) if (now - float(b.get("ts") or 0.0)) <= 7200.0]
            if fresh_b:
                self.pm_recent_buys[ck] = fresh_b[-12:]
            else:
                self.pm_recent_buys.pop(ck, None)
        for nk in [k for k, v in self.pm_niche_snipers.items() if (now - float((v or {}).get("ts") or 0.0)) > 30 * 86400.0]:
            self.pm_niche_snipers.pop(nk, None)
        if len(self.pm_niche_snipers) > 150:
            ord_ns = sorted(self.pm_niche_snipers.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0.0), reverse=True)
            self.pm_niche_snipers = dict(ord_ns[:150])
        for rk in list(self.pm_resonance_buys.keys()):
            fresh_rb = [
                b for b in (self.pm_resonance_buys.get(rk) or [])
                if isinstance(b, dict) and (now - float(b.get("ts") or 0.0)) <= PM_RESONANCE_WINDOW_SEC
            ]
            if fresh_rb:
                self.pm_resonance_buys[rk] = fresh_rb[-12:]
            else:
                self.pm_resonance_buys.pop(rk, None)

        stale_oi = [c for c, rec in self.hl_oi_snapshots.items() if (now - float((rec or {}).get("ts") or 0.0)) > 6 * 3600.0]
        for c in stale_oi:
            self.hl_oi_snapshots.pop(c, None)

        stale_rk = [
            k for k, ts in self.pm_resolved_keys.items() if (now - float(ts or 0.0)) > 14 * 86400.0
        ]
        for k in stale_rk:
            self.pm_resolved_keys.pop(k, None)
        if len(self.pm_resolved_keys) > 400:
            ordered_rk = sorted(
                self.pm_resolved_keys.items(),
                key=lambda kv: float(kv[1] or 0.0),
                reverse=True,
            )
            self.pm_resolved_keys = dict(ordered_rk[:400])
        for bk in list(self.pm_resolved_keys.keys()):
            self.pm_tracked_bets.pop(bk, None)
        stale_bets = [
            bk
            for bk, rec in self.pm_tracked_bets.items()
            if rec.get("resolved") or (now - float(rec.get("entry_ts") or 0.0)) > 90 * 86400.0
        ]
        for bk in stale_bets:
            self.pm_tracked_bets.pop(bk, None)
        if len(self.pm_tracked_bets) > 60:
            ordered_b = sorted(
                self.pm_tracked_bets.items(),
                key=lambda kv: float(kv[1].get("entry_ts") or 0.0),
                reverse=True,
            )
            self.pm_tracked_bets = dict(ordered_b[:60])
        if len(self.pm_outcomes) > 300:
            self.pm_outcomes = self.pm_outcomes[-300:]
        stale_hl = [
            hk for hk, rec in self.hl_tracked_alerts.items()
            if (now - float((rec or {}).get("entry_ts") or 0.0)) > 7 * 86400.0
        ]
        for hk in stale_hl:
            self.hl_tracked_alerts.pop(hk, None)
        if len(self.hl_tracked_alerts) > 50:
            ordered_h = sorted(
                self.hl_tracked_alerts.items(),
                key=lambda kv: float(kv[1].get("entry_ts") or 0.0),
                reverse=True,
            )
            self.hl_tracked_alerts = dict(ordered_h[:50])
        if len(self.hl_outcomes) > 300:
            self.hl_outcomes = self.hl_outcomes[-300:]
        for wk in [k for k, v in self.hl_armed_wallets.items() if float((v or {}).get("expires_at") or 0.0) <= now]:
            self.hl_armed_wallets.pop(wk, None)
        if len(self.hl_armed_wallets) > 30:
            ord_a = sorted(self.hl_armed_wallets.items(), key=lambda kv: float((kv[1] or {}).get("armed_ts") or 0.0), reverse=True)
            self.hl_armed_wallets = dict(ord_a[:30])
        for fk in list(self.hl_recent_fresh_entries.keys()):
            fresh_f = [
                e for e in (self.hl_recent_fresh_entries.get(fk) or [])
                if isinstance(e, dict) and (now - float(e.get("ts") or 0.0)) <= HL_FRESH_CLUSTER_WINDOW_SEC
            ]
            if fresh_f:
                self.hl_recent_fresh_entries[fk] = fresh_f[-10:]
            else:
                self.hl_recent_fresh_entries.pop(fk, None)
        if len(self.hl_known_solvers) > 20:
            self.hl_known_solvers = self.hl_known_solvers[-20:]
        for pk in [k for k, ts in self._hl_fresh_profiled_ts.items() if (now - float(ts or 0.0)) > 1800.0]:
            self._hl_fresh_profiled_ts.pop(pk, None)

    def save(self, force: bool = False) -> None:
        now_m = time.monotonic()
        if not force and not self._dirty:
            return
        if not force and (now_m - self._last_save_mono) < 4.0:
            self._dirty = True
            return
        self._prune_state(time.time())
        payload = {
            "hl_whales": self.hl_whales,
            "hl_leaderboard_ts": self.hl_leaderboard_ts,
            "hl_whale_positions": self.hl_whale_positions,
            "hl_recent_opens": self.hl_recent_opens,
            "hl_recent_flips": self.hl_recent_flips,
            "hl_oi_snapshots": self.hl_oi_snapshots,
            "hl_known_perps": self.hl_known_perps,
            "hl_known_hip3_perps": self.hl_known_hip3_perps,
            "hl_coin_bias": self.hl_coin_bias,
            "hl_tracked_alerts": self.hl_tracked_alerts,
            "hl_closed_keys": self.hl_closed_keys,
            "hl_outcomes": self.hl_outcomes[-300:],
            "hl_bridge_last_block": int(self.hl_bridge_last_block or 0),
            "hl_relay_last_ts": int(self.hl_relay_last_ts or 0),
            "hl_known_solvers": list(self.hl_known_solvers)[-20:],
            "hl_armed_wallets": self.hl_armed_wallets,
            "hl_recent_fresh_entries": self.hl_recent_fresh_entries,
            "pm_snapshots": self.pm_snapshots,
            "pm_leaderboard": self.pm_leaderboard,
            "pm_leaderboard_ts": self.pm_leaderboard_ts,
            "pm_last_trade_ts": self.pm_last_trade_ts,
            "pm_seen_txs": self.pm_seen_txs,
            "cooldowns": self.cooldowns,
            "pm_last_alert_prob": self.pm_last_alert_prob,
            "pm_shock_count_24h": self.pm_shock_count_24h,
            "pm_recent_buys": self.pm_recent_buys,
            "pm_niche_snipers": dict(list(self.pm_niche_snipers.items())[-150:]),
            "pm_resonance_buys": self.pm_resonance_buys,
            "pm_wallet_funders": dict(list(self.pm_wallet_funders.items())[-300:]),
            "pm_funder_wallets": dict(list(self.pm_funder_wallets.items())[-200:]),
            "pm_tracked_bets": self.pm_tracked_bets,
            "pm_resolved_keys": self.pm_resolved_keys,
            "pm_outcomes": self.pm_outcomes[-300:],
            "last_market_pulse_slot": self.last_market_pulse_slot,
            "last_market_pulse_msg_id": int(self.last_market_pulse_msg_id or 0),
        }
        try:
            _save_json_atomic(self.state_path, payload)
            self._dirty = False
            self._last_save_mono = now_m
        except Exception as exc:
            logger.warning("Не удалось сохранить %s: %s", self.state_path.name, exc)

    def flush_if_dirty(self) -> None:
        if self._dirty:
            self.save(force=False)

    def _on_cooldown(self, key: str, ttl_sec: float, now: float) -> bool:
        last = float(self.cooldowns.get(key) or 0.0)
        return last > 0.0 and (now - last) < ttl_sec

    def export_dedup_state(self) -> dict[str, Any]:
        now = time.time()
        rk_fresh = [
            (str(k), round(float(v), 1))
            for k, v in self.pm_resolved_keys.items()
            if (now - float(v or 0.0)) <= 14 * 86400.0
        ]
        rk_fresh.sort(key=lambda kv: kv[1], reverse=True)
        return {
            "cooldowns": {
                str(k): round(float(v), 1)
                for k, v in self.cooldowns.items()
                if (now - float(v or 0.0)) <= 48 * 3600.0
            },
            "last_market_pulse_slot": str(self.last_market_pulse_slot or ""),
            "last_market_pulse_msg_id": int(self.last_market_pulse_msg_id or 0),
            "pm_seen_txs": list(self.pm_seen_txs)[-150:],
            "pm_last_trade_ts": int(self.pm_last_trade_ts or 0),
            "pm_last_alert_prob": {
                str(k): round(float(v), 4)
                for k, v in list(self.pm_last_alert_prob.items())[-200:]
                if v is not None
            },
            "pm_shock_count_24h": {
                str(k): fresh_ts
                for k, v in (self.pm_shock_count_24h or {}).items()
                if isinstance(v, list)
                and (fresh_ts := [round(float(t), 1) for t in v if (now - float(t or 0.0)) <= 86400.0][-6:])
            },
            "pm_tracked_bets": dict(
                sorted(
                    self.pm_tracked_bets.items(),
                    key=lambda kv: float((kv[1] or {}).get("entry_ts") or (kv[1] or {}).get("ts") or 0.0),
                    reverse=True,
                )[:60]
            ),
            "pm_niche_snipers": {
                str(k): dict(v)
                for k, v in list(self.pm_niche_snipers.items())[-150:]
                if isinstance(v, dict) and (now - float(v.get("ts") or 0.0)) <= 30 * 86400.0
            },
            "pm_resonance_buys": {
                str(k): [
                    dict(x) for x in v
                    if isinstance(x, dict) and (now - float(x.get("ts") or 0.0)) <= PM_RESONANCE_WINDOW_SEC
                ][-12:]
                for k, v in (self.pm_resonance_buys or {}).items()
                if isinstance(v, list)
            },
            "pm_resolved_keys": dict(rk_fresh[:300]),
            "pm_outcomes": list(self.pm_outcomes)[-150:],
            "hl_tracked_alerts": dict(
                sorted(
                    self.hl_tracked_alerts.items(),
                    key=lambda kv: float((kv[1] or {}).get("entry_ts") or 0.0),
                    reverse=True,
                )[:50]
            ),
            "hl_closed_keys": dict(
                sorted(
                    ((str(k), round(float(v), 1)) for k, v in (self.hl_closed_keys or {}).items() if (now - float(v or 0.0)) <= 14 * 86400.0),
                    key=lambda kv: kv[1],
                    reverse=True,
                )[:200]
            ),
            "hl_outcomes": list(self.hl_outcomes)[-150:],
            "hl_bridge_last_block": int(self.hl_bridge_last_block or 0),
            "hl_relay_last_ts": int(self.hl_relay_last_ts or 0),
            "hl_known_solvers": list(self.hl_known_solvers)[-20:],
            "hl_armed_wallets": {
                str(k): dict(v)
                for k, v in list(self.hl_armed_wallets.items())[-30:]
                if isinstance(v, dict) and float(v.get("expires_at") or 0.0) > now
            },
            "hl_recent_fresh_entries": {
                str(k): [
                    dict(e) for e in v
                    if isinstance(e, dict) and (now - float(e.get("ts") or 0.0)) <= HL_FRESH_CLUSTER_WINDOW_SEC
                ][-10:]
                for k, v in (self.hl_recent_fresh_entries or {}).items()
                if isinstance(v, list)
            },
            "hl_recent_flips": {
                str(k): [
                    dict(e) for e in v
                    if isinstance(e, dict) and (now - float(e.get("ts") or 0.0)) <= HL_FLIP_WINDOW_SEC
                ][-10:]
                for k, v in (self.hl_recent_flips or {}).items()
                if isinstance(v, list)
            },
        }

    def merge_dedup_state(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        now = time.time()
        cloud_rk = data.get("pm_resolved_keys")
        if isinstance(cloud_rk, dict):
            for k, v in cloud_rk.items():
                try:
                    ts = float(v)
                except (TypeError, ValueError):
                    continue
                if (now - ts) > 14 * 86400.0:
                    continue
                sk = str(k)
                if ts > float(self.pm_resolved_keys.get(sk) or 0.0):
                    self.pm_resolved_keys[sk] = ts
                    self._dirty = True
        stale_rk = [
            k for k, v in self.pm_resolved_keys.items() if (now - float(v or 0.0)) > 14 * 86400.0
        ]
        for k in stale_rk:
            self.pm_resolved_keys.pop(k, None)
            self._dirty = True
        if len(self.pm_resolved_keys) > 400:
            ordered_rk = sorted(
                self.pm_resolved_keys.items(),
                key=lambda kv: float(kv[1] or 0.0),
                reverse=True,
            )
            self.pm_resolved_keys = dict(ordered_rk[:400])
            self._dirty = True
        for bk in list(self.pm_resolved_keys.keys()):
            if bk in self.pm_tracked_bets:
                self.pm_tracked_bets.pop(bk, None)
                self._dirty = True
        cds = data.get("cooldowns")
        if isinstance(cds, dict):
            for k, v in cds.items():
                try:
                    ts = float(v)
                except (TypeError, ValueError):
                    continue
                if (now - ts) > 48 * 3600.0:
                    continue
                if ts > float(self.cooldowns.get(str(k)) or 0.0):
                    self.cooldowns[str(k)] = ts
                    self._dirty = True
        cloud_slot = str(data.get("last_market_pulse_slot") or "")
        if cloud_slot and cloud_slot > str(self.last_market_pulse_slot or ""):
            self.last_market_pulse_slot = cloud_slot
            self._dirty = True
        cloud_mp_id = int(data.get("last_market_pulse_msg_id") or 0)
        if cloud_mp_id > int(self.last_market_pulse_msg_id or 0):
            self.last_market_pulse_msg_id = cloud_mp_id
            self._dirty = True
        cloud_txs = data.get("pm_seen_txs")
        if isinstance(cloud_txs, list) and cloud_txs:
            existing = list(self.pm_seen_txs)
            seen = set(existing)
            added = False
            for tx in cloud_txs:
                s = str(tx or "")
                if s and s not in seen:
                    existing.append(s)
                    seen.add(s)
                    added = True
            if added:
                self.pm_seen_txs = existing[-300:]
                self._dirty = True
        try:
            cloud_last_ts = int(data.get("pm_last_trade_ts") or 0)
            if cloud_last_ts > int(self.pm_last_trade_ts or 0):
                self.pm_last_trade_ts = cloud_last_ts
                self._dirty = True
        except (TypeError, ValueError):
            pass
        cloud_shocks = data.get("pm_shock_count_24h")
        if isinstance(cloud_shocks, dict):
            for mid_k, raw_list in cloud_shocks.items():
                if not isinstance(raw_list, list):
                    continue
                smk = str(mid_k)
                cur_list = [float(t) for t in (self.pm_shock_count_24h.get(smk) or []) if (now - float(t or 0.0)) <= 86400.0]
                merged_ts = list(cur_list)
                added_sh = False
                for t_raw in raw_list:
                    try:
                        tf = float(t_raw)
                    except (TypeError, ValueError):
                        continue
                    if (now - tf) > 86400.0 or tf <= 0.0:
                        continue
                    if not any(abs(tf - ex_t) <= 60.0 for ex_t in merged_ts):
                        merged_ts.append(tf)
                        added_sh = True
                if added_sh or (merged_ts and len(merged_ts) != len(cur_list)):
                    merged_ts.sort()
                    self.pm_shock_count_24h[smk] = merged_ts[-6:]
                    self._dirty = True
        cloud_prob = data.get("pm_last_alert_prob")
        if isinstance(cloud_prob, dict):
            for mid_k, p_raw in cloud_prob.items():
                try:
                    pf = float(p_raw)
                except (TypeError, ValueError):
                    continue
                smk = str(mid_k)
                if smk not in self.pm_last_alert_prob:
                    self.pm_last_alert_prob[smk] = round(pf, 4)
                    self._dirty = True
                else:
                    c_sh = [float(t) for t in (cloud_shocks.get(smk) or [])] if isinstance(cloud_shocks, dict) else []
                    l_sh = [float(t) for t in (self.pm_shock_count_24h.get(smk) or [])]
                    if c_sh and (not l_sh or max(c_sh) > max(l_sh)):
                        self.pm_last_alert_prob[smk] = round(pf, 4)
                        self._dirty = True
        cloud_bets = data.get("pm_tracked_bets")
        if isinstance(cloud_bets, dict):
            for bk, bval in cloud_bets.items():
                if not isinstance(bval, dict) or not bval.get("cond_id"):
                    continue
                sbk = str(bk)
                if sbk in self.pm_resolved_keys:
                    continue
                if sbk not in self.pm_tracked_bets:
                    bv = dict(bval)
                    if "ts" not in bv and "entry_ts" in bv:
                        bv["ts"] = bv["entry_ts"]
                    self.pm_tracked_bets[sbk] = bv
                    self._dirty = True
                else:
                    cur_b = self.pm_tracked_bets[sbk]
                    if bval.get("odds_shift_12c_sent") and not cur_b.get("odds_shift_12c_sent"):
                        cur_b["odds_shift_12c_sent"] = True
                        self._dirty = True
                    if bval.get("player_exited") and not cur_b.get("player_exited"):
                        cur_b["player_exited"] = True
                        self._dirty = True
                    c_ms = [int(x) for x in (bval.get("milestones_sent") or []) if isinstance(x, (int, float))]
                    if c_ms:
                        l_ms = [int(x) for x in (cur_b.get("milestones_sent") or []) if isinstance(x, (int, float))]
                        u_ms = sorted(set(l_ms) | set(c_ms))
                        if u_ms != sorted(set(l_ms)):
                            cur_b["milestones_sent"] = u_ms
                            self._dirty = True
        cloud_out = data.get("pm_outcomes")
        if isinstance(cloud_out, list):
            seen_out = {
                (round(float(x.get("ts") or 0.0), 1), str(x.get("title") or ""))
                for x in self.pm_outcomes
                if isinstance(x, dict)
            }
            for x in cloud_out:
                if not isinstance(x, dict) or "won" not in x:
                    continue
                okey = (round(float(x.get("ts") or 0.0), 1), str(x.get("title") or ""))
                if okey not in seen_out:
                    self.pm_outcomes.append(dict(x))
                    seen_out.add(okey)
                    self._dirty = True
            if len(self.pm_outcomes) > 300:
                self.pm_outcomes = self.pm_outcomes[-300:]
        cloud_hl_ck = data.get("hl_closed_keys")
        if isinstance(cloud_hl_ck, dict):
            for hk, hv in cloud_hl_ck.items():
                try:
                    ts_h = float(hv)
                except (TypeError, ValueError):
                    continue
                if (now - ts_h) <= 14 * 86400.0:
                    shk = str(hk)
                    if ts_h > float(self.hl_closed_keys.get(shk) or 0.0):
                        self.hl_closed_keys[shk] = ts_h
                        self._dirty = True
        for chk in list(self.hl_closed_keys.keys()):
            if chk in self.hl_tracked_alerts:
                if float(self.hl_tracked_alerts[chk].get("entry_ts") or 0.0) <= float(self.hl_closed_keys.get(chk) or 0.0):
                    self.hl_tracked_alerts.pop(chk, None)
                    self._dirty = True
                else:
                    self.hl_closed_keys.pop(chk, None)
                    self._dirty = True
        cloud_hl_tr = data.get("hl_tracked_alerts")
        if isinstance(cloud_hl_tr, dict):
            for hk, hval in cloud_hl_tr.items():
                shk = str(hk)
                if not isinstance(hval, dict) or int(hval.get("msg_id") or 0) <= 0:
                    continue
                h_ts = float(hval.get("entry_ts") or 0.0)
                c_ts = float(self.hl_closed_keys.get(shk) or 0.0)
                if c_ts > 0.0 and h_ts <= c_ts:
                    continue
                if c_ts > 0.0 and h_ts > c_ts:
                    self.hl_closed_keys.pop(shk, None)
                    self._dirty = True
                if shk not in self.hl_tracked_alerts:
                    self.hl_tracked_alerts[shk] = dict(hval)
                    self._dirty = True
        cloud_hl_fl = data.get("hl_recent_flips")
        if isinstance(cloud_hl_fl, dict):
            for fk, fvals in cloud_hl_fl.items():
                if not isinstance(fvals, list):
                    continue
                cur_fl = [
                    dict(e) for e in (self.hl_recent_flips.get(str(fk)) or [])
                    if isinstance(e, dict) and (now - float(e.get("ts") or 0.0)) <= HL_FLIP_WINDOW_SEC
                ]
                seen_f = {str(e.get("addr") or "") for e in cur_fl}
                for fe in fvals:
                    if not isinstance(fe, dict):
                        continue
                    fts = float(fe.get("ts") or 0.0)
                    faddr = str(fe.get("addr") or "")
                    if faddr and faddr not in seen_f and (now - fts) <= HL_FLIP_WINDOW_SEC:
                        cur_fl.append(dict(fe))
                        seen_f.add(faddr)
                        self._dirty = True
                if cur_fl:
                    self.hl_recent_flips[str(fk)] = cur_fl[-10:]
        cloud_hl_out = data.get("hl_outcomes")
        if isinstance(cloud_hl_out, list):
            seen_ho = {
                (round(float(x.get("ts") or 0.0), 1), str(x.get("coin") or ""), str(x.get("whale_name") or ""))
                for x in self.hl_outcomes
                if isinstance(x, dict)
            }
            for x in cloud_hl_out:
                if not isinstance(x, dict) or "won" not in x:
                    continue
                hokey = (round(float(x.get("ts") or 0.0), 1), str(x.get("coin") or ""), str(x.get("whale_name") or ""))
                if hokey not in seen_ho:
                    self.hl_outcomes.append(dict(x))
                    seen_ho.add(hokey)
                    self._dirty = True
            if len(self.hl_outcomes) > 300:
                self.hl_outcomes = self.hl_outcomes[-300:]
        try:
            cloud_hb = int(data.get("hl_bridge_last_block") or 0)
            if cloud_hb > int(self.hl_bridge_last_block or 0):
                self.hl_bridge_last_block = cloud_hb
                self._dirty = True
        except (TypeError, ValueError):
            pass
        try:
            cloud_hr = int(data.get("hl_relay_last_ts") or 0)
            if cloud_hr > int(self.hl_relay_last_ts or 0):
                self.hl_relay_last_ts = cloud_hr
                self._dirty = True
        except (TypeError, ValueError):
            pass
        cloud_solvers = data.get("hl_known_solvers")
        if isinstance(cloud_solvers, list):
            ex_s = set(self.hl_known_solvers)
            for s in cloud_solvers:
                sl = str(s or "").strip().lower()
                if sl and _VALID_EVM_RE.match(sl) and sl not in ex_s:
                    self.hl_known_solvers.append(sl)
                    ex_s.add(sl)
                    self._dirty = True
            self.hl_known_solvers = self.hl_known_solvers[-20:]
        cloud_armed = data.get("hl_armed_wallets")
        if isinstance(cloud_armed, dict):
            for ak, aval in cloud_armed.items():
                if not isinstance(aval, dict):
                    continue
                al = str(ak or "").strip().lower()
                if float(aval.get("expires_at") or 0.0) <= now or not _VALID_EVM_RE.match(al):
                    continue
                if al not in self.hl_armed_wallets:
                    self.hl_armed_wallets[al] = dict(aval)
                    self._dirty = True
        cloud_fr = data.get("hl_recent_fresh_entries")
        if isinstance(cloud_fr, dict):
            for fk, fvals in cloud_fr.items():
                if not isinstance(fvals, list):
                    continue
                cur_fe = [
                    dict(e) for e in (self.hl_recent_fresh_entries.get(str(fk)) or [])
                    if isinstance(e, dict) and (now - float(e.get("ts") or 0.0)) <= HL_FRESH_CLUSTER_WINDOW_SEC
                ]
                seen_fe = {str(e.get("addr") or "").lower() for e in cur_fe}
                for fe in fvals:
                    if not isinstance(fe, dict):
                        continue
                    fts = float(fe.get("ts") or 0.0)
                    fa = str(fe.get("addr") or "").strip().lower()
                    if fa and fa not in seen_fe and (now - fts) <= HL_FRESH_CLUSTER_WINDOW_SEC:
                        cur_fe.append(dict(fe))
                        seen_fe.add(fa)
                        self._dirty = True
                if cur_fe:
                    self.hl_recent_fresh_entries[str(fk)] = cur_fe[-10:]
        cloud_ns = data.get("pm_niche_snipers")
        if isinstance(cloud_ns, dict):
            for nk, nval in cloud_ns.items():
                if not isinstance(nval, dict):
                    continue
                nl = str(nk or "").strip().lower()
                nts = float(nval.get("ts") or 0.0)
                if not nl or (now - nts) > 30 * 86400.0:
                    continue
                cur_n = self.pm_niche_snipers.get(nl)
                if cur_n is None or nts > float(cur_n.get("ts") or 0.0):
                    self.pm_niche_snipers[nl] = dict(nval)
                    self._dirty = True
            if len(self.pm_niche_snipers) > 150:
                ord_ns = sorted(self.pm_niche_snipers.items(), key=lambda kv: float((kv[1] or {}).get("ts") or 0.0), reverse=True)
                self.pm_niche_snipers = dict(ord_ns[:150])
        cloud_rb = data.get("pm_resonance_buys")
        if isinstance(cloud_rb, dict):
            for rk, rvals in cloud_rb.items():
                if not isinstance(rvals, list):
                    continue
                cur_rb = [
                    dict(e) for e in (self.pm_resonance_buys.get(str(rk)) or [])
                    if isinstance(e, dict) and (now - float(e.get("ts") or 0.0)) <= PM_RESONANCE_WINDOW_SEC
                ]
                seen_rb = {(str(e.get("wallet") or "").lower(), str(e.get("role") or "")) for e in cur_rb}
                for re_it in rvals:
                    if not isinstance(re_it, dict):
                        continue
                    rts = float(re_it.get("ts") or 0.0)
                    rw = str(re_it.get("wallet") or "").strip().lower()
                    rr = str(re_it.get("role") or "")
                    if rw and (rw, rr) not in seen_rb and (now - rts) <= PM_RESONANCE_WINDOW_SEC:
                        cur_rb.append(dict(re_it))
                        seen_rb.add((rw, rr))
                        self._dirty = True
                if cur_rb:
                    self.pm_resonance_buys[str(rk)] = cur_rb[-12:]

    async def _ensure_slot_topic(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        slot: str,
        title: str,
    ) -> bool:
        if not group_ui or not getattr(group_ui, "group_chat_id", ""):
            return True
        topics = getattr(group_ui, "topics", None) or {}
        if slot in topics and topics[slot]:
            return True
        tid = await group_ui.ensure_topic(client, cfg.telegram_bot_token, slot, title)
        if tid:
            try:
                await group_ui.sync_to_github(client)
            except Exception as exc:
                logger.debug("Ошибка sync_to_github после создания топика %s: %s", slot, exc)
            return True
        return False

    async def ensure_topics(self, client: httpx.AsyncClient, cfg: Any, group_ui: Any) -> None:
        await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
        await self._ensure_slot_topic(client, cfg, group_ui, PM_TOPIC_SLOT, PM_TOPIC_TITLE)

    async def _fetch_hl_candles(
        self,
        client: httpx.AsyncClient,
        coin: str,
        interval: str = "15m",
        hours: int = 12,
    ) -> list[list[float]]:
        c_api = hl_api_coin(coin)
        if not c_api or client is None or not hasattr(client, "post"):
            return []
        ck = f"{c_api}:{interval}:{hours}"
        now_m = time.monotonic()
        cached = self._hl_candle_cache.get(ck)
        if cached and (now_m - cached[0]) < 90.0:
            return cached[1]
        now_ms = int(time.time() * 1000)
        start_ms = now_ms - int(hours) * 3600 * 1000
        try:
            r = await client.post(
                HL_INFO_URL,
                json={"type": "candleSnapshot", "req": {"coin": c_api, "interval": interval, "startTime": start_ms, "endTime": now_ms}},
                timeout=6.0,
            )
            if r.status_code != 200:
                return []
            raw = r.json()
            if not isinstance(raw, list):
                return []
            out: list[list[float]] = []
            for row in raw:
                if not isinstance(row, dict):
                    continue
                try:
                    t_s = float(row.get("t") or 0.0) / 1000.0
                    o_v = float(row.get("o"))
                    h_v = float(row.get("h"))
                    l_v = float(row.get("l"))
                    c_v = float(row.get("c"))
                    v_v = float(row.get("v") or 0.0)
                except (TypeError, ValueError):
                    continue
                if o_v > 0.0 and h_v > 0.0 and l_v > 0.0 and c_v > 0.0:
                    out.append([t_s, o_v, h_v, l_v, c_v, max(0.0, v_v)])
            if out:
                out.sort(key=lambda r: r[0])
            if len(self._hl_candle_cache) > 80:
                self._hl_candle_cache.clear()
            if out:
                self._hl_candle_cache[ck] = (now_m, out)
            return out
        except Exception:
            return []

    async def _fetch_hl_candles_adaptive(
        self,
        client: httpx.AsyncClient,
        coin: str,
        *,
        badge: str = "",
        notional_usd: float = 0.0,
    ) -> tuple[list[list[float]], str]:
        pref_iv, _pref_h = select_hl_timeframe(coin, badge=badge, notional_usd=notional_usd)
        cascade = [("4h", 192), ("1h", 48), ("15m", 12)] if pref_iv == "4h" else [("1h", 48), ("15m", 12)]
        best_short: tuple[list[list[float]], str] = ([], pref_iv)
        for iv, hrs in cascade:
            rows = await self._fetch_hl_candles(client, coin, interval=iv, hours=hrs)
            if len(rows) >= 8:
                return (rows, iv)
            if len(rows) >= 4 and len(rows) > len(best_short[0]):
                best_short = (rows, iv)
        return best_short

    async def _fetch_pm_odds_series(
        self,
        client: httpx.AsyncClient,
        token_id: str,
        *,
        invert_for_no: bool = False,
    ) -> tuple[list[tuple[float, float]], str]:
        tid = str(token_id or "").strip()
        if not tid or client is None or not hasattr(client, "get"):
            return ([], "24H")
        ck = f"{tid}:{'N' if invert_for_no else 'Y'}"
        now_m = time.monotonic()
        cached = self._pm_series_cache.get(ck)
        if cached and (now_m - cached[0]) < 90.0:
            return (cached[1], cached[2])
        for iv, lbl in (("1d", "24H"), ("1w", "7D")):
            try:
                r = await client.get(
                    PM_PRICES_HISTORY_URL,
                    params={"token_id": tid, "interval": iv},
                    timeout=5.0,
                )
                if r.status_code != 200:
                    continue
                rows = (r.json() or {}).get("data") or []
                if not isinstance(rows, list):
                    continue
                pts: list[tuple[float, float]] = []
                for idx_pt, pt in enumerate(rows):
                    if not isinstance(pt, dict):
                        continue
                    try:
                        px = float(pt.get("price"))
                        raw_ts_p = pt.get("timestamp")
                        if isinstance(raw_ts_p, str) and ("-" in raw_ts_p or "T" in raw_ts_p):
                            ts_v = datetime.fromisoformat(raw_ts_p.replace("Z", "+00:00")).timestamp()
                        else:
                            ts_v = float(raw_ts_p or idx_pt)
                        if ts_v > 1e11:
                            ts_v /= 1000.0
                    except (TypeError, ValueError):
                        continue
                    if 0.0 <= px <= 1.0:
                        adj_px = (1.0 - px) if invert_for_no else px
                        pts.append((ts_v, adj_px))
                if len(pts) >= 6 or (iv == "1w" and len(pts) >= 4):
                    if len(pts) > 80:
                        step = max(1, len(pts) // 80)
                        sampled = pts[::step]
                        if sampled[-1] != pts[-1]:
                            sampled.append(pts[-1])
                        pts = sampled
                    if len(self._pm_series_cache) > 80:
                        self._pm_series_cache.clear()
                    self._pm_series_cache[ck] = (now_m, pts, lbl)
                    return (pts, lbl)
            except Exception:
                continue
        return ([], "24H")

    def _format_hl_bias_line(
        self,
        coin: str,
        exclude_side: str = "",
        exclude_ntl: float = 0.0,
    ) -> str:
        rec = self.hl_coin_bias.get(hl_api_coin(coin))
        if not isinstance(rec, dict):
            return ""
        ln = int(rec.get("long_n") or 0)
        sn = int(rec.get("short_n") or 0)
        lu = float(rec.get("long_usd") or 0.0)
        su = float(rec.get("short_usd") or 0.0)
        is_excluded = False
        if exclude_side and exclude_ntl > 0.0:
            if exclude_side == "LONG" and ln > 0:
                ln -= 1
                lu = max(0.0, lu - exclude_ntl)
                is_excluded = True
            elif exclude_side == "SHORT" and sn > 0:
                sn -= 1
                su = max(0.0, su - exclude_ntl)
                is_excluded = True
        tot = lu + su
        if (ln + sn) <= 0 or tot <= 0.0:
            return ""
        long_pct_v = (lu / tot) * 100.0
        bar_s = f"<code>{_prob_bar(long_pct_v / 100.0, width=5)}</code>"
        if lu >= su:
            dom = f"{int(round(long_pct_v))}% LONG"
        else:
            dom = f"{int(round((su / tot) * 100.0))}% SHORT"
        lbl = "Other Whales" if is_excluded else "Whales"
        return f"<b>{lbl}</b> {bar_s} <b>{dom}</b> (<code>{_fmt_usd(lu)}/{_fmt_usd(su)}</code>)"

    async def _fetch_hl_cross_funding_data(self, client: httpx.AsyncClient, coin: str) -> dict[str, float]:
        now_m = time.monotonic()
        cached_ts, cached_map = self._hl_pred_fund_cache
        if (not cached_map or (now_m - cached_ts) >= 120.0) and (
            self._hl_pred_fund_fail_mono <= 0.0 or (now_m - self._hl_pred_fund_fail_mono) >= 60.0
        ):
            try:
                resp = await client.post(HL_INFO_URL, json={"type": "predictedFundings"}, timeout=6.0)
                if resp.status_code == 200:
                    raw = resp.json()
                    new_map: dict[str, dict[str, dict[str, Any]]] = {}
                    if isinstance(raw, list):
                        for item in raw:
                            if not (isinstance(item, list) and len(item) >= 2 and isinstance(item[1], list)):
                                continue
                            c_name = str(item[0] or "").strip().upper()
                            venues: dict[str, dict[str, Any]] = {}
                            for v_entry in item[1]:
                                if isinstance(v_entry, list) and len(v_entry) >= 2 and isinstance(v_entry[1], dict):
                                    venues[str(v_entry[0])] = v_entry[1]
                            if c_name and venues:
                                new_map[c_name] = venues
                    if new_map:
                        cached_map = new_map
                        self._hl_pred_fund_cache = (now_m, new_map)
                        self._hl_pred_fund_fail_mono = 0.0
                    else:
                        self._hl_pred_fund_fail_mono = now_m
                else:
                    self._hl_pred_fund_fail_mono = now_m
            except Exception:
                self._hl_pred_fund_fail_mono = now_m
                return {}
        venues = cached_map.get(coin.upper())
        if not venues:
            return {}
        out: dict[str, float] = {}
        for api_key, label in (("HlPerp", "HL"), ("BinPerp", "Bin"), ("BybitPerp", "Bybit")):
            v_data = venues.get(api_key)
            if not isinstance(v_data, dict):
                continue
            try:
                rate = float(v_data.get("fundingRate") or 0.0)
                default_iv = 1.0 if api_key == "HlPerp" else 8.0
                interval_h = float(v_data.get("fundingIntervalHours") or default_iv)
                if interval_h <= 0.0:
                    interval_h = default_iv
                out[label] = rate * (24.0 / interval_h) * 365.0 * 100.0
            except (TypeError, ValueError):
                continue
        return out

    async def _fetch_hl_cross_funding(self, client: httpx.AsyncClient, coin: str, *, exclude_hl: bool = False) -> str:
        apr_map = await self._fetch_hl_cross_funding_data(client, coin)
        if len(apr_map) < 2:
            return ""
        aprs = list(apr_map.values())
        if (max(aprs) - min(aprs)) < 15.0:
            return ""
        items = [(lbl, val) for lbl, val in apr_map.items() if not (exclude_hl and lbl == "HL")]
        if not items:
            return ""
        parts = [f"{lbl} {_fmt_apr(val)}" for lbl, val in items]
        prefix = "Venues:" if exclude_hl else "Cross-venue APR:"
        return f"🌐 <b>{prefix}</b> {' · '.join(parts)}"

    def _record_hl_tracked_alert(
        self,
        *,
        addr: str,
        whale_name: str,
        coin: str,
        side: str,
        entry_px: float,
        notional: float,
        lev: int,
        targets: Any,
        now: float,
        setup: str = "whale_open",
    ) -> None:
        chosen_full = None
        if isinstance(targets, list):
            for t in targets:
                if isinstance(t, (tuple, list)) and len(t) >= 2 and int(t[1] or 0) > 0:
                    if len(t) >= 3 and t[2] is not None:
                        chosen_full = t
                        break
                    if chosen_full is None:
                        chosen_full = t
        if chosen_full is None:
            return
        chat_id = str(chosen_full[0])
        msg_id = int(chosen_full[1])
        thread_id = int(chosen_full[2]) if (len(chosen_full) >= 3 and chosen_full[2] is not None) else None
        api_coin = hl_api_coin(coin)
        key = f"{str(addr).lower()}:{api_coin}"
        self.hl_closed_keys.pop(key, None)
        self.hl_tracked_alerts[key] = {
            "chat_id": chat_id,
            "msg_id": msg_id,
            "addr": str(addr).lower(),
            "whale_name": str(whale_name or "")[:32],
            "coin": api_coin,
            "side": str(side).upper(),
            "entry_px": float(entry_px or 0.0),
            "notional": round(float(notional or 0.0), 2),
            "lev": max(1, int(lev or 1)),
            "entry_ts": round(float(now), 1),
            "setup": str(setup or "whale_open"),
            "milestones_sent": [],
        }
        if len(self.hl_tracked_alerts) > 50:
            ordered_h = sorted(
                self.hl_tracked_alerts.items(),
                key=lambda kv: float(kv[1].get("entry_ts") or 0.0),
                reverse=True,
            )
            self.hl_tracked_alerts = dict(ordered_h[:50])
        self._dirty = True
        self._emit_paper_event(
            {
                "type": "hl_open",
                "coin": api_coin,
                "side": str(side).upper(),
                "entry_px": float(entry_px or 0.0),
                "setup": str(setup or "whale_open"),
                "notional": float(notional or 0.0),
                "addr": str(addr or "").lower(),
                "whale_name": str(whale_name or "")[:32],
                "chat_id": chat_id,
                "msg_id": msg_id,
                "thread_id": thread_id,
            }
        )

    def get_hl_summary(self, days: int = 7) -> dict[str, Any]:
        cutoff = time.time() - max(1.0, float(days)) * 86400.0
        wins = 0
        losses = 0
        net_pnl = 0.0
        roe_sum = 0.0
        for row in self.hl_outcomes:
            if not isinstance(row, dict) or float(row.get("ts") or 0.0) < cutoff:
                continue
            if row.get("won"):
                wins += 1
            else:
                losses += 1
            net_pnl += float(row.get("pnl_usd") or 0.0)
            roe_sum += float(row.get("roe_pct") or 0.0)
        tot = wins + losses
        return {
            "wins": wins,
            "losses": losses,
            "open": len(self.hl_tracked_alerts),
            "net_pnl_usd": round(net_pnl, 2),
            "avg_roe": round(roe_sum / tot, 1) if tot > 0 else 0.0,
        }

    async def _refresh_hl_leaderboard(self, client: httpx.AsyncClient) -> bool:
        try:
            resp = await client.get(HL_LEADERBOARD_URL, timeout=25.0)
            if resp.status_code != 200:
                logger.warning("HL leaderboard HTTP %s", resp.status_code)
                return False
            rows = (resp.json() or {}).get("leaderboardRows") or []
            month_cands: list[dict[str, Any]] = []
            week_cands: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                addr = str(row.get("ethAddress") or "").strip().lower()
                if not _VALID_EVM_RE.match(addr):
                    continue
                try:
                    av = float(row.get("accountValue") or 0.0)
                except (TypeError, ValueError):
                    continue
                if av < HL_WHALE_MIN_ACCOUNT_USD:
                    continue
                wp_map: dict[str, dict[str, float]] = {}
                for item in (row.get("windowPerformances") or []):
                    if isinstance(item, list) and len(item) >= 2 and isinstance(item[1], dict):
                        win_name = str(item[0])
                        m = item[1]
                        try:
                            wp_map[win_name] = {
                                "pnl": float(m.get("pnl") or 0.0),
                                "roi": float(m.get("roi") or 0.0),
                                "vlm": float(m.get("vlm") or 0.0),
                            }
                        except (TypeError, ValueError):
                            continue
                month = wp_map.get("month") or {}
                week = wp_map.get("week") or {}
                m_pnl = float(month.get("pnl") or 0.0)
                m_roi = float(month.get("roi") or 0.0)
                m_vlm = float(month.get("vlm") or 0.0)
                w_pnl = float(week.get("pnl") or 0.0)
                w_roi = float(week.get("roi") or 0.0)
                if m_vlm < max(500_000.0, av * 0.5):
                    continue
                # Анти-HFT / маркет-мейкер фильтр по обороту относительно депозита
                churn = m_vlm / max(av, 1.0)
                if churn > 350.0 or (churn > 180.0 and m_roi < 0.25):
                    continue
                raw_name = row.get("displayName")
                name = str(raw_name).strip()[:32] if raw_name else ""
                rec = {
                    "addr": addr,
                    "name": name,
                    "account_value": round(av, 2),
                    "month_pnl": round(m_pnl, 2),
                    "month_roi": round(m_roi, 4),
                    "month_vlm": round(m_vlm, 2),
                    "week_pnl": round(w_pnl, 2),
                    "week_roi": round(w_roi, 4),
                }
                if m_pnl >= HL_WHALE_MIN_MONTH_PNL_USD and w_pnl > 0.0 and m_roi >= HL_WHALE_MIN_MONTH_ROI:
                    month_cands.append({**rec, "tier": "top_30d"})
                elif w_pnl >= HL_WHALE_MIN_WEEK_PNL_USD and w_roi >= HL_WHALE_MIN_WEEK_ROI and m_pnl > 0.0:
                    week_cands.append({**rec, "tier": "hot_7d"})
            if not month_cands and not week_cands:
                return False
            month_cands.sort(key=lambda x: x["month_pnl"], reverse=True)
            chosen = month_cands[:HL_WHALE_MONTH_LIMIT]
            chosen_addrs = {c["addr"] for c in chosen}
            week_cands = [c for c in week_cands if c["addr"] not in chosen_addrs]
            week_cands.sort(key=lambda x: x["week_pnl"], reverse=True)
            extra = week_cands[:HL_WHALE_WEEK_EXTRA]
            self.hl_whales = (chosen + extra)[:HL_WHALE_LIMIT]
            self.hl_leaderboard_ts = time.time()
            self._dirty = True
            self.save(force=True)
            logger.info("📈 HL Leaderboard обновлён: %d активных китов (30d=%d, hot7d=%d)", len(self.hl_whales), len(chosen), len(extra))
            return True
        except Exception as exc:
            logger.warning("Ошибка обновления HL Leaderboard: %s", exc)
            return False

    async def _poll_hl_whales(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        now = time.time()
        if not self.hl_whales or (now - self.hl_leaderboard_ts) >= HL_LEADERBOARD_TTL_SEC:
            await self._refresh_hl_leaderboard(client)
        if not self.hl_whales:
            return

        sem = asyncio.Semaphore(10)

        async def _fetch_whale(whale: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
            addr = whale["addr"]
            async with sem:
                native_data: dict[str, Any] | None = None
                try:
                    r = await client.post(
                        HL_INFO_URL,
                        json={"type": "clearinghouseState", "user": addr},
                        timeout=10.0,
                    )
                    if r.status_code == 200:
                        data = r.json()
                        if isinstance(data, dict):
                            native_data = data
                except Exception:
                    pass
                if native_data is None:
                    return whale, None
                # Also merge HIP-3 equity positions (xyz:ANT, xyz:NVDA, etc.) fail-open
                merged_aps = list(native_data.get("assetPositions") or [])
                try:
                    base_av = float((native_data.get("marginSummary") or {}).get("accountValue") or 0.0)
                except (TypeError, ValueError):
                    base_av = 0.0
                extra_av = 0.0
                for h_dex in HL_HIP3_WHALE_DEXS:
                    try:
                        rh = await client.post(
                            HL_INFO_URL,
                            json={"type": "clearinghouseState", "user": addr, "dex": h_dex},
                            timeout=8.0,
                        )
                        if rh.status_code != 200:
                            continue
                        h_data = rh.json()
                        if not isinstance(h_data, dict):
                            continue
                        h_aps = h_data.get("assetPositions") or []
                        if isinstance(h_aps, list) and h_aps:
                            for hap in h_aps:
                                hpos = (hap or {}).get("position") if isinstance(hap, dict) else None
                                hcoin = str((hpos or {}).get("coin") or "")
                                if ":" in hcoin:
                                    merged_aps.append(hap)
                        try:
                            hav = float((h_data.get("marginSummary") or {}).get("accountValue") or 0.0)
                            if hav > 0.0 and hav != base_av:
                                extra_av += hav
                        except (TypeError, ValueError):
                            pass
                    except Exception:
                        continue
                out_st = dict(native_data)
                out_st["assetPositions"] = merged_aps
                if extra_av > 0.0:
                    ms_copy = dict(native_data.get("marginSummary") or {})
                    ms_copy["accountValue"] = str(base_av + extra_av)
                    out_st["marginSummary"] = ms_copy
                return whale, out_st

        results = await asyncio.gather(*(_fetch_whale(w) for w in self.hl_whales))
        active_addrs = {w["addr"] for w in self.hl_whales}
        for stale_addr in [a for a in self.hl_whale_positions if a not in active_addrs]:
            self.hl_whale_positions.pop(stale_addr, None)
            self._dirty = True

        # Parse all responses first so Top-25 consensus bias is fresh for every alert below
        parsed_whales: list[tuple[dict[str, Any], float, dict[str, dict[str, Any]]]] = []
        curr_pos_by_addr: dict[str, dict[str, dict[str, Any]]] = {}
        new_bias: dict[str, dict[str, Any]] = {}

        for whale, st in results:
            addr = whale["addr"]
            if not st:
                # Item #13: Never blend stale disk positions into fresh HL bias on HTTP error.
                continue

            try:
                margin_av = float((st.get("marginSummary") or {}).get("accountValue") or whale.get("account_value") or 0.0)
            except (TypeError, ValueError):
                margin_av = float(whale.get("account_value") or 0.0)

            curr_positions: dict[str, dict[str, Any]] = {}
            for ap in (st.get("assetPositions") or []):
                if not isinstance(ap, dict):
                    continue
                pos = ap.get("position")
                if not isinstance(pos, dict):
                    continue
                coin = hl_api_coin(str(pos.get("coin") or ""))
                try:
                    szi = float(pos.get("szi") or 0.0)
                except (TypeError, ValueError):
                    continue
                if not coin or szi == 0.0:
                    continue
                side = "LONG" if szi > 0.0 else "SHORT"
                try:
                    notional = abs(float(pos.get("positionValue") or 0.0))
                    entry_px = float(pos.get("entryPx") or 0.0)
                    upnl = float(pos.get("unrealizedPnl") or 0.0)
                except (TypeError, ValueError):
                    continue
                liq_raw = pos.get("liquidationPx")
                try:
                    liq_px = float(liq_raw) if liq_raw not in (None, "") else 0.0
                except (TypeError, ValueError):
                    liq_px = 0.0
                lev_dict = pos.get("leverage") if isinstance(pos.get("leverage"), dict) else {}
                try:
                    lev_val = int(float(lev_dict.get("value") or 0))
                except (TypeError, ValueError):
                    lev_val = 0
                lev_type = str(lev_dict.get("type") or "").lower()

                curr_positions[coin] = {
                    "side": side,
                    "notional": round(notional, 2),
                    "entry_px": entry_px,
                    "upnl": round(upnl, 2),
                    "liq_px": liq_px,
                    "lev": lev_val,
                    "lev_type": lev_type,
                    "ts": now,
                }
                if notional >= HL_BIAS_MIN_POS_USD:
                    b = new_bias.setdefault(coin, {"long_n": 0, "long_usd": 0.0, "short_n": 0, "short_usd": 0.0})
                    if side == "LONG":
                        b["long_n"] += 1
                        b["long_usd"] = round(b["long_usd"] + notional, 2)
                    else:
                        b["short_n"] += 1
                        b["short_usd"] = round(b["short_usd"] + notional, 2)

            parsed_whales.append((whale, margin_av, curr_positions))
            curr_pos_by_addr[addr] = curr_positions

        if new_bias != self.hl_coin_bias:
            self.hl_coin_bias = new_bias
            self._dirty = True

        # Refresh mark prices every ~40s for accurate LIQ MAGNET proximity checks (native + HIP-3 stocks)
        now_m_mids = time.monotonic()
        if not self._hl_mark_prices or (now_m_mids - self._hl_mids_ts) >= 40.0:
            try:
                mr = await client.post(HL_INFO_URL, json={"type": "allMids"}, timeout=6.0)
                if mr.status_code == 200 and isinstance(mr.json(), dict):
                    for ck, cv in mr.json().items():
                        try:
                            fv = float(cv)
                            if fv > 0.0:
                                self._hl_mark_prices[hl_api_coin(ck)] = fv
                        except (TypeError, ValueError):
                            continue
                    self._hl_mids_ts = now_m_mids
            except Exception:
                pass
            for h_dex in HL_HIP3_DEXS:
                try:
                    mrh = await client.post(HL_INFO_URL, json={"type": "allMids", "dex": h_dex}, timeout=6.0)
                    if mrh.status_code == 200 and isinstance(mrh.json(), dict):
                        for ck, cv in mrh.json().items():
                            if ":" not in str(ck):
                                continue
                            try:
                                fv = float(cv)
                                if fv > 0.0:
                                    self._hl_mark_prices[hl_api_coin(ck)] = fv
                            except (TypeError, ValueError):
                                continue
                except Exception:
                    continue
        if self._hl_mark_prices:
            self._emit_paper_event({"type": "hl_ticks", "mark_prices": dict(self._hl_mark_prices)})

        alerts_sent = 0
        hip3_whale_alerts = 0
        for whale_idx, (whale, margin_av, curr_positions) in enumerate(parsed_whales, 1):
            addr = whale["addr"]
            if addr not in self.hl_whale_positions:
                self.hl_whale_positions[addr] = curr_positions
                self._dirty = True
                continue

            prev_positions = self.hl_whale_positions.get(addr) or {}
            # Guard against stale snapshots loaded from Git after worker restarts (>20m old):
            # silently re-baseline instead of firing hours-old WHALE CLOSED / OPENED alerts.
            max_prev_ts = max(
                (float(p.get("ts") or 0.0) for p in prev_positions.values() if isinstance(p, dict)),
                default=0.0,
            )
            if prev_positions and max_prev_ts > 0.0 and (now - max_prev_ts) > 1200.0:
                self.hl_whale_positions[addr] = curr_positions
                self._dirty = True
                continue

            raw_w_name = str(whale.get("name") or "").strip()
            whale_label = f"#{whale_idx} {raw_w_name}" if raw_w_name else f"#{whale_idx} {_short_addr(addr)}"
            safe_whale = html.escape(whale_label)
            scan_url = f"https://hypurrscan.io/address/{quote(addr, safe='')}#perps"
            lb_av = float(whale.get("account_value") or 0.0)
            total_eq = max(margin_av, lb_av)
            if margin_av >= 100.0 and total_eq > margin_av * 1.5:
                eq_tag = f" · <b>Perp:</b> {_fmt_usd(margin_av)} (<b>Acct:</b> {_fmt_usd(total_eq)})"
            elif total_eq >= 100.0:
                eq_tag = f" · <b>Acct:</b> {_fmt_usd(total_eq)}"
            else:
                eq_tag = ""

            # 0. ULTRA-RISKY WHALE NEAR LIQ: >= $5M on BTC/ETH or >= $1M on alts, strictly <= 3.0% away, 24h cooldown
            for coin, cur in curr_positions.items():
                if alerts_sent >= 3:
                    break
                ntl_lm = float(cur.get("notional") or 0.0)
                liq_lm = float(cur.get("liq_px") or 0.0)
                mk_lm = float(self._hl_mark_prices.get(coin) or 0.0)
                min_lm_usd = HL_LIQ_MAGNET_MAJOR_MIN_USD if coin in ("BTC", "ETH") else HL_LIQ_MAGNET_MIN_USD
                if ntl_lm < min_lm_usd or liq_lm <= 0.0 or mk_lm <= 0.0:
                    continue
                side_lm = str(cur.get("side") or "").upper()
                if side_lm == "LONG":
                    if not (0.0 < liq_lm < mk_lm):
                        continue
                    dist_frac = (mk_lm - liq_lm) / mk_lm
                elif side_lm == "SHORT":
                    if liq_lm <= mk_lm:
                        continue
                    dist_frac = (liq_lm - mk_lm) / mk_lm
                else:
                    continue
                if dist_frac > HL_LIQ_MAGNET_PCT:
                    continue
                lm_cd = f"hl_lm:{addr}:{coin}"
                if self._on_cooldown(lm_cd, HL_LIQ_MAGNET_COOLDOWN_SEC, now):
                    continue
                topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                if not topic_ok:
                    continue
                self.cooldowns[lm_cd] = now
                self._dirty = True
                abs_dist_pct = abs(((liq_lm - mk_lm) / mk_lm) * 100.0)
                dist_sgn = "-" if side_lm == "LONG" else "+"
                mk_s, liq_s = _fmt_price_pair(mk_lm, liq_lm)
                ent_lm = float(cur.get("entry_px") or 0.0)
                ent_s = f" · Entry {_fmt_price(ent_lm)}" if ent_lm > 0.0 else ""
                m_pnl_lm = float(whale.get("month_pnl") or 0.0)
                pnl_lm_s = f" · 30d +{_fmt_usd(m_pnl_lm)}" if m_pnl_lm >= 1_000.0 else ""
                disp_coin_lm, hl_badge_lm = hl_coin_display(coin)
                safe_coin_lm = html.escape(disp_coin_lm)
                trade_url_lm = hl_trade_url(coin)
                bias_lm = self._format_hl_bias_line(coin)
                orders_lm = await _fetch_hl_whale_orders(client, addr, coin, side_lm, ent_lm or mk_lm)
                orders_lm_line = _format_hl_orders_line(orders_lm, ent_lm or mk_lm, side_lm)
                hd_addr_q = quote(addr, safe="")
                bq_lm = [
                    f"<b>Liq</b> <code>{liq_s}</code> (<code>{dist_sgn}{abs_dist_pct:.1f}%</code> from <code>{mk_s}</code>)",
                    f"<b>Pos</b> <code>{_fmt_usd(ntl_lm)}</code> {side_lm}{ent_s}",
                    f'↳ <a href="{scan_url}"><b>{safe_whale}</b></a> (<a href="https://hyperdash.info/trader/{hd_addr_q}">HD</a>){pnl_lm_s}{eq_tag}',
                ]
                if orders_lm_line:
                    bq_lm.append(orders_lm_line)
                lm_txt = (
                    f"⚠️ <b>${safe_coin_lm} {side_lm}</b> · <code>{hl_badge_lm}</code> · <b>WHALE NEAR LIQ</b>\n"
                    "<blockquote>" + "\n".join(bq_lm) + "</blockquote>"
                )
                kb_lm = {
                    "inline_keyboard": [
                        [
                            {"text": f"HL · {disp_coin_lm}", "url": trade_url_lm},
                            {"text": "🔄 Live PnL", "callback_data": _build_hl_live_pnl_cb(addr, coin)},
                        ]
                    ]
                }
                await send_fn(client, cfg, HL_TOPIC_SLOT, lm_txt, reply_markup=kb_lm)
                alerts_sent += 1

            # 1. Detect NEW / FLIP / ADD positions
            for coin, cur in curr_positions.items():
                is_hip3_c = bool(hl_coin_dex(coin))
                min_pos_u = HL_HIP3_WHALE_MIN_USD if is_hip3_c else HL_POS_MIN_USD
                pos_cd_ttl = HL_HIP3_POS_COOLDOWN_SEC if is_hip3_c else HL_POS_COOLDOWN_SEC
                coin_solo_ttl = HL_HIP3_POS_COOLDOWN_SEC if is_hip3_c else (3 * 3600.0)
                notional = float(cur["notional"])
                if notional < min_pos_u:
                    continue
                side = cur["side"]
                prev = prev_positions.get(coin)
                action_tag = ""
                if prev is None:
                    action_tag = "NEW"
                elif prev.get("side") != side:
                    action_tag = "FLIP"
                else:
                    prev_ntl = float(prev.get("notional") or 0.0)
                    if prev_ntl > 0 and notional >= prev_ntl * 1.5 and (notional - prev_ntl) >= min_pos_u:
                        action_tag = "ADD"

                if not action_tag:
                    continue

                # Apply major-coin size/equity filter BEFORE recording into hl_recent_opens
                is_major = coin in HL_MAJOR_COINS
                if is_major and (
                    notional < HL_MAJOR_POS_MIN_USD
                    or (margin_av > 0.0 and notional < margin_av * HL_MAJOR_PCT_ACCT_MIN and notional < HL_MAJOR_ABS_OVERRIDE_USD)
                ):
                    continue

                conf_key = f"{coin}:{side}"
                entries = [
                    e for e in (self.hl_recent_opens.get(conf_key) or [])
                    if (now - float(e.get("ts") or 0.0)) <= HL_CONFLUENCE_WINDOW_SEC and e.get("addr") != addr
                ]
                entries.append(
                    {
                        "addr": addr,
                        "name": whale_label,
                        "notional": notional,
                        "entry_px": cur["entry_px"],
                        "lev": cur["lev"],
                        "ts": now,
                    }
                )
                self.hl_recent_opens[conf_key] = entries
                self._dirty = True

                if alerts_sent >= 3 or (is_hip3_c and hip3_whale_alerts >= 1):
                    continue

                topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                if not topic_ok:
                    continue

                disp_coin, hl_badge = hl_coin_display(coin)
                safe_coin = html.escape(disp_coin)
                trade_url = hl_trade_url(coin)
                bias_line = self._format_hl_bias_line(coin, exclude_side=side, exclude_ntl=notional)
                kb = {
                    "inline_keyboard": [
                        [
                            {"text": f"HL · {disp_coin}", "url": trade_url},
                            {"text": "🔄 Live PnL", "callback_data": _build_hl_live_pnl_cb(addr, coin)},
                        ]
                    ]
                }

                # High-conviction WHALE FLIP / SYNC WHALE FLIP (takes priority over generic WHALE CLUSTER & hl_wg solo cooldown!)
                is_big_flip = bool(
                    action_tag == "FLIP"
                    and prev is not None
                    and notional >= 500_000.0
                    and (margin_av <= 0.0 or notional >= margin_av * 0.15 or notional >= 1_500_000.0)
                )
                if is_big_flip:
                    prev_side = str(prev.get("side") or ("SHORT" if side == "LONG" else "LONG")).upper()
                    fl_rows = [
                        e for e in (self.hl_recent_flips.get(conf_key) or [])
                        if (now - float(e.get("ts") or 0.0)) <= HL_FLIP_WINDOW_SEC and e.get("addr") != addr
                    ]
                    fl_rows.append(
                        {
                            "addr": addr,
                            "name": whale_label,
                            "prev_side": prev_side,
                            "notional": round(notional, 2),
                            "entry_px": float(cur.get("entry_px") or 0.0),
                            "ts": now,
                        }
                    )
                    self.hl_recent_flips[conf_key] = fl_rows[-10:]
                    self._dirty = True
                    side_icon = "🟢" if side == "LONG" else "🔴"
                    if len(fl_rows) >= 2 and not self._on_cooldown(f"hl_sflip:{conf_key}", HL_FLIP_WINDOW_SEC, now):
                        self.cooldowns[f"hl_sflip:{conf_key}"] = now
                        self.cooldowns[f"hl_flip:{addr}:{coin}"] = now
                        tot_fl = sum(float(e.get("notional") or 0.0) for e in fl_rows)
                        fl_lines = "\n".join(
                            f"• <b>{html.escape(str(e['name']))}</b>: <code>{_fmt_usd(float(e['notional']))}</code> @ <code>{_fmt_price(float(e['entry_px']))}</code>"
                            for e in fl_rows[-4:]
                        )
                        sf_txt = (
                            f"🔥 <b>${safe_coin} {side_icon} {side}</b> · <code>{hl_badge}</code> · <b>SYNC WHALE FLIP</b>\n"
                            "<blockquote>"
                            f"<b>4h</b> <code>{len(fl_rows)} whales</code> · <b>Total</b> <code>{_fmt_usd(tot_fl)}</code>\n"
                            f"{fl_lines}"
                            "</blockquote>"
                        )
                        sf_png = None
                        try:
                            sf_candles, sf_tf = await self._fetch_hl_candles_adaptive(client, coin, badge="SYNC WHALE FLIP", notional_usd=tot_fl)
                            if sf_candles:
                                sf_mag = compute_hl_liq_magnet_zone(self.hl_whale_positions, coin, float(self._hl_mark_prices.get(coin) or sf_candles[-1][4]))
                                sf_png = await asyncio.to_thread(
                                    render_hl_perp_card_png, coin, side, sf_candles,
                                    entry_px=float(cur.get("entry_px") or sf_candles[-1][4]),
                                    cur_px=float(self._hl_mark_prices.get(coin) or sf_candles[-1][4]),
                                    notional_usd=tot_fl, leverage=int(cur.get("lev") or 1),
                                    badge="SYNC WHALE FLIP",
                                    liq_magnet_px=(float(sf_mag["liq_px"]) if sf_mag else 0.0),
                                    tf_label=sf_tf,
                                )
                        except Exception:
                            sf_png = None
                        sf_targets = await _send_macro_card(send_fn, client, cfg, HL_TOPIC_SLOT, sf_txt, reply_markup=kb, photo_bytes=sf_png)
                        self._record_hl_tracked_alert(
                            addr=addr, whale_name=whale_label, coin=coin, side=side,
                            entry_px=float(cur.get("entry_px") or 0.0), notional=notional,
                            lev=int(cur.get("lev") or 1), targets=sf_targets, now=now,
                            setup="whale_flip",
                        )
                        alerts_sent += 1
                        if is_hip3_c:
                            hip3_whale_alerts += 1
                        continue
                    if not self._on_cooldown(f"hl_flip:{addr}:{coin}", HL_FLIP_WINDOW_SEC, now):
                        self.cooldowns[f"hl_flip:{addr}:{coin}"] = now
                        ent_fl = float(cur.get("entry_px") or 0.0)
                        liq_fl = float(cur.get("liq_px") or 0.0)
                        liq_s_fl = f"<code>{_fmt_price(liq_fl)}</code>" if liq_fl > 0.0 else "far"
                        roi_fl = float(whale.get("month_roi") or 0.0) * 100.0
                        hd_addr_q_fl = quote(addr, safe="")
                        fl_txt = (
                            f"🔄 <b>${safe_coin} {prev_side}→{side}</b> · <code>{hl_badge}</code> · <b>WHALE FLIP</b>\n"
                            "<blockquote>"
                            f"<b>Size</b> <code>{_fmt_usd(notional)}</code> · <b>Entry</b> <code>{_fmt_price(ent_fl)}</code> · <b>Liq</b> {liq_s_fl}\n"
                            f'↳ <a href="{scan_url}"><b>{safe_whale}</b></a> (<a href="https://hyperdash.info/trader/{hd_addr_q_fl}">HD</a>) · 30d <code>+{_fmt_usd(float(whale.get("month_pnl") or 0.0))}</code> ({roi_fl:+.0f}%){eq_tag}'
                            "</blockquote>"
                        )
                        fl_png = None
                        try:
                            fl_candles, fl_tf = await self._fetch_hl_candles_adaptive(client, coin, badge="WHALE FLIP", notional_usd=notional)
                            if fl_candles:
                                fl_mag = compute_hl_liq_magnet_zone(self.hl_whale_positions, coin, float(self._hl_mark_prices.get(coin) or fl_candles[-1][4]))
                                fl_png = await asyncio.to_thread(
                                    render_hl_perp_card_png, coin, side, fl_candles,
                                    entry_px=ent_fl,
                                    cur_px=float(self._hl_mark_prices.get(coin) or fl_candles[-1][4]),
                                    liq_px=liq_fl, notional_usd=notional,
                                    leverage=int(cur.get("lev") or 1),
                                    equity_pct=float((notional / max(total_acct_eq, 1.0)) * 100.0) if total_acct_eq > 0.0 else 0.0,
                                    badge="WHALE FLIP",
                                    liq_magnet_px=(float(fl_mag["liq_px"]) if fl_mag else 0.0),
                                    tf_label=fl_tf,
                                )
                        except Exception:
                            fl_png = None
                        fl_targets = await _send_macro_card(send_fn, client, cfg, HL_TOPIC_SLOT, fl_txt, reply_markup=kb, photo_bytes=fl_png)
                        self._record_hl_tracked_alert(
                            addr=addr, whale_name=whale_label, coin=coin, side=side,
                            entry_px=ent_fl, notional=notional,
                            lev=int(cur.get("lev") or 1), targets=fl_targets, now=now,
                            setup="whale_flip",
                        )
                        alerts_sent += 1
                        if is_hip3_c:
                            hip3_whale_alerts += 1
                        continue

                if len(entries) >= 2 and not self._on_cooldown(f"hl_conf:{conf_key}", pos_cd_ttl, now):
                    self.cooldowns[f"hl_conf:{conf_key}"] = now
                    total_ntl = sum(float(e.get("notional") or 0.0) for e in entries)
                    side_icon = "🟢" if side == "LONG" else "🔴"
                    whale_lines = "\n".join(
                        f"• <b>{html.escape(str(e['name']))}</b>: <code>{_fmt_usd(float(e['notional']))}</code> @ <code>{_fmt_price(float(e['entry_px']))}</code>"
                        for e in entries[-4:]
                    )
                    w_lbl = "whale" if len(entries) == 1 else "whales"
                    body_lines = [
                        f"<b>2h</b> <code>{len(entries)} {w_lbl}</code> · <b>Total</b> <code>{_fmt_usd(total_ntl)}</code>",
                        whale_lines,
                    ]
                    text = (
                        f"🔥 <b>${safe_coin} {side_icon} {side}</b> · <code>{hl_badge}</code> · <b>WHALE CLUSTER</b>\n"
                        "<blockquote>" + "\n".join(body_lines) + "</blockquote>"
                    )
                    cl_png = None
                    try:
                        cl_candles, cl_tf = await self._fetch_hl_candles_adaptive(client, coin, badge="WHALE CLUSTER", notional_usd=total_ntl)
                        if cl_candles:
                            cl_mag = compute_hl_liq_magnet_zone(self.hl_whale_positions, coin, float(self._hl_mark_prices.get(coin) or cl_candles[-1][4]))
                            cl_png = await asyncio.to_thread(
                                render_hl_perp_card_png, coin, side, cl_candles,
                                entry_px=float(cur.get("entry_px") or cl_candles[-1][4]),
                                cur_px=float(self._hl_mark_prices.get(coin) or cl_candles[-1][4]),
                                notional_usd=total_ntl, leverage=int(cur.get("lev") or 1),
                                badge="WHALE CLUSTER",
                                liq_magnet_px=(float(cl_mag["liq_px"]) if cl_mag else 0.0),
                                tf_label=cl_tf,
                            )
                    except Exception:
                        cl_png = None
                    cl_targets = await _send_macro_card(send_fn, client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb, photo_bytes=cl_png)
                    self._record_hl_tracked_alert(
                        addr=addr,
                        whale_name=whale_label,
                        coin=coin,
                        side=side,
                        entry_px=float(cur.get("entry_px") or 0.0),
                        notional=notional,
                        lev=int(cur.get("lev") or 1),
                        targets=cl_targets,
                        now=now,
                        setup="whale_cluster",
                    )
                    alerts_sent += 1
                    if is_hip3_c:
                        hip3_whale_alerts += 1
                    continue

                # v10: For solo $150K-$250K positions require >=10% account conviction
                if notional < 250_000.0 and not (margin_av > 0.0 and notional >= margin_av * 0.10):
                    continue

                # Анти-спам: кулдаун на пару (кит, монета) + пер-коин соло дедуп (кластеры/синхро-флипы обходят)
                whale_coin_cd = f"hl_wc:{addr}:{coin}"
                whale_global_cd = f"hl_wg:{addr}"
                coin_solo_cd = f"hl_coin_solo:{coin}:{side}"
                if self._on_cooldown(whale_coin_cd, HL_WHALE_COIN_COOLDOWN_SEC, now):
                    continue
                if self._on_cooldown(whale_global_cd, HL_WHALE_GLOBAL_COOLDOWN_SEC, now):
                    continue
                if self._on_cooldown(coin_solo_cd, coin_solo_ttl, now):
                    continue
                pos_cd_key = f"hl_pos:{addr}:{coin}:{side}"
                if self._on_cooldown(pos_cd_key, pos_cd_ttl, now):
                    continue
                self.cooldowns[pos_cd_key] = now
                self.cooldowns[whale_coin_cd] = now
                self.cooldowns[whale_global_cd] = now
                self.cooldowns[coin_solo_cd] = now

                side_icon = "🟢" if side == "LONG" else "🔴"
                if action_tag == "ADD":
                    short_act = "WHALE ADD"
                elif action_tag == "FLIP":
                    short_act = "WHALE FLIP"
                else:
                    short_act = "WHALE OPEN"

                eff_lev = (notional / margin_av) if margin_av > 0.0 else 0.0
                margin_used = notional / max(float(cur["lev"] or 1), 1.0)
                margin_share_pct = min(100.0, (margin_used / max(margin_av, 1.0)) * 100.0) if margin_av > 0.0 else 0.0
                lev_bits: list[str] = []
                if cur["lev"] > 0:
                    lt = f" {html.escape(cur['lev_type'])}" if cur["lev_type"] else ""
                    lev_bits.append(f"<code>{cur['lev']}x{lt}</code>")
                if margin_share_pct >= 10.0:
                    lev_bits.append(f"<code>~{margin_share_pct:.0f}% eq</code>")
                elif eff_lev >= 0.5:
                    lev_bits.append(f"<code>eff {eff_lev:.1f}x</code>")
                lev_str = f" · {' · '.join(lev_bits)}" if lev_bits else ""

                liq_px_v = float(cur["liq_px"] or 0.0)
                ent_px_v = float(cur["entry_px"] or 0.0)
                if liq_px_v > 0.0 and ent_px_v > 0.0:
                    liq_dist = ((liq_px_v - ent_px_v) / ent_px_v) * 100.0
                    liq_str = f"<code>{_fmt_price(liq_px_v)}</code> ({liq_dist:+.0f}%)"
                elif liq_px_v > 0.0:
                    liq_str = f"<code>{_fmt_price(liq_px_v)}</code>"
                else:
                    liq_str = "far"
                roi_pct = float(whale.get("month_roi") or 0.0) * 100.0

                conv = _classify_hl_portfolio_conviction(curr_positions, coin, side)
                orders_info = await _fetch_hl_whale_orders(client, addr, coin, side, ent_px_v)
                orders_line = _format_hl_orders_line(orders_info, ent_px_v, side)
                tier_tag = " · 🔥 Hot 7d" if whale.get("tier") == "hot_7d" else ""

                hd_addr_q_op = quote(addr, safe="")
                bq_lines = [
                    f"<b>Size</b> <code>{_fmt_usd(notional)}</code>{lev_str}",
                    f"<b>Entry</b> <code>{_fmt_price(ent_px_v)}</code> · <b>Liq</b> {liq_str}",
                    f'↳ <a href="{scan_url}"><b>{safe_whale}</b></a> (<a href="https://hyperdash.info/trader/{hd_addr_q_op}">HD</a>) · 30d <code>+{_fmt_usd(float(whale.get("month_pnl") or 0.0))}</code> ({roi_pct:+.0f}%){eq_tag}{tier_tag}',
                ]
                extra_bits_hl: list[str] = []
                if orders_line:
                    extra_bits_hl.append(orders_line)
                if action_tag == "ADD":
                    upnl_v = float(cur.get("upnl") or 0.0)
                    if abs(upnl_v) >= 5_000.0:
                        u_sign = "+" if upnl_v > 0 else ""
                        extra_bits_hl.append(f"<b>uPnL</b> <code>{u_sign}{_fmt_usd(upnl_v)}</code>")
                if conv.get("kind") == "pair_hedge":
                    extra_bits_hl.append(f"⚠️ Pair hedge vs {html.escape(str(conv['counter_side']))} ${html.escape(str(conv['counter_coin']))}")
                elif conv.get("kind") == "hedge":
                    extra_bits_hl.append(f"⚠️ Hedge ({'SHORT' if side == 'LONG' else 'LONG'} book)")
                if extra_bits_hl:
                    bq_lines.append(" · ".join(extra_bits_hl))
                if bias_line:
                    bq_lines.append(bias_line)
                hl_mk_now = float(self._hl_mark_prices.get(coin) or ent_px_v)
                hl_mag = compute_hl_liq_magnet_zone(self.hl_whale_positions, coin, hl_mk_now)
                if hl_mag:
                    bq_lines.append(
                        f"🧲 <b>Liq Magnet</b> <code>{_fmt_price(hl_mag['liq_px'])}</code> "
                        f"({hl_mag['dist_pct']:+.1f}% · {hl_mag['count']}w {_fmt_usd(hl_mag['notional_usd'])})"
                    )

                text = (
                    f"{side_icon} <b>${safe_coin} {side}</b> · <code>{hl_badge}</code> · <b>{short_act}</b>\n"
                    "<blockquote>" + "\n".join(bq_lines) + "</blockquote>"
                )
                hl_png = None
                try:
                    hl_candles, hl_tf = await self._fetch_hl_candles_adaptive(client, coin, badge=short_act, notional_usd=notional)
                    if hl_candles:
                        bias_plain = re.sub(r"<[^>]+>", "", bias_line).strip() if bias_line else ""
                        hl_png = await asyncio.to_thread(
                            render_hl_perp_card_png, coin, side, hl_candles,
                            entry_px=ent_px_v,
                            cur_px=float(self._hl_mark_prices.get(coin) or hl_candles[-1][4]),
                            liq_px=liq_px_v,
                            tp_px=float((orders_info or {}).get("tp_px") or 0.0),
                            sl_px=float((orders_info or {}).get("sl_px") or 0.0),
                            notional_usd=notional,
                            leverage=int(cur.get("lev") or 1),
                            equity_pct=margin_share_pct,
                            badge=short_act,
                            bias_text=bias_plain,
                            liq_magnet_px=(float(hl_mag["liq_px"]) if hl_mag else 0.0),
                            tf_label=hl_tf,
                        )
                except Exception:
                    hl_png = None
                sent_targets = await _send_macro_card(send_fn, client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb, photo_bytes=hl_png)
                if action_tag in ("NEW", "FLIP"):
                    self._record_hl_tracked_alert(
                        addr=addr,
                        whale_name=whale_label,
                        coin=coin,
                        side=side,
                        entry_px=ent_px_v,
                        notional=notional,
                        lev=int(cur.get("lev") or 1),
                        targets=sent_targets,
                        now=now,
                        setup="whale_open",
                    )
                elif action_tag == "ADD":
                    if f"{addr}:{coin}" in self.hl_tracked_alerts:
                        self.hl_tracked_alerts[f"{addr}:{coin}"]["notional"] = round(notional, 2)
                        self.hl_tracked_alerts[f"{addr}:{coin}"]["entry_px"] = ent_px_v
                    else:
                        self._record_hl_tracked_alert(
                            addr=addr, whale_name=whale_label, coin=coin, side=side,
                            entry_px=ent_px_v, notional=notional,
                            lev=int(cur.get("lev") or 1), targets=sent_targets, now=now,
                            setup="whale_add",
                        )
                    self._dirty = True
                alerts_sent += 1
                if is_hip3_c:
                    hip3_whale_alerts += 1

            # 1b. Silent Profit Milestones (+35% / +75% ROE or +5% / +10% move) on tracked open alerts
            for coin, cur in curr_positions.items():
                if alerts_sent >= 3:
                    break
                tk = f"{addr}:{coin}"
                tr = self.hl_tracked_alerts.get(tk)
                if not isinstance(tr, dict) or int(tr.get("msg_id") or 0) <= 0:
                    continue
                if str(tr.get("side") or "").upper() != str(cur.get("side") or "").upper():
                    continue
                ntl_m = float(cur.get("notional") or 0.0)
                if ntl_m <= 0.0:
                    continue
                upnl_m = float(cur.get("upnl") or 0.0)
                lev_m = max(1.0, float(cur.get("lev") or tr.get("lev") or 1.0))
                roe_m = (upnl_m / max(ntl_m / lev_m, 1.0)) * 100.0
                ent_m = float(tr.get("entry_px") or cur.get("entry_px") or 0.0)
                mk_m = float(self._hl_mark_prices.get(coin) or 0.0)
                is_l = str(cur.get("side") or "").upper() == "LONG"
                px_pct_m = (((mk_m - ent_m) / ent_m) * 100.0 * (1.0 if is_l else -1.0)) if (mk_m > 0.0 and ent_m > 0.0) else 0.0
                ms_sent = tr.setdefault("milestones_sent", [])
                hit_lvl = 0
                if (roe_m >= 75.0 or px_pct_m >= 10.0) and 75 not in ms_sent:
                    hit_lvl = 75
                    ms_sent.extend([x for x in (35, 75) if x not in ms_sent])
                elif (roe_m >= 35.0 or px_pct_m >= 5.0) and 35 not in ms_sent:
                    hit_lvl = 35
                    ms_sent.append(35)
                if hit_lvl:
                    topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                    if topic_ok:
                        self._dirty = True
                        ms_icon = "🚀" if hit_lvl >= 75 else "📈"
                        ep_ms, mk_ms = _fmt_price_pair(ent_m, mk_m) if mk_m > 0.0 else (_fmt_price(ent_m), "—")
                        upnl_sgn = "+" if upnl_m >= 0 else ""
                        disp_ms, _b_ms = hl_coin_display(coin)
                        ms_txt = (
                            f"{ms_icon} <b>HL MILESTONE · {roe_m:+.0f}% ROE</b> · {cur['side']} <b>${html.escape(disp_ms)}</b> · "
                            f"<code>{ep_ms} → {mk_ms}</code> ({px_pct_m:+.1f}%) · uPnL <code>{upnl_sgn}{_fmt_usd(upnl_m)}</code>"
                        )
                        await send_fn(
                            client,
                            cfg,
                            HL_TOPIC_SLOT,
                            ms_txt,
                            reply_to_message_id=int(tr["msg_id"]),
                            disable_notification=True,
                        )
                        alerts_sent += 1

            # 2. Detect Exits / TP / SL / Liquidations on positions >= $250K
            for coin, prev in prev_positions.items():
                if alerts_sent >= 3:
                    break
                prev_ntl = float(prev.get("notional") or 0.0)
                if prev_ntl < HL_CLOSE_MIN_PREV_USD:
                    continue
                prev_side = str(prev.get("side") or "")
                cur = curr_positions.get(coin)
                is_closed = cur is None
                is_heavy_reduce = (
                    cur is not None
                    and str(cur.get("side") or "") == prev_side
                    and float(cur.get("notional") or 0.0) <= prev_ntl * HL_CLOSE_REMAIN_RATIO
                )
                if not (is_closed or is_heavy_reduce):
                    continue

                close_cd_key = f"hl_close:{addr}:{coin}"
                if self._on_cooldown(close_cd_key, HL_POS_COOLDOWN_SEC, now):
                    continue

                topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                if not topic_ok:
                    continue

                rem_ntl = 0.0 if cur is None else float(cur.get("notional") or 0.0)
                closed_usd = max(0.0, prev_ntl - rem_ntl)
                realized_pnl, exit_px, is_liq = await _fetch_hl_close_pnl(client, addr, coin, now)

                # Anti-scalp filter (skip only when we actually have fill/PnL data; API glitch falls through to WHALE CLOSED)
                if not is_liq and (exit_px > 0.0 or realized_pnl != 0.0):
                    pnl_pct_move = (abs(realized_pnl) / max(closed_usd, 1.0)) if realized_pnl != 0.0 else 0.0
                    if abs(realized_pnl) < HL_EXIT_MIN_PNL_USD and pnl_pct_move < HL_EXIT_MIN_PCT:
                        continue
                whale_coin_cd = f"hl_wc:{addr}:{coin}"
                whale_global_cd = f"hl_wg:{addr}"
                if not is_liq and (
                    self._on_cooldown(whale_coin_cd, HL_WHALE_COIN_COOLDOWN_SEC, now)
                    or self._on_cooldown(whale_global_cd, HL_WHALE_GLOBAL_COOLDOWN_SEC, now)
                ):
                    continue
                self.cooldowns[close_cd_key] = now
                self.cooldowns[whale_coin_cd] = now
                if not is_liq:
                    self.cooldowns[whale_global_cd] = now
                self._dirty = True

                disp_coin_ex, hl_badge_ex = hl_coin_display(coin)
                safe_coin = html.escape(disp_coin_ex)
                trade_url = hl_trade_url(coin)
                if is_liq:
                    hdr = f"💀 <b>${safe_coin} {prev_side}</b> · <code>{hl_badge_ex}</code> · <b>WHALE LIQUIDATED</b>"
                    essence = "Forced liquidation — sharp liquidity sweep."
                elif realized_pnl > 0.0:
                    hdr = f"💰 <b>${safe_coin} {prev_side}</b> · <code>{hl_badge_ex}</code> · <b>WHALE TOOK PROFIT</b>"
                    essence = "Trader locked in gains — potential pause or pullback."
                elif realized_pnl < 0.0:
                    hdr = f"✂️ <b>${safe_coin} {prev_side}</b> · <code>{hl_badge_ex}</code> · <b>WHALE CUT LOSS</b>"
                    essence = "Trader cut the losing trade and exited."
                else:
                    hdr = f"🏁 <b>${safe_coin} {prev_side}</b> · <code>{hl_badge_ex}</code> · <b>WHALE CLOSED</b>"
                    essence = "Large position closed fully or nearly fully."

                rem_label = "closed all" if rem_ntl < 1_000.0 else f"rem. {_fmt_usd(rem_ntl)}"
                entry_px = float(prev.get("entry_px") or 0.0)
                mark_px_ex = float(self._hl_mark_prices.get(coin) or 0.0)
                if exit_px > 0.0:
                    ep_s, ex_s = _fmt_price_pair(entry_px, exit_px)
                    px_line = f"<b>Entry → Exit</b> <code>{ep_s} → {ex_s}</code>"
                elif entry_px > 0.0 and mark_px_ex > 0.0:
                    ep_s, mk_s = _fmt_price_pair(entry_px, mark_px_ex)
                    mv_pct = ((mark_px_ex - entry_px) / entry_px) * 100.0 * (1.0 if prev_side == "LONG" else -1.0)
                    px_line = f"<b>Entry → Mark</b> <code>{ep_s} → {mk_s}</code> ({mv_pct:+.1f}%)"
                else:
                    px_line = f"<b>Entry</b> <code>{_fmt_price(entry_px)}</code>"
                bq_lines = [
                    f"<b>Closed</b> <code>{_fmt_usd(closed_usd)}</code> ({rem_label})",
                    px_line,
                ]
                tracked_exit = self.hl_tracked_alerts.pop(f"{addr}:{coin}", None)
                if tracked_exit is not None:
                    self.hl_closed_keys[f"{addr}:{coin}"] = round(now, 1)
                reply_mid = int(tracked_exit["msg_id"]) if (isinstance(tracked_exit, dict) and int(tracked_exit.get("msg_id") or 0) > 0) else None
                lev_ex = max(1.0, float(prev.get("lev") or (tracked_exit or {}).get("lev") or 1.0))
                roe_ex = (realized_pnl / max(closed_usd / lev_ex, 1.0)) * 100.0 if realized_pnl != 0.0 else 0.0

                if realized_pnl != 0.0:
                    pnl_sign = "+" if realized_pnl > 0 else ""
                    bq_lines.append(f"<b>Result</b> <code>{pnl_sign}{_fmt_usd(realized_pnl)}</code> ({roe_ex:+.0f}% ROE)")
                bq_lines.append(f'↳ <a href="{scan_url}"><b>{safe_whale}</b></a>{eq_tag}')

                if realized_pnl != 0.0 or is_liq:
                    self.hl_outcomes.append(
                        {
                            "ts": round(now, 1),
                            "coin": coin,
                            "side": prev_side,
                            "whale_name": whale_label,
                            "pnl_usd": round(realized_pnl, 2),
                            "roe_pct": round(roe_ex, 1),
                            "won": bool(realized_pnl > 0.0 and not is_liq),
                            "is_liq": bool(is_liq),
                        }
                    )
                    if len(self.hl_outcomes) > 300:
                        self.hl_outcomes = self.hl_outcomes[-300:]
                    self._dirty = True

                text = f"{hdr}\n<blockquote>" + "\n".join(bq_lines) + "</blockquote>"
                kb = {"inline_keyboard": [[{"text": f"HL · {disp_coin_ex}", "url": trade_url}]]}
                self._emit_paper_event(
                    {
                        "type": "hl_close",
                        "addr": str(addr or "").lower(),
                        "coin": hl_api_coin(coin),
                        "exit_px": float(exit_px or mark_px_ex or 0.0),
                        "reason": "WHALE_LIQ" if is_liq else "WHALE_CLOSED",
                    }
                )
                await send_fn(
                    client,
                    cfg,
                    HL_TOPIC_SLOT,
                    text,
                    reply_markup=kb,
                    reply_to_message_id=reply_mid,
                    disable_notification=(not is_liq),
                )
                alerts_sent += 1

            if curr_positions != prev_positions:
                self.hl_whale_positions[addr] = curr_positions
                self._dirty = True

        await self._reconcile_hl_tracked_alerts(client, cfg, group_ui, send_fn, fetched_positions=curr_pos_by_addr, now=now)
        self.flush_if_dirty()

    async def _reconcile_hl_tracked_alerts(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
        *,
        fetched_positions: dict[str, dict[str, dict[str, Any]]] | None = None,
        now: float | None = None,
    ) -> int:
        """
        Reconciles EVERY open alert in self.hl_tracked_alerts (including non-Top-40
        FRESH/DORMANT/ARMED insiders and dropped leaderboard whales) directly against
        live Hyperliquid clearinghouseState. NEVER suppressed by hl_wc/hl_wg cooldowns,
        HL_CLOSE_MIN_PREV_USD, anti-scalp PnL filters, or alerts_sent cap!
        """
        if not self.hl_tracked_alerts:
            return 0
        now_ts = float(now if now is not None else time.time())
        pos_map: dict[str, dict[str, dict[str, Any]]] = dict(fetched_positions or {})
        missing_addrs_dex: set[tuple[str, str]] = set()
        for tr in self.hl_tracked_alerts.values():
            if not isinstance(tr, dict) or not tr.get("addr"):
                continue
            w_a = str(tr.get("addr") or "").strip().lower()
            tr_c = hl_api_coin(str(tr.get("coin") or ""))
            tr_dex = hl_coin_dex(tr_c)
            if w_a not in pos_map or (tr_dex and tr_c not in (pos_map.get(w_a) or {})):
                missing_addrs_dex.add((w_a, tr_dex))
        if missing_addrs_dex:
            sem = asyncio.Semaphore(8)

            async def _fetch_extra_state(w_addr: str, dex: str) -> tuple[str, dict[str, dict[str, Any]] | None]:
                async with sem:
                    try:
                        body_ex: dict[str, Any] = {"type": "clearinghouseState", "user": w_addr}
                        if dex:
                            body_ex["dex"] = dex
                        r = await client.post(
                            HL_INFO_URL,
                            json=body_ex,
                            timeout=8.0,
                        )
                        if r.status_code != 200:
                            return w_addr, None
                        data = r.json()
                        if not isinstance(data, dict):
                            return w_addr, None
                        out_p: dict[str, dict[str, Any]] = {}
                        for ap in data.get("assetPositions") or []:
                            pos = (ap or {}).get("position") if isinstance(ap, dict) else None
                            if not isinstance(pos, dict):
                                continue
                            coin_s = hl_api_coin(str(pos.get("coin") or ""))
                            try:
                                szi_v = float(pos.get("szi") or 0.0)
                            except (TypeError, ValueError):
                                continue
                            if not coin_s or szi_v == 0.0:
                                continue
                            ntl_v = abs(float(pos.get("positionValue") or 0.0))
                            ent_v = float(pos.get("entryPx") or 0.0)
                            upnl_v = float(pos.get("unrealizedPnl") or 0.0)
                            lev_v = int(((pos.get("leverage") or {}).get("value")) or 1)
                            out_p[coin_s] = {
                                "side": "LONG" if szi_v > 0 else "SHORT",
                                "notional": round(ntl_v, 2),
                                "entry_px": ent_v,
                                "upnl": round(upnl_v, 2),
                                "lev": max(1, lev_v),
                            }
                        return w_addr, out_p
                    except Exception:
                        return w_addr, None

            extra_res = await asyncio.gather(*(_fetch_extra_state(a, d) for a, d in sorted(missing_addrs_dex)))
            for wa, wp in extra_res:
                if wp is not None:
                    merged_wp = dict(pos_map.get(wa) or {})
                    merged_wp.update(wp)
                    pos_map[wa] = merged_wp

        closed_cnt = 0
        for tk in list(self.hl_tracked_alerts.keys()):
            tr = self.hl_tracked_alerts.get(tk)
            if not isinstance(tr, dict):
                continue
            addr = str(tr.get("addr") or "").strip().lower()
            coin = hl_api_coin(str(tr.get("coin") or ""))
            if not addr or not coin or addr not in pos_map:
                continue
            curr_p = pos_map[addr].get(coin)
            tr_side = str(tr.get("side") or "").upper()
            tr_ntl = float(tr.get("notional") or 0.0)
            tr_entry_px = float(tr.get("entry_px") or 0.0)
            tr_entry_ts = float(tr.get("entry_ts") or 0.0)
            tr_msg_id = int(tr.get("msg_id") or 0)
            whale_label = str(tr.get("whale_name") or _short_addr(addr))
            is_flipped = curr_p is not None and str(curr_p.get("side") or "").upper() != tr_side
            is_closed = curr_p is None
            is_heavy_reduce = (
                curr_p is not None
                and not is_flipped
                and tr_ntl > 0.0
                and float(curr_p.get("notional") or 0.0) <= tr_ntl * HL_CLOSE_REMAIN_RATIO
            )
            if not (is_closed or is_flipped or is_heavy_reduce):
                # Milestones for tracked non-Top-40 wallets (not yet checked by _poll_hl_whales)
                if addr not in self.hl_whale_positions and curr_p is not None and tr_msg_id > 0:
                    ntl_m = float(curr_p.get("notional") or 0.0)
                    upnl_m = float(curr_p.get("upnl") or 0.0)
                    lev_m = max(1.0, float(curr_p.get("lev") or tr.get("lev") or 1.0))
                    roe_m = (upnl_m / max(ntl_m / lev_m, 1.0)) * 100.0 if ntl_m > 0.0 else 0.0
                    mk_m = float(self._hl_mark_prices.get(coin) or 0.0)
                    is_l = tr_side == "LONG"
                    px_pct_m = (((mk_m - tr_entry_px) / tr_entry_px) * 100.0 * (1.0 if is_l else -1.0)) if (mk_m > 0.0 and tr_entry_px > 0.0) else 0.0
                    ms_sent = tr.setdefault("milestones_sent", [])
                    hit_lvl = 0
                    if (roe_m >= 75.0 or px_pct_m >= 10.0) and 75 not in ms_sent:
                        hit_lvl = 75
                        ms_sent.extend([x for x in (35, 75) if x not in ms_sent])
                    elif (roe_m >= 35.0 or px_pct_m >= 5.0) and 35 not in ms_sent:
                        hit_lvl = 35
                        ms_sent.append(35)
                    if hit_lvl:
                        self._dirty = True
                        ms_icon = "🚀" if hit_lvl >= 75 else "📈"
                        ep_ms, mk_ms = _fmt_price_pair(tr_entry_px, mk_m) if mk_m > 0.0 else (_fmt_price(tr_entry_px), "—")
                        upnl_sgn = "+" if upnl_m >= 0 else ""
                        disp_ms_rc, _b_ms_rc = hl_coin_display(coin)
                        ms_txt = (
                            f"{ms_icon} <b>HL MILESTONE · {roe_m:+.0f}% ROE</b> · {tr_side} <b>${html.escape(disp_ms_rc)}</b> · "
                            f"<code>{ep_ms} → {mk_ms}</code> ({px_pct_m:+.1f}%) · uPnL <code>{upnl_sgn}{_fmt_usd(upnl_m)}</code>"
                        )
                        await send_fn(client, cfg, HL_TOPIC_SLOT, ms_txt, reply_to_message_id=tr_msg_id, disable_notification=True)
                continue

            topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
            if not topic_ok:
                continue
            rem_ntl = 0.0 if (is_closed or is_flipped) else float((curr_p or {}).get("notional") or 0.0)
            closed_usd = max(0.0, tr_ntl - rem_ntl)
            realized_pnl, exit_px, is_liq = await _fetch_hl_close_pnl(client, addr, coin, now_ts, since_ts=tr_entry_ts)
            self.hl_tracked_alerts.pop(tk, None)
            self.hl_closed_keys[tk] = round(now_ts, 1)
            self._dirty = True
            disp_coin_rc, hl_badge_rc = hl_coin_display(coin)
            safe_coin = html.escape(disp_coin_rc)
            safe_whale = html.escape(whale_label)
            scan_url = f"https://hypurrscan.io/address/{addr}#perps"
            trade_url = hl_trade_url(coin)
            if is_liq:
                hdr = f"💀 <b>${safe_coin} {tr_side}</b> · <code>{hl_badge_rc}</code> · <b>WHALE LIQUIDATED</b>"
            elif is_flipped:
                new_s = str((curr_p or {}).get("side") or "").upper()
                hdr = f"🔄 <b>${safe_coin} {tr_side} → {new_s}</b> · <code>{hl_badge_rc}</code> · <b>WHALE FLIPPED OUT</b>"
            elif realized_pnl > 0.0:
                hdr = f"💰 <b>${safe_coin} {tr_side}</b> · <code>{hl_badge_rc}</code> · <b>WHALE TOOK PROFIT</b>"
            elif realized_pnl < 0.0:
                hdr = f"✂️ <b>${safe_coin} {tr_side}</b> · <code>{hl_badge_rc}</code> · <b>WHALE CUT LOSS</b>"
            else:
                hdr = f"🏁 <b>${safe_coin} {tr_side}</b> · <code>{hl_badge_rc}</code> · <b>WHALE CLOSED</b>"
            rem_label = "flipped" if is_flipped else ("closed all" if rem_ntl < 1_000.0 else f"rem. {_fmt_usd(rem_ntl)}")
            mark_px_ex = float(self._hl_mark_prices.get(coin) or 0.0)
            if exit_px > 0.0:
                ep_s, ex_s = _fmt_price_pair(tr_entry_px, exit_px)
                px_line = f"<b>Entry → Exit</b> <code>{ep_s} → {ex_s}</code>"
            elif tr_entry_px > 0.0 and mark_px_ex > 0.0:
                ep_s, mk_s = _fmt_price_pair(tr_entry_px, mark_px_ex)
                mv_pct = ((mark_px_ex - tr_entry_px) / tr_entry_px) * 100.0 * (1.0 if tr_side == "LONG" else -1.0)
                px_line = f"<b>Entry → Mark</b> <code>{ep_s} → {mk_s}</code> ({mv_pct:+.1f}%)"
            else:
                px_line = f"<b>Entry</b> <code>{_fmt_price(tr_entry_px)}</code>"
            lev_ex = max(1.0, float(tr.get("lev") or 1.0))
            roe_ex = (realized_pnl / max(closed_usd / lev_ex, 1.0)) * 100.0 if (realized_pnl != 0.0 and closed_usd > 0.0) else 0.0
            bq_lines = [f"<b>Closed</b> <code>{_fmt_usd(closed_usd)}</code> ({rem_label})", px_line]
            if realized_pnl != 0.0:
                pnl_sign = "+" if realized_pnl > 0 else ""
                bq_lines.append(f"<b>Result</b> <code>{pnl_sign}{_fmt_usd(realized_pnl)}</code> ({roe_ex:+.0f}% ROE)")
            bq_lines.append(f'↳ <a href="{scan_url}"><b>{safe_whale}</b></a> (<a href="https://hyperdash.info/trader/{addr}">HD</a>)')
            text = hdr + "\n<blockquote>" + "\n".join(bq_lines) + "</blockquote>"
            kb = {"inline_keyboard": [[{"text": f"HL · {disp_coin_rc}", "url": trade_url}, {"text": "🔄 Live PnL", "callback_data": _build_hl_live_pnl_cb(addr, coin)}]]}
            if realized_pnl != 0.0 or is_liq:
                self.hl_outcomes.append({
                    "ts": round(now_ts, 1), "coin": coin, "side": tr_side,
                    "whale_name": whale_label, "pnl_usd": round(realized_pnl, 2),
                    "roe_pct": round(roe_ex, 1), "won": bool(realized_pnl > 0.0 and not is_liq),
                    "is_liq": bool(is_liq),
                })
                if len(self.hl_outcomes) > 300:
                    self.hl_outcomes = self.hl_outcomes[-300:]
            self._emit_paper_event({
                "type": "hl_close", "addr": addr, "coin": coin,
                "exit_px": float(exit_px or mark_px_ex or 0.0),
                "reason": "WHALE_LIQ" if is_liq else "WHALE_CLOSED",
            })
            await send_fn(
                client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb,
                reply_to_message_id=(tr_msg_id if tr_msg_id > 0 else None),
                disable_notification=(not is_liq),
            )
            closed_cnt += 1
        return closed_cnt

    async def _poll_hl_market(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        resp = await client.post(
            HL_INFO_URL,
            json={"type": "metaAndAssetCtxs"},
            timeout=12.0,
        )
        if resp.status_code != 200:
            logger.warning("HL metaAndAssetCtxs HTTP %s", resp.status_code)
            return
        native_data = resp.json()
        if not isinstance(native_data, list) or len(native_data) < 2 or not isinstance(native_data[0], dict) or not isinstance(native_data[1], list):
            return

        dex_payloads: list[tuple[str, list[Any]]] = [("", native_data)]
        for h_dex in HL_HIP3_DEXS:
            try:
                rh = await client.post(
                    HL_INFO_URL,
                    json={"type": "metaAndAssetCtxs", "dex": h_dex},
                    timeout=10.0,
                )
                if rh.status_code == 200:
                    hd = rh.json()
                    if isinstance(hd, list) and len(hd) >= 2 and isinstance(hd[0], dict) and isinstance(hd[1], list):
                        dex_payloads.append((h_dex, hd))
            except Exception:
                continue

        now = time.time()
        parsed_cm = parse_meta_and_asset_ctxs(native_data)
        if parsed_cm:
            self._hl_coin_markets = parsed_cm
            self._hl_coin_markets_ts = now

        hip3_all_active: list[str] = []
        hip3_ctx_map: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {}
        hip3_first_seed = not bool(self.hl_known_hip3_perps)
        hip3_alerts_sent = 0

        for dex, data in dex_payloads:
            is_hip3 = bool(dex)
            universe = data[0].get("universe") or []
            ctxs = data[1]
            alerts_sent = 0
            max_alerts = 1 if is_hip3 else 3
            min_vol = HL_HIP3_MIN_VOL24_USD if is_hip3 else HL_MARKET_MIN_VOL24_USD
            min_oi = HL_HIP3_MIN_OI_USD if is_hip3 else HL_MARKET_MIN_OI_USD
            min_oi_delta = HL_HIP3_OI_SURGE_MIN_DELTA_USD if is_hip3 else HL_OI_SURGE_MIN_DELTA_USD
            min_fund_apr = HL_HIP3_EXTREME_FUNDING_APR if is_hip3 else HL_EXTREME_FUNDING_APR

            # Active non-delisted coins + listing check
            active_coins: list[str] = []
            coin_ctx_map: dict[str, tuple[dict[str, Any], dict[str, Any]]] = {}
            for u, ctx in zip(universe, ctxs):
                if not isinstance(u, dict) or not isinstance(ctx, dict):
                    continue
                if u.get("isDelisted"):
                    continue
                raw_nm = str(u.get("name") or "").strip()
                if not raw_nm:
                    continue
                coin = hl_api_coin(raw_nm if (":" in raw_nm or not is_hip3) else f"{dex}:{raw_nm}")
                active_coins.append(coin)
                coin_ctx_map[coin] = (u, ctx)
                if is_hip3:
                    hip3_all_active.append(coin)
                    hip3_ctx_map[coin] = (dex, u, ctx)

            if not is_hip3:
                if not self.hl_known_perps:
                    self.hl_known_perps = sorted(set(active_coins))
                    self._dirty = True
                else:
                    known_set = set(self.hl_known_perps)
                    new_coins = [c for c in active_coins if c not in known_set]
                    for coin in new_coins:
                        self.hl_known_perps.append(coin)
                        self._dirty = True
                        if alerts_sent >= max_alerts:
                            continue
                        u_rec, c_rec = coin_ctx_map[coin]
                        try:
                            m_px = float(c_rec.get("markPx") or 0.0)
                            v24 = float(c_rec.get("dayNtlVlm") or 0.0)
                            oi_u = float(c_rec.get("openInterest") or 0.0) * m_px
                            f_apr = float(c_rec.get("funding") or 0.0) * 24.0 * 365.0 * 100.0
                            max_lev = int(u_rec.get("maxLeverage") or 0)
                        except (TypeError, ValueError):
                            continue
                        topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                        if not topic_ok:
                            continue
                        safe_coin = html.escape(coin)
                        trade_url = hl_trade_url(coin)
                        lev_lbl = f"{max_lev}x" if max_lev > 0 else "—"
                        text = (
                            f"🆕 <b>NEW HYPERLIQUID LISTING · ${safe_coin}</b>\n"
                            "<blockquote>"
                            f"<b>Price</b> <code>{_fmt_price(m_px)}</code> · <b>Max Lev</b> <code>{lev_lbl}</code>\n"
                            f"<b>OI</b> <code>{_fmt_usd(oi_u)}</code> · <b>Vol</b> <code>{_fmt_usd(v24)}</code>\n"
                            f"<b>Funding</b> <code>{_fmt_apr(f_apr)} APR</code>"
                            "</blockquote>"
                        )
                        kb = {"inline_keyboard": [[{"text": f"HL · {coin}", "url": trade_url}]]}
                        await send_fn(client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb)
                        alerts_sent += 1

            for u, ctx in zip(universe, ctxs):
                if not isinstance(u, dict) or not isinstance(ctx, dict) or u.get("isDelisted"):
                    continue
                raw_nm = str(u.get("name") or "").strip()
                if not raw_nm:
                    continue
                coin = hl_api_coin(raw_nm if (":" in raw_nm or not is_hip3) else f"{dex}:{raw_nm}")
                disp_coin, hl_badge = hl_coin_display(coin)
                try:
                    mark_px = float(ctx.get("markPx") or 0.0)
                    oracle_px = float(ctx.get("oraclePx") or 0.0)
                    prev_px = float(ctx.get("prevDayPx") or 0.0)
                    vol24 = float(ctx.get("dayNtlVlm") or 0.0)
                    oi_coins = float(ctx.get("openInterest") or 0.0)
                    funding_hr = float(ctx.get("funding") or 0.0)
                    prem_pct = float(ctx.get("premium") or 0.0) * 100.0
                except (TypeError, ValueError):
                    continue

                if mark_px > 0.0:
                    self._hl_mark_prices[coin] = mark_px
                oi_usd = oi_coins * mark_px
                if mark_px <= 0.0 or vol24 < min_vol or oi_usd < min_oi:
                    continue
                if is_hip3 and hip3_alerts_sent >= 1:
                    continue

                funding_apr = funding_hr * 24.0 * 365.0 * 100.0
                daily_fund_pct = abs(funding_hr) * 24.0 * 100.0
                chg24 = ((mark_px - prev_px) / prev_px * 100.0) if prev_px > 0.0 else 0.0
                safe_coin = html.escape(disp_coin)
                trade_url = hl_trade_url(coin)
                kb = {"inline_keyboard": [[{"text": f"HL · {disp_coin}", "url": trade_url}]]}
                bias_line = self._format_hl_bias_line(coin)
                coin_bias_rec = self.hl_coin_bias.get(coin) or {}
                whales_lu = float(coin_bias_rec.get("long_usd") or 0.0)
                whales_su = float(coin_bias_rec.get("short_usd") or 0.0)
                whales_tot = whales_lu + whales_su
                w_long_pct = (whales_lu / whales_tot * 100.0) if whales_tot >= 500_000.0 else 50.0

                # 1. Extreme Funding / Squeeze Radar (with Cross-Venue APR for native + Perfect Setup detector)
                if abs(funding_apr) >= min_fund_apr and alerts_sent < max_alerts:
                    f_dir = "pos" if funding_apr > 0 else "neg"
                    cd_key = f"hl_fund:{coin}:{f_dir}"
                    if not self._on_cooldown(cd_key, HL_FUNDING_COOLDOWN_SEC, now):
                        topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                        if topic_ok:
                            self.cooldowns[cd_key] = now
                            self._dirty = True
                            cross_line = ""
                            arb_line = ""
                            if not is_hip3:
                                cross_line = await self._fetch_hl_cross_funding(client, coin, exclude_hl=True)
                                try:
                                    apr_map = await self._fetch_hl_cross_funding_data(client, coin)
                                    hl_apr = apr_map.get("HL")
                                    if hl_apr is not None:
                                        best_alt_v, best_alt_apr, best_spread = "", 0.0, 0.0
                                        for v_lbl in ("Bin", "Bybit"):
                                            if v_lbl in apr_map:
                                                sp = abs(hl_apr - apr_map[v_lbl])
                                                if sp >= HL_FUNDING_ARB_SPREAD_APR and sp > best_spread:
                                                    best_alt_v, best_alt_apr, best_spread = v_lbl, apr_map[v_lbl], sp
                                        if best_alt_v:
                                            short_v = "HL" if hl_apr > best_alt_apr else best_alt_v
                                            long_v = best_alt_v if hl_apr > best_alt_apr else "HL"
                                            arb_line = f"<b>Arb Spread:</b> <b>{best_spread:.0f}% APR</b> (SHORT <code>{short_v}</code> · LONG <code>{long_v}</code>)"
                                            self.cooldowns[f"hl_farb:{coin}"] = now
                                except Exception:
                                    pass
                            warn_note = ""
                            prime_setup = ""
                            prime_side = ""
                            if funding_apr > 0:
                                if whales_tot >= 500_000.0 and (100.0 - w_long_pct) >= 65.0:
                                    hdr = f"🔥 <b>${safe_coin}</b> · <code>{hl_badge}</code> · <b>PRIME DUMP SETUP</b>"
                                    prime_setup = "prime_dump"
                                    prime_side = "SHORT"
                                else:
                                    hdr = f"⚡ <b>${safe_coin}</b> · <code>{hl_badge}</code> · <b>CROWDED LONGS</b>"
                                    if whales_lu > whales_su * 1.5 and whales_lu > 0:
                                        warn_note = "⚠️ Whales are still LONG"
                            else:
                                if whales_tot >= 500_000.0 and w_long_pct >= 65.0:
                                    hdr = f"🔥 <b>${safe_coin}</b> · <code>{hl_badge}</code> · <b>PRIME SQUEEZE SETUP</b>"
                                    prime_setup = "prime_squeeze"
                                    prime_side = "LONG"
                                else:
                                    hdr = f"🧲 <b>${safe_coin}</b> · <code>{hl_badge}</code> · <b>SHORT SQUEEZE RISK</b>"
                                    if whales_su > whales_lu * 1.5 and whales_su > 0:
                                        warn_note = "⚠️ Whales are still SHORT"
                            bq = [
                                f"<b>Funding</b> <code>{_fmt_apr(funding_apr)}</code> (<code>{funding_hr * 100:+.4f}%/h</code> · <code>{daily_fund_pct:.2f}%/day</code>)",
                                f"<b>Price</b> <code>{_fmt_price(mark_px)}</code> ({chg24:+.1f}% 24h) · <b>OI</b> <code>{_fmt_usd(oi_usd)}</code> · <b>Vol</b> <code>{_fmt_usd(vol24)}</code>",
                            ]
                            if cross_line:
                                bq.append(cross_line)
                            if arb_line:
                                bq.append(arb_line)
                            if warn_note:
                                bq.append(warn_note)
                            text = f"{hdr}\n<blockquote>" + "\n".join(bq) + "</blockquote>"
                            await send_fn(client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb)
                            if prime_setup and mark_px > 0.0:
                                self._emit_paper_event(
                                    {
                                        "type": "hl_open",
                                        "coin": coin,
                                        "side": prime_side,
                                        "entry_px": float(mark_px),
                                        "setup": prime_setup,
                                        "notional": float(whales_tot),
                                        "addr": "",
                                        "whale_name": "HL Prime",
                                    }
                                )
                            alerts_sent += 1
                            if is_hip3:
                                hip3_alerts_sent += 1

                # 2. Mark-Oracle Basis / Premium Dislocation
                if abs(prem_pct) >= HL_PREMIUM_DISLOC_PCT and alerts_sent < max_alerts and (not is_hip3 or hip3_alerts_sent < 1):
                    p_dir = "pos" if prem_pct > 0 else "neg"
                    cd_key = f"hl_prem:{coin}:{p_dir}"
                    if not self._on_cooldown(cd_key, HL_PREMIUM_COOLDOWN_SEC, now):
                        topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                        if topic_ok:
                            self.cooldowns[cd_key] = now
                            self._dirty = True
                            cross_line = "" if is_hip3 else await self._fetch_hl_cross_funding(client, coin, exclude_hl=True)
                            mark_s, oracle_s = _fmt_price_pair(mark_px, oracle_px)
                            side_txt = "Perp ABOVE spot" if prem_pct > 0 else "Perp BELOW spot"
                            bq = [
                                f"<b>Basis</b> {side_txt} (<code>{prem_pct:+.2f}%</code>)",
                                f"<b>Perp</b> <code>{mark_s}</code> · <b>Spot</b> <code>{oracle_s}</code>",
                                f"<b>Funding</b> <code>{_fmt_apr(funding_apr)}</code> · <b>OI</b> <code>{_fmt_usd(oi_usd)}</code> · <b>Vol</b> <code>{_fmt_usd(vol24)}</code>",
                            ]
                            if cross_line:
                                bq.append(cross_line)
                            text = (
                                f"⚖️ <b>${safe_coin}</b> · <code>{hl_badge}</code> · <b>BASIS DISLOCATION ({prem_pct:+.2f}%)</b>\n"
                                "<blockquote>" + "\n".join(bq) + "</blockquote>"
                            )
                            await send_fn(client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb)
                            alerts_sent += 1
                            if is_hip3:
                                hip3_alerts_sent += 1

                # 2b. ULTRA-RISKY FUNDING ARB (native crypto only — CEXs don't list HIP-3 stocks)
                if not is_hip3 and oi_usd >= min_oi and alerts_sent < max_alerts:
                    farb_cd = f"hl_farb:{coin}"
                    if (
                        not self._on_cooldown(farb_cd, HL_FUNDING_ARB_COOLDOWN_SEC, now)
                        and not self._on_cooldown(f"hl_fund:{coin}:neg", HL_FUNDING_ARB_COOLDOWN_SEC, now)
                        and not self._on_cooldown(f"hl_fund:{coin}:pos", HL_FUNDING_ARB_COOLDOWN_SEC, now)
                    ):
                        apr_map = await self._fetch_hl_cross_funding_data(client, coin)
                        hl_apr = apr_map.get("HL")
                        if hl_apr is not None:
                            best_alt_v, best_alt_apr, best_spread = "", 0.0, 0.0
                            for v_lbl in ("Bin", "Bybit"):
                                if v_lbl in apr_map:
                                    sp = abs(hl_apr - apr_map[v_lbl])
                                    if sp >= HL_FUNDING_ARB_SPREAD_APR and sp > best_spread:
                                        best_alt_v, best_alt_apr, best_spread = v_lbl, apr_map[v_lbl], sp
                            if best_alt_v:
                                topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                                if topic_ok:
                                    self.cooldowns[farb_cd] = now
                                    self._dirty = True
                                    short_v = "HL" if hl_apr > best_alt_apr else best_alt_v
                                    long_v = best_alt_v if hl_apr > best_alt_apr else "HL"
                                    daily_yield = best_spread / 365.0
                                    bq_fa = [
                                        f"<b>Spread</b> <code>{best_spread:.0f}% APR</code> (<code>~{daily_yield:.2f}%/day</code>)",
                                        f"<b>Trade</b> SHORT <code>{short_v}</code> ({_fmt_apr(max(hl_apr, best_alt_apr))}) · LONG <code>{long_v}</code> ({_fmt_apr(min(hl_apr, best_alt_apr))})",
                                        f"<b>OI</b> <code>{_fmt_usd(oi_usd)}</code> · <b>Vol</b> <code>{_fmt_usd(vol24)}</code>",
                                    ]
                                    fa_txt = (
                                        f"⚡ <b>${safe_coin}</b> · <code>HL</code> · <b>FUNDING ARB ({best_spread:.0f}% APR)</b>\n"
                                        "<blockquote>" + "\n".join(bq_fa) + "</blockquote>"
                                    )
                                    await send_fn(client, cfg, HL_TOPIC_SLOT, fa_txt, reply_markup=kb)
                                    alerts_sent += 1

                # 3. OI Surge Radar (15m..90m window against snapshot anchor)
                snap = self.hl_oi_snapshots.get(coin)
                if not snap:
                    self.hl_oi_snapshots[coin] = {"oi_usd": round(oi_usd, 2), "mark_px": mark_px, "ts": now}
                    self._dirty = True
                    continue

                snap_ts = float(snap.get("ts") or 0.0)
                snap_oi = float(snap.get("oi_usd") or 0.0)
                age = now - snap_ts
                if 900.0 <= age <= 5400.0 and snap_oi > 0.0:
                    oi_delta = oi_usd - snap_oi
                    oi_pct = (oi_delta / snap_oi) * 100.0
                    mins = max(1, int(round(age / 60.0)))
                    snap_px = float(snap.get("mark_px") or 0.0)
                    px_move = ((mark_px - snap_px) / snap_px * 100.0) if snap_px > 0 else chg24
                    if oi_usd >= snap_oi * HL_OI_SURGE_RATIO and oi_delta >= min_oi_delta and alerts_sent < max_alerts and (not is_hip3 or hip3_alerts_sent < 1):
                        cd_key = f"hl_oi:{coin}"
                        if not self._on_cooldown(cd_key, HL_OI_COOLDOWN_SEC, now):
                            topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                            if topic_ok:
                                self.cooldowns[cd_key] = now
                                bq = [
                                    f"<b>OI</b> <code>{_fmt_usd(snap_oi)} → {_fmt_usd(oi_usd)}</code> (+{_fmt_usd(oi_delta)})",
                                    f"<b>Price</b> <code>{_fmt_price(mark_px)}</code> ({px_move:+.1f}%)",
                                    f"<b>Funding</b> <code>{_fmt_apr(funding_apr)}</code> · <b>Vol</b> <code>{_fmt_usd(vol24)}</code>",
                                ]
                                if px_move >= 1.0 and funding_apr >= 5.0:
                                    oi_hdr = f"🟢 <b>${safe_coin}</b> · <code>{hl_badge}</code> · <b>OI SURGE · FRESH LONGS (+{oi_pct:.0f}% in {mins}m)</b>"
                                elif px_move <= -1.0 and funding_apr <= 5.0:
                                    oi_hdr = f"🔴 <b>${safe_coin}</b> · <code>{hl_badge}</code> · <b>OI SURGE · FRESH SHORTS (+{oi_pct:.0f}% in {mins}m)</b>"
                                else:
                                    oi_hdr = f"📈 <b>${safe_coin}</b> · <code>{hl_badge}</code> · <b>OI SURGE (+{oi_pct:.0f}% in {mins}m)</b>"
                                text = f"{oi_hdr}\n<blockquote>" + "\n".join(bq) + "</blockquote>"
                                await send_fn(client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb)
                                alerts_sent += 1
                                if is_hip3:
                                    hip3_alerts_sent += 1
                                self.hl_oi_snapshots[coin] = {"oi_usd": round(oi_usd, 2), "mark_px": mark_px, "ts": now}
                                self._dirty = True
                                continue
                    # Coiled OI + Funding Divergence (OI rising >=15% on flat price +-1.5% with funding >=30% APR)
                    if (
                        oi_usd >= snap_oi * 1.15
                        and oi_delta >= 5_000_000.0
                        and abs(px_move) <= 1.5
                        and abs(funding_apr) >= 30.0
                        and alerts_sent < max_alerts
                        and (not is_hip3 or hip3_alerts_sent < 1)
                    ):
                        div_cd = f"hl_oidiv:{coin}"
                        if not self._on_cooldown(div_cd, HL_OI_COOLDOWN_SEC, now) and not self._on_cooldown(f"hl_oi:{coin}", HL_OI_COOLDOWN_SEC, now):
                            topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                            if topic_ok:
                                self.cooldowns[div_cd] = now
                                self._dirty = True
                                bq_div = [
                                    f"<b>OI</b> <code>{_fmt_usd(snap_oi)} → {_fmt_usd(oi_usd)}</code> (+{_fmt_usd(oi_delta)} · {mins}m)",
                                    f"<b>Price</b> <code>{_fmt_price(mark_px)}</code> ({px_move:+.1f}%)",
                                    f"<b>Funding</b> <code>{_fmt_apr(funding_apr)}</code> (<code>{funding_hr * 100:+.4f}%/h</code>)",
                                ]
                                div_txt = (
                                    f"🧲 <b>${safe_coin}</b> · <code>{hl_badge}</code> · <b>OI DIVERGENCE (+{oi_pct:.0f}% OI, flat px)</b>\n"
                                    "<blockquote>" + "\n".join(bq_div) + "</blockquote>"
                                )
                                await send_fn(client, cfg, HL_TOPIC_SLOT, div_txt, reply_markup=kb)
                                alerts_sent += 1
                                if is_hip3:
                                    hip3_alerts_sent += 1
                                self.hl_oi_snapshots[coin] = {"oi_usd": round(oi_usd, 2), "mark_px": mark_px, "ts": now}
                                self._dirty = True
                                continue

                if age >= 3600.0 or age < 0.0:
                    self.hl_oi_snapshots[coin] = {"oi_usd": round(oi_usd, 2), "mark_px": mark_px, "ts": now}
                    self._dirty = True

        # Silent first-time seed of HIP-3 stocks/pre-IPO; alert only on genuinely new listings thereafter
        if hip3_all_active:
            if hip3_first_seed:
                self.hl_known_hip3_perps = sorted(set(hip3_all_active))
                self._dirty = True
            else:
                known_h3 = set(self.hl_known_hip3_perps)
                for coin in sorted(set(hip3_all_active)):
                    if coin in known_h3:
                        continue
                    self.hl_known_hip3_perps.append(coin)
                    self._dirty = True
                    if hip3_alerts_sent >= 1:
                        continue
                    d_name, u_rec, c_rec = hip3_ctx_map[coin]
                    try:
                        m_px = float(c_rec.get("markPx") or 0.0)
                        v24 = float(c_rec.get("dayNtlVlm") or 0.0)
                        oi_u = float(c_rec.get("openInterest") or 0.0) * m_px
                        f_apr = float(c_rec.get("funding") or 0.0) * 24.0 * 365.0 * 100.0
                        max_lev = int(u_rec.get("maxLeverage") or 0)
                    except (TypeError, ValueError):
                        continue
                    topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                    if not topic_ok:
                        continue
                    disp_c, _hb = hl_coin_display(coin)
                    safe_disp = html.escape(disp_c)
                    trade_url = hl_trade_url(coin)
                    lev_lbl = f"{max_lev}x" if max_lev > 0 else "—"
                    text = (
                        f"🆕 <b>NEW HL STOCK LISTING · ${safe_disp}</b> · <code>{html.escape(d_name.upper())}</code>\n"
                        "<blockquote>"
                        f"<b>Price</b> <code>{_fmt_price(m_px)}</code> · <b>Max Lev</b> <code>{lev_lbl}</code>\n"
                        f"<b>OI</b> <code>{_fmt_usd(oi_u)}</code> · <b>Vol</b> <code>{_fmt_usd(v24)}</code>\n"
                        f"<b>Funding</b> <code>{_fmt_apr(f_apr)} APR</code>"
                        "</blockquote>"
                    )
                    kb = {"inline_keyboard": [[{"text": f"HL · {disp_c}", "url": trade_url}]]}
                    await send_fn(client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb)
                    hip3_alerts_sent += 1

        self.flush_if_dirty()

    async def _refresh_pm_leaderboard(self, client: httpx.AsyncClient) -> bool:
        """3-tier Polymarket shark roster: MONTH (top 50) + WEEK (top 30) + ALL (top 30)."""
        async def _fetch_tier(period: str, limit: int) -> list[dict[str, Any]]:
            try:
                resp = await client.get(
                    PM_LEADERBOARD_URL,
                    params={"timePeriod": period, "orderBy": "PNL", "limit": limit},
                    timeout=10.0,
                )
                if resp.status_code != 200:
                    logger.warning("PM leaderboard (%s) HTTP %s", period, resp.status_code)
                    return []
                rows = (resp.json() or {}).get("data") or []
                return rows if isinstance(rows, list) else []
            except Exception as exc:
                logger.debug("PM leaderboard (%s) error: %s", period, exc)
                return []

        month_rows, week_rows, all_rows = await asyncio.gather(
            _fetch_tier("MONTH", 50),
            _fetch_tier("WEEK", 30),
            _fetch_tier("ALL", 30),
        )
        parsed: dict[str, dict[str, Any]] = {}
        # Priority order: MONTH first, then WEEK, then ALL (preserves highest-prestige active tier)
        for tier_lbl, rows in (("MONTH", month_rows), ("WEEK", week_rows), ("ALL", all_rows)):
            for row in rows:
                if not isinstance(row, dict):
                    continue
                wallet = str(row.get("user_id") or "").strip().lower()
                if not _VALID_EVM_RE.match(wallet):
                    continue
                if wallet in parsed:
                    # Still keep name if missing
                    if not parsed[wallet].get("name") and row.get("user_name"):
                        parsed[wallet]["name"] = str(row.get("user_name") or "").strip()[:32]
                    continue
                try:
                    parsed[wallet] = {
                        "rank": int(row.get("rank") or 0),
                        "pnl": round(float(row.get("pnl") or 0.0), 2),
                        "volume": round(float(row.get("volume") or 0.0), 2),
                        "name": str(row.get("user_name") or "").strip()[:32],
                        "tier": tier_lbl,
                    }
                except (TypeError, ValueError):
                    continue
        if not parsed:
            return False
        self.pm_leaderboard = parsed
        self.pm_leaderboard_ts = time.time()
        self._dirty = True
        self.save(force=True)
        logger.info(
            "🎯 PM Leaderboard обновлён: %d акул (MONTH=%d, WEEK=%d, ALL=%d)",
            len(self.pm_leaderboard),
            len(month_rows),
            len(week_rows),
            len(all_rows),
        )
        return True

    async def _fetch_pm_wallet_intel(
        self,
        client: httpx.AsyncClient,
        wallet: str,
        cond_id: str,
        outcome: str,
        now: float,
    ) -> dict[str, Any]:
        """Free ($0) v2 activity + positions + value + all-time PnL check with anti-MM / hedge detection."""
        out: dict[str, Any] = {
            "n_acts": 0,
            "n_mkts": 0,
            "wallet_age_sec": None,
            "is_fresh": False,
            "is_mm": False,
            "mm_reason": "",
            "portfolio_usd": 0.0,
            "market_pos_usd": 0.0,
            "market_avg_px": 0.0,
            "conviction_pct": 0,
            "all_time_pnl": None,
            "all_time_vol": 0.0,
            "rank_pnl": 0,
        }

        async def _get_json(url: str, params: dict[str, Any]) -> Any:
            try:
                r = await client.get(url, params=params, timeout=5.0)
                if r.status_code == 200:
                    return r.json()
            except Exception as exc:
                logger.debug("PM wallet intel %s error for %s: %s", url.rsplit("/", 1)[-1], _short_addr(wallet), exc)
            return None

        act_json, pos_json, val_json, lb_json = await asyncio.gather(
            _get_json(PM_ACTIVITY_URL, {"user": wallet, "limit": 50}),
            _get_json(PM_POSITIONS_URL, {"user": wallet, "limit": 50}),
            _get_json(PM_VALUE_URL, {"user": wallet}),
            _get_json(PM_LEADERBOARD_URL, {"user": wallet, "timePeriod": "ALL"}),
        )
        lb_data = (lb_json or {}).get("data") if isinstance(lb_json, dict) else None
        if isinstance(lb_data, dict) and lb_data.get("pnl") is not None:
            try:
                out["all_time_pnl"] = float(lb_data.get("pnl"))
                out["all_time_vol"] = float(lb_data.get("volume") or 0.0)
                out["rank_pnl"] = int(lb_data.get("rank_pnl") or lb_data.get("rank") or 0)
            except (TypeError, ValueError):
                pass

        # 1. Activity: freshness + SPLIT/MERGE market-maker check
        act_rows = (act_json or {}).get("data") if isinstance(act_json, dict) else None
        if isinstance(act_rows, list) and act_rows:
            n_acts = len(act_rows)
            mkts = {
                str(a.get("condition_id") or "")
                for a in act_rows
                if isinstance(a, dict) and a.get("condition_id")
            }
            out["n_acts"] = n_acts
            out["n_mkts"] = len(mkts)
            out["is_fresh"] = (0 < n_acts <= 8) and (0 < len(mkts) <= 2)
            if n_acts < 50:
                ts_vals = [
                    float(a.get("timestamp") or 0.0)
                    for a in act_rows
                    if isinstance(a, dict) and float(a.get("timestamp") or 0.0) > 1_000_000_000.0
                ]
                if ts_vals:
                    out["wallet_age_sec"] = max(0.0, now - min(ts_vals))

            split_merge_total = 0
            split_merge_here = 0
            for a in act_rows:
                if not isinstance(a, dict):
                    continue
                atype = str(a.get("type") or "").strip().upper()
                if atype in ("SPLIT", "MERGE"):
                    split_merge_total += 1
                    if str(a.get("condition_id") or "").strip() == cond_id:
                        split_merge_here += 1
            if split_merge_here >= 1 or split_merge_total >= 2:
                out["is_mm"] = True
                out["mm_reason"] = "split_merge"

        # 2. Positions: two-sided hedge MM check + total position in target outcome
        pos_rows = (pos_json or {}).get("data") if isinstance(pos_json, dict) else None
        pos_sum_usd = 0.0
        cond_sides: dict[str, float] = {}
        target_out_low = str(outcome or "").strip().lower()
        if isinstance(pos_rows, list):
            for p in pos_rows:
                if not isinstance(p, dict):
                    continue
                try:
                    cval = float(p.get("current_value") or 0.0)
                except (TypeError, ValueError):
                    cval = 0.0
                if cval <= 0.0:
                    try:
                        cval = float(p.get("current_size") or 0.0) * float(p.get("current_price") or p.get("avg_price") or 0.0)
                    except (TypeError, ValueError):
                        cval = 0.0
                if cval > 0.0:
                    pos_sum_usd += cval
                if str(p.get("condition_id") or "").strip() == cond_id and cval > 0.0:
                    p_out = str(p.get("outcome") or "").strip().lower()
                    if not p_out:
                        idx = p.get("outcome_index")
                        p_out = f"idx_{idx}" if idx is not None else "unknown"
                    cond_sides[p_out] = cond_sides.get(p_out, 0.0) + cval
                    if p_out == target_out_low or (target_out_low == "yes" and p.get("outcome_index") == 0) or (target_out_low == "no" and p.get("outcome_index") == 1):
                        out["market_pos_usd"] += cval
                        try:
                            ap = float(p.get("avg_price") or 0.0)
                            if 0.0 < ap < 1.0:
                                out["market_avg_px"] = ap
                        except (TypeError, ValueError):
                            pass

            if len(cond_sides) >= 2:
                vals = sorted(cond_sides.values(), reverse=True)
                if vals[1] >= 500.0 and vals[0] > 0.0 and (vals[1] / vals[0]) >= 0.25:
                    out["is_mm"] = True
                    out["mm_reason"] = "two_sided_hedge"

        # 3. Portfolio value & conviction %
        val_data = (val_json or {}).get("data") if isinstance(val_json, dict) else None
        val_usd = 0.0
        if isinstance(val_data, dict):
            try:
                val_usd = float(val_data.get("value") or 0.0)
            except (TypeError, ValueError):
                val_usd = 0.0
        portfolio_usd = max(val_usd, pos_sum_usd)
        out["portfolio_usd"] = portfolio_usd
        if portfolio_usd > 0.0 and out["market_pos_usd"] > 0.0:
            denom = max(portfolio_usd, float(out["market_pos_usd"]))
            out["conviction_pct"] = min(100, int(round((float(out["market_pos_usd"]) / denom) * 100.0)))
        return out

    async def _fetch_pm_holders_skew(
        self,
        client: httpx.AsyncClient,
        cond_id: str,
        yes_prob: float,
    ) -> str:
        """Top-holders YES vs NO dollar skew line from free v2/holders endpoint."""
        cid = str(cond_id or "").strip()
        if not cid:
            return ""
        try:
            r = await client.get(
                PM_HOLDERS_URL,
                params={"condition_id": cid, "limit": 10},
                timeout=5.0,
            )
            if r.status_code != 200:
                return ""
            groups = (r.json() or {}).get("data") or []
            if not isinstance(groups, list):
                return ""
            yp = max(0.01, min(0.99, float(yes_prob or 0.5)))
            yes_usd = 0.0
            no_usd = 0.0
            for grp in groups:
                if not isinstance(grp, dict):
                    continue
                holders = grp.get("holders") or []
                if not isinstance(holders, list):
                    continue
                for h in holders:
                    if not isinstance(h, dict):
                        continue
                    try:
                        amt = float(h.get("amount") or 0.0)
                        oidx = int(h.get("outcome_index"))
                    except (TypeError, ValueError):
                        continue
                    if amt <= 0.0:
                        continue
                    if oidx == 0:
                        yes_usd += amt * yp
                    elif oidx == 1:
                        no_usd += amt * (1.0 - yp)
            tot = yes_usd + no_usd
            if tot < 10_000.0:
                return ""
            yes_pct = int(round((yes_usd / tot) * 100.0))
            no_pct = 100 - yes_pct
            return f"<b>Holders:</b> {yes_pct}% YES / {no_pct}% NO"
        except Exception:
            return ""

    async def _fetch_pm_24h_trend(
        self,
        client: httpx.AsyncClient,
        token_id: str,
        current_bet_px: float,
        invert_for_no: bool = False,
    ) -> dict[str, Any]:
        """24h odds move + compact Unicode sparkline from free v2/prices-history endpoint."""
        out: dict[str, Any] = {"line": "", "delta_pct": 0, "start_p": 0.0, "end_p": 0.0}
        tid = str(token_id or "").strip()
        if not tid:
            return out
        try:
            r = await client.get(
                PM_PRICES_HISTORY_URL,
                params={"token_id": tid, "interval": "1d"},
                timeout=5.0,
            )
            if r.status_code != 200:
                return out
            rows = (r.json() or {}).get("data") or []
            if not isinstance(rows, list) or len(rows) < 2:
                return out
            series: list[float] = []
            for pt in rows:
                if not isinstance(pt, dict):
                    continue
                try:
                    px = float(pt.get("price"))
                except (TypeError, ValueError):
                    continue
                if 0.0 <= px <= 1.0:
                    series.append((1.0 - px) if invert_for_no else px)
            if len(series) < 2:
                return out
            end_fallback = (1.0 - float(current_bet_px)) if invert_for_no else float(current_bet_px)
            start_p = series[0]
            end_p = series[-1] if 0.0 <= series[-1] <= 1.0 else max(0.0, min(1.0, end_fallback))
            start_i = int(round(start_p * 100.0))
            end_i = int(round(end_p * 100.0))
            delta_i = end_i - start_i
            spark = _sparkline(series, width=6)
            spark_spaced = "\u2009".join(spark) if spark else ""
            spark_part = f" <code>{spark_spaced}</code>" if spark_spaced else ""
            out["start_p"] = start_p
            out["end_p"] = end_p
            out["delta_pct"] = delta_i
            out["line"] = f"{start_i}% → {end_i}% ({delta_i:+d}%){spark_part}"
            return out
        except Exception:
            return out

    async def _fetch_pm_market_meta_fallback(
        self,
        client: httpx.AsyncClient,
        cond_id: str,
    ) -> dict[str, Any]:
        cid = str(cond_id or "").strip()
        if not cid:
            return {}
        cached = self._pm_market_meta.get(cid)
        if cached:
            return cached
        try:
            r = await client.get(
                PM_MARKETS_URL,
                params={"condition_ids": cid, "limit": 1},
                timeout=4.5,
            )
            if r.status_code != 200:
                return {}
            rows = r.json()
            if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                m = rows[0]
                meta = {
                    "endDate": str(m.get("endDate") or ""),
                    "liq": float(m.get("liquidityNum") or 0.0),
                    "vol24": float(m.get("volume24hr") or 0.0),
                    "question": str(m.get("question") or ""),
                    "slug": str(m.get("slug") or ""),
                }
                if len(self._pm_market_meta) > 600:
                    self._pm_market_meta.clear()
                self._pm_market_meta[cid] = meta
                return meta
        except Exception:
            pass
        return {}

    async def _poll_pm_whales(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        now = time.time()
        if not self.pm_leaderboard or (now - self.pm_leaderboard_ts) >= PM_LEADERBOARD_TTL_SEC:
            await self._refresh_pm_leaderboard(client)

        resp = await client.get(
            PM_TRADES_URL,
            params={"limit": 200, "filterType": "CASH", "filterAmount": int(PM_NICHE_SNIPER_MIN_USD)},
            timeout=12.0,
        )
        if resp.status_code != 200:
            logger.warning("PM v2/trades HTTP %s", resp.status_code)
            return
        rows = (resp.json() or {}).get("data") or []
        if not isinstance(rows, list):
            return

        # Cold-start safety watermark: record latest timestamps/txs and emit 0 alerts
        if self.pm_last_trade_ts <= 0:
            max_ts = max((int(r.get("timestamp") or 0) for r in rows if isinstance(r, dict)), default=0)
            self.pm_last_trade_ts = max_ts if max_ts > 0 else int(now)
            for r in rows:
                if isinstance(r, dict) and r.get("transaction_hash"):
                    txh = str(r["transaction_hash"]).lower()
                    if txh not in self.pm_seen_txs:
                        self.pm_seen_txs.append(txh)
            self.pm_seen_txs = self.pm_seen_txs[-300:]
            self._dirty = True
            return

        seen_set = set(self.pm_seen_txs)
        cutoff_ts = self.pm_last_trade_ts - 60
        max_seen_ts = self.pm_last_trade_ts
        agg: dict[tuple[str, str, str, str], dict[str, Any]] = {}

        for r in rows:
            if not isinstance(r, dict):
                continue
            try:
                ts = int(r.get("timestamp") or 0)
                sz = float(r.get("size") or 0.0)
                px = float(r.get("price") or 0.0)
            except (TypeError, ValueError):
                continue
            if ts > max_seen_ts:
                max_seen_ts = ts
            txh = str(r.get("transaction_hash") or "").strip().lower()
            if ts < cutoff_ts or sz <= 0.0:
                continue
            side = str(r.get("side") or "").strip().upper()
            wallet = str(r.get("proxy_wallet") or "").strip().lower()
            cond_id = str(r.get("condition_id") or "").strip()
            outcome = str(r.get("outcome") or "Yes").strip() or "Yes"
            if not _VALID_EVM_RE.match(wallet) or not cond_id or side not in ("BUY", "SELL"):
                continue
            # Allow SELL exits at >85¢ (take profit) and <8¢ (stop loss) for tracked open positions!
            if side == "BUY" and not (PM_PRICE_MIN <= px <= PM_PRICE_MAX):
                continue
            if _is_sports_market(r):
                continue
            title_raw = str(r.get("title") or r.get("slug") or "").strip()
            ev_slug_raw = str(r.get("event_slug") or r.get("slug") or "").strip()
            if _is_crypto_price_ladder(title_raw, ev_slug_raw):
                continue
            if txh:
                seen_k = f"{txh}:{wallet}:{cond_id}:{outcome}:{side}:{round(sz, 2)}"
                if seen_k in seen_set:
                    continue
                seen_set.add(seen_k)
                self.pm_seen_txs.append(seen_k)

            usd = sz * px
            key = (wallet, cond_id, outcome, side)
            rec = agg.get(key)
            if rec is None:
                agg[key] = {
                    "wallet": wallet,
                    "cond_id": cond_id,
                    "outcome": outcome,
                    "side": side,
                    "usd": usd,
                    "shares": sz,
                    "fills": 1,
                    "token_id": str(r.get("token_id") or "").strip(),
                    "title": title_raw or cond_id,
                    "event_slug": ev_slug_raw,
                    "name": str(r.get("name") or r.get("pseudonym") or "").strip(),
                }
            else:
                rec["usd"] += usd
                rec["shares"] += sz
                rec["fills"] += 1

        if max_seen_ts > self.pm_last_trade_ts:
            self.pm_last_trade_ts = max_seen_ts
        self.pm_seen_txs = self.pm_seen_txs[-300:]
        self._dirty = True

        if not agg:
            return

        sorted_trades = sorted(agg.values(), key=lambda x: x["usd"], reverse=True)
        open_pm_bet_wallets = {
            str(b.get("wallet") or "").lower()
            for b in self.pm_tracked_bets.values()
            if isinstance(b, dict) and b.get("wallet") and not b.get("resolved") and not b.get("player_exited")
        }
        # Item #18: prefetch PM wallet intel in parallel (Sem 5) instead of serial awaits
        prefetch_targets: list[tuple[tuple[str, str, str], dict[str, Any]]] = []
        for it_p in sorted_trades:
            if len(prefetch_targets) >= 15:
                break
            w_p = it_p["wallet"]
            c_p = it_p["cond_id"]
            s_p = it_p["side"]
            if float(it_p["usd"]) < PM_NICHE_SNIPER_MIN_USD or not it_p["event_slug"]:
                continue
            if self._on_cooldown(f"pm_whale:{w_p}:{c_p}:{s_p}", PM_COOLDOWN_SEC, now):
                continue
            sh_p = self.pm_leaderboard.get(w_p)
            if s_p == "SELL":
                can_s = (sh_p is not None and float(it_p["usd"]) >= PM_SHARK_SELL_MIN_USD) or (
                    (w_p in self.pm_niche_snipers or w_p in open_pm_bet_wallets)
                    and float(it_p["usd"]) >= PM_SNIPER_SELL_MIN_USD
                )
                if not can_s:
                    continue
            if (sh_p is None) or (float(it_p["usd"]) >= PM_SHARK_MIN_USD):
                prefetch_targets.append(((w_p, c_p, it_p["outcome"]), it_p))
        intel_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
        if prefetch_targets:
            pm_sem = asyncio.Semaphore(5)

            async def _fetch_intel_p(pk_i: tuple[str, str, str]) -> tuple[tuple[str, str, str], dict[str, Any]]:
                async with pm_sem:
                    res_i = await self._fetch_pm_wallet_intel(client, pk_i[0], pk_i[1], pk_i[2], now)
                    return pk_i, res_i

            intel_res = await asyncio.gather(*(_fetch_intel_p(pk) for pk, _ in prefetch_targets), return_exceptions=True)
            for item_r in intel_res:
                if isinstance(item_r, tuple) and isinstance(item_r[1], dict):
                    intel_cache[item_r[0]] = item_r[1]

        intel_lookups = 0
        alerts_sent = 0

        for item in sorted_trades:
            if alerts_sent >= 3:
                break
            total_usd = float(item["usd"])
            if total_usd < PM_NICHE_SNIPER_MIN_USD:
                continue

            wallet = item["wallet"]
            cond_id = item["cond_id"]
            side = item["side"]
            outcome = item["outcome"]
            ev_slug = item["event_slug"]
            if not ev_slug:
                continue

            # Immediate SNIPER OUT reply on live SELL matching ALL open tracked bets (incl. secondary wallet on resonance)
            if side == "SELL" and total_usd >= PM_SNIPER_SELL_MIN_USD:
                out_l_sell = str(outcome or "").strip().lower()
                matched_bets = [
                    b for b in self.pm_tracked_bets.values()
                    if isinstance(b, dict)
                    and not b.get("resolved")
                    and not b.get("player_exited")
                    and str(b.get("cond_id") or "").lower() == cond_id.lower()
                    and str(b.get("outcome") or "").strip().lower() == out_l_sell
                    and int(b.get("msg_id") or 0) > 0
                    and (
                        str(b.get("wallet") or "").lower() == wallet
                        or str(b.get("secondary_wallet") or "").lower() == wallet
                    )
                ]
                for matched_bet in matched_bets:
                    is_sec = str(matched_bet.get("secondary_wallet") or "").lower() == wallet and str(matched_bet.get("wallet") or "").lower() != wallet
                    b_shares = float((matched_bet.get("secondary_shares") if is_sec else matched_bet.get("shares")) or 0.0)
                    b_usd = float((matched_bet.get("secondary_usd") if is_sec else matched_bet.get("usd")) or 0.0)
                    if (b_shares > 0.0 and float(item["shares"]) >= b_shares * 0.40) or (b_usd > 0.0 and total_usd >= b_usd * 0.40):
                        matched_bet["player_exited"] = True
                        self._dirty = True
                        sell_px = max(0.01, min(0.99, total_usd / max(1e-9, float(item["shares"]))))
                        ent_px_b = max(0.01, float(matched_bet.get("entry_px") or 0.5))
                        est_roi_b = ((sell_px - ent_px_b) / ent_px_b) * 100.0
                        est_pnl_b = b_usd * ((sell_px - ent_px_b) / ent_px_b) if b_usd > 0.0 else 0.0
                        pnl_str_b = f"{'+' if est_pnl_b >= 0 else ''}{_fmt_usd(est_pnl_b)}"
                        safe_tr_b = html.escape(str(item["name"] or matched_bet.get("trader_name") or _short_addr(wallet))[:32])
                        s_txt = (
                            f"🚪 <b>SNIPER OUT · {est_roi_b:+.0f}%</b> (<code>~{pnl_str_b}</code>) · "
                            f"<b>{safe_tr_b}</b> sold <code>{_fmt_usd(total_usd)}</code> @ <code>{int(round(sell_px * 100.0))}¢</code> "
                            f"(entry <code>{int(round(ent_px_b * 100.0))}¢</code>)"
                        )
                        is_stale_b = (now - float(matched_bet.get("entry_ts") or now)) > 24 * 3600.0
                        await send_fn(
                            client,
                            cfg,
                            PM_TOPIC_SLOT,
                            s_txt,
                            reply_to_message_id=int(matched_bet["msg_id"]),
                            disable_notification=is_stale_b,
                        )
                        self._emit_paper_event(
                            {
                                "type": "pm_sniper_out",
                                "cond_id": str(cond_id),
                                "outcome": str(outcome or "Yes"),
                                "sell_px": float(sell_px),
                                "trader_name": str(matched_bet.get("trader_name") or item.get("name") or ""),
                            }
                        )
                        alerts_sent += 1
                        continue

            cd_key = f"pm_whale:{wallet}:{cond_id}:{side}"
            if self._on_cooldown(cd_key, PM_COOLDOWN_SEC, now):
                continue

            shark = self.pm_leaderboard.get(wallet)
            # Only show standalone exits from Top-Tier Sharks (>= $20K)
            if side == "SELL" and (shark is None or total_usd < PM_SHARK_SELL_MIN_USD):
                continue

            # Fetch wallet intel (activity + positions + value) for anti-MM & conviction
            intel: dict[str, Any] = {
                "n_acts": 0,
                "n_mkts": 0,
                "wallet_age_sec": None,
                "is_fresh": False,
                "is_mm": False,
                "mm_reason": "",
                "portfolio_usd": 0.0,
                "market_pos_usd": 0.0,
                "market_avg_px": 0.0,
                "conviction_pct": 0,
            }
            need_intel = (shark is None) or (total_usd >= PM_SHARK_MIN_USD)
            if need_intel and intel_lookups < 15:
                intel_lookups += 1
                ik = (wallet, cond_id, outcome)
                if ik in intel_cache:
                    intel = intel_cache[ik]
                else:
                    intel = await self._fetch_pm_wallet_intel(client, wallet, cond_id, outcome, now)

            # Reject market makers & two-sided hedgers completely (never track in clusters either!)
            if intel.get("is_mm"):
                logger.debug(
                    "PM skip MM wallet %s (%s) on %s",
                    _short_addr(wallet),
                    intel.get("mm_reason"),
                    ev_slug,
                )
                continue

            avg_px = max(0.01, min(0.99, total_usd / max(1e-9, float(item["shares"]))))
            trader_name = item["name"] or (shark.get("name") if shark else "") or _short_addr(wallet)

            # Track $12K+ non-MM BUYs for WHALE CLUSTER (>= 2 distinct wallets, >= $35K in 2h)
            cluster_fired = False
            cl_key = f"{cond_id}:{outcome}"
            if side == "BUY" and total_usd >= PM_CLUSTER_TRACK_MIN_USD:
                cl_rows = [
                    b for b in (self.pm_recent_buys.get(cl_key) or [])
                    if (now - float(b.get("ts") or 0.0)) <= 7200.0 and b.get("wallet") != wallet
                ]
                cl_rows.append(
                    {
                        "wallet": wallet,
                        "name": trader_name[:28],
                        "usd": round(total_usd, 1),
                        "px": round(avg_px, 4),
                        "ts": now,
                    }
                )
                self.pm_recent_buys[cl_key] = cl_rows[-12:]
                self._dirty = True
                cl_tot = sum(float(b.get("usd") or 0.0) for b in cl_rows)
                if (
                    len(cl_rows) >= 2
                    and cl_tot >= PM_CLUSTER_TOTAL_MIN_USD
                    and not self._on_cooldown(f"pm_cluster:{cl_key}", PM_COOLDOWN_SEC, now)
                ):
                    cluster_fired = True

            n_acts = int(intel.get("n_acts") or 0)
            n_mkts = int(intel.get("n_mkts") or 0)
            wallet_age_sec = intel.get("wallet_age_sec")
            conviction_pct = int(intel.get("conviction_pct") or 0)
            portfolio_usd = float(intel.get("portfolio_usd") or 0.0)
            market_pos_usd = float(intel.get("market_pos_usd") or 0.0)
            all_time_pnl = intel.get("all_time_pnl")
            rank_pnl = int(intel.get("rank_pnl") or 0)

            is_insider = bool(
                side == "BUY"
                and intel.get("is_fresh")
                and 0 < n_acts <= 5
                and 0 < n_mkts <= 2
                and (wallet_age_sec is None or float(wallet_age_sec) <= 7 * 86400.0)
                and 0.10 <= avg_px <= 0.75
                and total_usd >= PM_FRESH_INSIDER_MIN_USD
                and (conviction_pct >= 60 or total_usd >= PM_NICHE_INSIDER_MIN_USD)
            )
            is_niche_insider_cand = bool(
                side == "BUY"
                and not is_insider
                and intel.get("is_fresh")
                and 0 < n_acts <= 5
                and 0 < n_mkts <= 2
                and (wallet_age_sec is None or float(wallet_age_sec) <= 7 * 86400.0)
                and 0.10 <= avg_px <= 0.75
                and conviction_pct >= 60
                and total_usd >= PM_NICHE_FRESH_INSIDER_MIN_USD
            )
            is_shark = bool(
                shark is not None
                and (
                    (side == "BUY" and total_usd >= PM_SHARK_MIN_USD)
                    or (side == "SELL" and total_usd >= PM_SHARK_SELL_MIN_USD)
                )
            )
            is_all_in = bool(
                side == "BUY"
                and total_usd >= PM_ALLIN_CONVICTION_MIN_USD
                and conviction_pct >= 65
                and 0.10 <= avg_px <= 0.72
            )
            is_big_pos = bool(
                side == "BUY"
                and avg_px <= 0.75
                and (all_time_pnl is None or float(all_time_pnl) >= -10_000.0)
                and (
                    total_usd >= PM_BIG_BET_MIN_USD
                    or (total_usd >= PM_FRESH_INSIDER_MIN_USD and market_pos_usd >= PM_BIG_POS_TOTAL_MIN_USD)
                )
            )

            is_niche_sniper = False
            sniper_roi_pct = 0.0
            if side == "BUY":
                is_niche_sniper, sniper_roi_pct = is_pm_niche_sniper(
                    intel, total_usd=total_usd, avg_px=avg_px
                )
                if is_niche_sniper:
                    self.pm_niche_snipers[wallet] = {
                        "name": trader_name[:32],
                        "pnl": round(float(all_time_pnl or 0.0), 1),
                        "roi": sniper_roi_pct,
                        "n_mkts": n_mkts,
                        "ts": round(now, 1),
                    }
                    self._dirty = True

            # Resonance tracking: Sniper / Shark + Fresh Burner on the same outcome in 24h
            resonance_fired = False
            res_key = f"{cond_id}:{outcome.lower()}"
            if side == "BUY" and (is_insider or is_niche_sniper or is_shark):
                r_role = "fresh" if is_insider else "sniper"
                rb_rows = [
                    b for b in (self.pm_resonance_buys.get(res_key) or [])
                    if isinstance(b, dict)
                    and (now - float(b.get("ts") or 0.0)) <= PM_RESONANCE_WINDOW_SEC
                    and not (str(b.get("wallet") or "").lower() == wallet and str(b.get("role") or "") == r_role)
                ]
                rb_rows.append(
                    {
                        "wallet": wallet,
                        "role": r_role,
                        "name": trader_name[:28],
                        "usd": round(total_usd, 1),
                        "px": round(avg_px, 4),
                        "pnl": round(float(all_time_pnl or 0.0), 1) if all_time_pnl is not None else 0.0,
                        "ts": round(now, 1),
                    }
                )
                self.pm_resonance_buys[res_key] = rb_rows[-12:]
                self._dirty = True
                fresh_ws = {str(b.get("wallet") or "").lower() for b in rb_rows if b.get("role") == "fresh"}
                sniper_ws = {str(b.get("wallet") or "").lower() for b in rb_rows if b.get("role") == "sniper"}
                has_distinct_pair = any(fw != sw for fw in fresh_ws for sw in sniper_ws)
                rb_tot = sum(float(b.get("usd") or 0.0) for b in rb_rows)
                if (
                    has_distinct_pair
                    and rb_tot >= PM_RESONANCE_MIN_TOTAL_USD
                    and not self._on_cooldown(f"pm_res:{res_key}", PM_RESONANCE_COOLDOWN_SEC, now)
                ):
                    resonance_fired = True

            # Sniper gate: skip noisy anonymous low-conviction whales (MMs already dropped above)
            if not (resonance_fired or cluster_fired or is_niche_sniper or is_insider or is_niche_insider_cand or is_shark or is_all_in or is_big_pos):
                continue

            mkt_solo_cd = f"pm_mkt_solo:{cond_id}"
            if not cluster_fired and not resonance_fired and cond_id and self._on_cooldown(mkt_solo_cd, 6 * 3600.0, now):
                continue

            # Fetch market meta BEFORE committing cooldown when evaluating $6K–$10K niche fresh insider candidates
            clob_det, meta, pm_series_res = await asyncio.gather(
                _fetch_clob_details(client, item["token_id"], outcome_label=outcome[:24]),
                self._fetch_pm_market_meta_fallback(client, cond_id),
                self._fetch_pm_odds_series(client, item["token_id"], invert_for_no=False),
            )
            mkt_vol24 = float((meta or {}).get("vol24") or (meta or {}).get("volume24hr") or (meta or {}).get("volumeNum") or 0.0)
            mkt_liq = float((meta or {}).get("liq") or (meta or {}).get("liquidityNum") or (meta or {}).get("liquidity") or 0.0)
            is_niche_mkt = bool((0.0 < mkt_vol24 <= PM_NICHE_MAX_VOL24_USD) or (0.0 < mkt_liq <= 250_000.0))
            if is_niche_insider_cand and is_niche_mkt:
                is_insider = True
            if not (resonance_fired or cluster_fired or is_niche_sniper or is_insider or is_shark or is_all_in or is_big_pos):
                continue

            topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, PM_TOPIC_SLOT, PM_TOPIC_TITLE)
            if not topic_ok:
                continue

            self.cooldowns[cd_key] = now
            if not cluster_fired and not resonance_fired and cond_id:
                self.cooldowns[mkt_solo_cd] = now
            self._dirty = True

            badge = _pm_category_badge(item["title"], ev_slug)
            out_low = outcome.lower()
            is_no_bet = out_low == "no"
            out_label = "NO" if is_no_bet else ("YES" if out_low == "yes" else outcome[:24])
            dir_line, yes_prob = _pm_bet_direction_line(outcome, avg_px, side=side)

            pm_url = f"https://polymarket.com/event/{quote(ev_slug, safe='')}"
            prof_url = f"https://polymarket.com/profile/{quote(wallet, safe='')}"
            safe_title = html.escape(item["title"][:180])
            safe_trader = html.escape(trader_name[:32])
            safe_out = html.escape(out_label)

            pm_series_pts, pm_series_iv = pm_series_res if isinstance(pm_series_res, tuple) else ([], "24H")
            fill_tag = str((clob_det or {}).get("fill_tag") or "")
            raw_end_w = (meta or {}).get("endDate")
            if raw_end_w:
                try:
                    dt_ew = datetime.fromisoformat(str(raw_end_w).replace("Z", "+00:00"))
                    if dt_ew.tzinfo is None:
                        dt_ew = dt_ew.replace(tzinfo=timezone.utc)
                    if dt_ew.timestamp() <= now:
                        continue
                except Exception:
                    pass
            end_str = _format_end_countdown(raw_end_w, now_ts=now)
            ends_tag = format_pm_resolution_tag(raw_end_w, now_ts=now)
            tot_book = float((clob_det or {}).get("total_usd") or 0.0)
            spread_c = float((clob_det or {}).get("spread_c") or 0.0)
            thin_warn = (0.0 < tot_book < 1_000.0) or (spread_c >= 6.0)
            is_niche_insider = bool(
                is_insider
                and is_niche_mkt
                and (total_usd >= PM_NICHE_INSIDER_MIN_USD or is_niche_insider_cand)
            )

            # RESONANCE (Sniper/Shark + Fresh Burner on the same outcome within 24h)
            if side == "BUY" and resonance_fired:
                rb_rows = self.pm_resonance_buys.get(res_key) or []
                rb_tot_usd = sum(float(b.get("usd") or 0.0) for b in rb_rows)
                self.cooldowns[f"pm_res:{res_key}"] = now
                w_avg_px = max(
                    0.01,
                    min(0.99, sum(float(b["px"]) * float(b["usd"]) for b in rb_rows) / max(rb_tot_usd, 1.0)),
                )
                w_mult = 1.0 / w_avg_px
                w_prof = rb_tot_usd * (w_mult - 1.0)
                end_part_rs = f" · <b>Ends</b> {end_str}" if end_str else ""
                rs_bar = f"<code>{_prob_bar(w_avg_px, width=5)}</code>"
                sn_rows = [b for b in rb_rows if b.get("role") == "sniper"]
                fr_rows = [b for b in rb_rows if b.get("role") == "fresh"]
                sn_lead = sn_rows[-1] if sn_rows else rb_rows[-1]
                fr_lead = fr_rows[-1] if fr_rows else rb_rows[0]
                sn_pnl = float(sn_lead.get("pnl") or 0.0)
                sn_pnl_s = f" (+{_fmt_usd(sn_pnl)})" if sn_pnl >= 1_000.0 else ""
                rs_bq = [
                    f"<b>{safe_out}</b> {rs_bar} <code>{_fmt_usd(rb_tot_usd)}</code> @ <code>{int(round(w_avg_px * 100.0))}¢</code> → <code>{w_mult:.2f}×</code>",
                    f"<b>Profit</b> <code>+{_fmt_usd(w_prof)}</code>{end_part_rs}",
                    f"↳ 🎯 <b>{html.escape(str(sn_lead.get('name') or _short_addr(str(sn_lead.get('wallet') or ''))))}</b> <code>{_fmt_usd(float(sn_lead.get('usd') or 0.0))}</code>{sn_pnl_s}",
                    f"↳ 🕵️ <b>{html.escape(str(fr_lead.get('name') or _short_addr(str(fr_lead.get('wallet') or ''))))}</b> <code>{_fmt_usd(float(fr_lead.get('usd') or 0.0))}</code> (fresh)",
                ]
                if thin_warn:
                    rs_bq.append("⚠️ <b>Thin book</b>")
                elif fill_tag:
                    rs_bq.append(html.escape(fill_tag))
                rs_text = (
                    f"⚡ <b>RESONANCE · SNIPER + FRESH</b> · <code>PM</code> · <i>{badge}</i>\n"
                    f"<b>{safe_title}</b>\n"
                    "<blockquote>" + "\n".join(rs_bq) + "</blockquote>"
                )
                rs_row = [{"text": "Market", "url": pm_url}]
                rs_cb = encode_pm_odds_callback(item["token_id"], w_avg_px)
                if rs_cb:
                    rs_row.append({"text": "🔄 Live Odds", "callback_data": rs_cb})
                rs_kb = {"inline_keyboard": [rs_row]}
                rs_png = None
                try:
                    if pm_series_pts:
                        rs_png = await asyncio.to_thread(
                            render_pm_odds_card_png, item["title"], out_label, pm_series_pts,
                            entry_px=w_avg_px, bet_usd=rb_tot_usd, badge="RESONANCE",
                            trader_tag=f"{len(rb_rows)} wallets", fill_tag=fill_tag, ends_tag=ends_tag,
                            liq_usd=mkt_liq, vol24_usd=mkt_vol24, interval_label=pm_series_iv,
                        )
                except Exception:
                    rs_png = None
                rs_targets = await _send_macro_card(send_fn, client, cfg, PM_TOPIC_SLOT, rs_text, reply_markup=rs_kb, disable_notification=False, photo_bytes=rs_png)
                rs_sn_usd = float(sn_lead.get("usd") or 0.0)
                rs_sn_px = max(0.01, float(sn_lead.get("px") or w_avg_px))
                rs_sn_shares = rs_sn_usd / rs_sn_px if rs_sn_usd > 0.0 else 0.0
                self._record_pm_tracked_bet(
                    rs_targets,
                    kind="resonance",
                    cond_id=cond_id,
                    token_id=item["token_id"],
                    wallet=str(sn_lead.get("wallet") or wallet),
                    trader_name=str(sn_lead.get("name") or trader_name),
                    outcome=outcome,
                    entry_px=w_avg_px,
                    usd=rb_tot_usd,
                    shares=rs_sn_shares,
                    title=item["title"],
                    slug=ev_slug,
                    now=now,
                )
                rs_ch = _extract_primary_msg_target(rs_targets)
                if rs_ch is not None:
                    rs_rec = self.pm_tracked_bets.get(f"{rs_ch[0]}:{rs_ch[1]}")
                    fr_lead_rec = next((b for b in rb_rows if str(b.get("wallet") or "").lower() != str(sn_lead.get("wallet") or "").lower()), None)
                    if isinstance(rs_rec, dict) and isinstance(fr_lead_rec, dict):
                        fr_u = float(fr_lead_rec.get("usd") or 0.0)
                        fr_p = max(0.01, float(fr_lead_rec.get("px") or w_avg_px))
                        rs_rec["secondary_wallet"] = str(fr_lead_rec.get("wallet") or "").lower()
                        rs_rec["secondary_usd"] = round(fr_u, 2)
                        rs_rec["secondary_shares"] = round(fr_u / fr_p, 4) if fr_u > 0.0 else 0.0
                alerts_sent += 1
                continue

            # WHALE CLUSTER (2+ distinct non-MM wallets >= $35K in 2h)
            if side == "BUY" and cluster_fired:
                cl_rows = self.pm_recent_buys.get(cl_key) or []
                cl_tot_usd = sum(float(b.get("usd") or 0.0) for b in cl_rows)
                self.cooldowns[f"pm_cluster:{cl_key}"] = now
                w_avg_px = max(
                    0.01,
                    min(0.99, sum(float(b["px"]) * float(b["usd"]) for b in cl_rows) / max(cl_tot_usd, 1.0)),
                )
                w_mult = 1.0 / w_avg_px
                w_prof = cl_tot_usd * (w_mult - 1.0)
                cl_dir_line, _ = _pm_bet_direction_line(outcome, w_avg_px, side="BUY")
                who_bits = [
                    f"{html.escape(str(b.get('name') or _short_addr(str(b.get('wallet') or ''))))} ({_fmt_usd(float(b['usd']))})"
                    for b in cl_rows[-4:]
                ]
                end_part_cl = f" · <b>Ends</b> {end_str}" if end_str else ""
                cl_bar = f"<code>{_prob_bar(w_avg_px, width=5)}</code>"
                cl_bq = [
                    f"<b>{safe_out}</b> {cl_bar} <code>{_fmt_usd(cl_tot_usd)}</code> @ <code>{int(round(w_avg_px * 100.0))}¢</code> → <code>{w_mult:.2f}×</code>",
                    f"<b>Profit</b> <code>+{_fmt_usd(w_prof)}</code>{end_part_cl}",
                    f"↳ <b>{len(cl_rows)} wallets:</b> " + ", ".join(who_bits),
                ]
                if thin_warn:
                    cl_bq.append("⚠️ <b>Thin book</b>")
                elif fill_tag:
                    cl_bq.append(html.escape(fill_tag))

                cl_text = (
                    f"🔥 <b>WHALE CLUSTER</b> · <code>PM</code> · <i>{badge}</i>\n"
                    f"<b>{safe_title}</b>\n"
                    "<blockquote>" + "\n".join(cl_bq) + "</blockquote>"
                )
                cl_row = [{"text": "Market", "url": pm_url}]
                cl_cb = encode_pm_odds_callback(item["token_id"], w_avg_px)
                if cl_cb:
                    cl_row.append({"text": "🔄 Live Odds", "callback_data": cl_cb})
                cl_kb = {"inline_keyboard": [cl_row]}
                cl_png = None
                try:
                    if pm_series_pts:
                        cl_png = await asyncio.to_thread(
                            render_pm_odds_card_png, item["title"], out_label, pm_series_pts,
                            entry_px=w_avg_px, bet_usd=cl_tot_usd, badge="WHALE CLUSTER",
                            trader_tag=f"{len(cl_rows)} whales", fill_tag=fill_tag, ends_tag=ends_tag,
                            liq_usd=mkt_liq, vol24_usd=mkt_vol24, interval_label=pm_series_iv,
                        )
                except Exception:
                    cl_png = None
                cl_targets = await _send_macro_card(send_fn, client, cfg, PM_TOPIC_SLOT, cl_text, reply_markup=cl_kb, disable_notification=False, photo_bytes=cl_png)
                cl_lead = max(cl_rows, key=lambda b: float(b.get("usd") or 0.0)) if cl_rows else {}
                cl_lead_w = str(cl_lead.get("wallet") or wallet).lower()
                cl_lead_u = float(cl_lead.get("usd") or total_usd)
                cl_lead_px = max(0.01, float(cl_lead.get("px") or w_avg_px))
                self._record_pm_tracked_bet(
                    cl_targets,
                    kind="cluster",
                    cond_id=cond_id,
                    token_id=item["token_id"],
                    wallet=cl_lead_w,
                    trader_name=str(cl_lead.get("name") or f"{len(cl_rows)} whales"),
                    outcome=outcome,
                    entry_px=w_avg_px,
                    usd=cl_tot_usd,
                    shares=cl_lead_u / cl_lead_px,
                    title=item["title"],
                    slug=ev_slug,
                    now=now,
                )
                alerts_sent += 1
                continue

            mult = 1.0 / avg_px
            profit_usd = total_usd * (mult - 1.0)
            age_txt = _fmt_wallet_age_simple(wallet_age_sec)
            tr_lbl = "trade" if n_acts == 1 else "trades"

            def _fmt_pm_pnl_tag(pnl_val: float | None, r_pnl: int = 0) -> str:
                if pnl_val is None:
                    return ""
                pv = float(pnl_val)
                if abs(pv) < 100.0:
                    return ""
                sgn = "+" if pv >= 0.0 else "-"
                rk_s = f" (#{r_pnl})" if 1 <= r_pnl <= 10_000 else ""
                return f"PnL <b>{sgn}{_fmt_usd(abs(pv))}</b>{rk_s}"

            pnl_tag = _fmt_pm_pnl_tag(all_time_pnl, rank_pnl)
            conv_short = f"{conviction_pct}% of wallet" if conviction_pct >= 20 else ""

            pm_wallet_q = quote(wallet, safe="")
            pm_arkm_suffix = (
                f' (<a href="https://intel.arkm.com/explorer/address/{pm_wallet_q}">ArkM</a>)'
                if (wallet and wallet.lower().startswith("0x") and len(wallet) == 42)
                else ""
            )
            pm_trader_lnk = f'<a href="{prof_url}">{safe_trader}</a>{pm_arkm_suffix}'
            # Compact, crystal-clear Header & Trader track-record line (shows real All-Time PnL!)
            if side == "SELL" and shark is not None:
                rank_v = int(shark.get("rank") or 0)
                pnl_v = float(shark.get("pnl") or 0.0)
                hdr = f"💰 <b>TOP SHARK EXIT</b> · <code>PM</code> · <i>{badge}</i>"
                player_line = f"{pm_trader_lnk} · Top-#{rank_v} (<b>+{_fmt_usd(pnl_v)}</b>)"
            elif is_insider:
                hdr = (
                    f"🕵️ <b>FRESH INSIDER · NICHE</b> · <code>PM</code> · <i>{badge}</i>"
                    if is_niche_insider
                    else f"🚨 <b>INSIDER ALERT</b> · <code>PM</code> · <i>{badge}</i>"
                )
                bits_p = [pm_trader_lnk]
                age_part = f", {age_txt}" if age_txt else ""
                bits_p.append(f"New wallet ({n_acts} {tr_lbl}{age_part})")
                if conviction_pct >= 75:
                    bits_p.append(f"<b>ALL-IN ({conviction_pct}%)</b>")
                elif conv_short:
                    bits_p.append(conv_short)
                if is_niche_insider and mkt_vol24 > 0.0:
                    bits_p.append(f"Mkt 24h <code>{_fmt_usd(mkt_vol24)}</code>")
                player_line = " · ".join(bits_p)
            elif is_niche_sniper:
                hdr = f"🎯 <b>NICHE SNIPER</b> · <code>PM</code> · <i>{badge}</i>"
                bits_p = [
                    pm_trader_lnk,
                    f"PnL <b>+{_fmt_usd(float(all_time_pnl or 0.0))}</b> (<b>{sniper_roi_pct:.0f}% ROI</b> · {n_mkts} mkts)",
                ]
                if conv_short:
                    bits_p.append(conv_short)
                player_line = " · ".join(bits_p)
            elif is_shark and shark is not None:
                rank_v = int(shark.get("rank") or 0)
                pnl_v = float(shark.get("pnl") or 0.0)
                hdr = f"🏆 <b>TOP SHARK</b> · <code>PM</code> · <i>{badge}</i>"
                bits_p = [pm_trader_lnk, f"Top-#{rank_v} (<b>+{_fmt_usd(pnl_v)}</b>)"]
                if conv_short:
                    bits_p.append(conv_short)
                player_line = " · ".join(bits_p)
            elif is_all_in:
                hdr = f"💎 <b>HIGH-CONVICTION BET</b> · <code>PM</code> · <i>{badge}</i>"
                bits_p = [pm_trader_lnk]
                if pnl_tag:
                    bits_p.append(pnl_tag)
                bits_p.append(f"<b>ALL-IN ({conviction_pct}% of wallet)</b>" if conviction_pct >= 75 else f"<b>{conviction_pct}% of wallet</b>")
                player_line = " · ".join(bits_p)
            else:
                hdr = f"🐋 <b>BIG POSITION</b> · <code>PM</code> · <i>{badge}</i>"
                bits_p = [pm_trader_lnk]
                if pnl_tag:
                    bits_p.append(pnl_tag)
                elif portfolio_usd >= 1_000.0:
                    bits_p.append(f"Wallet {_fmt_usd(portfolio_usd)}")
                if conv_short:
                    bits_p.append(conv_short)
                player_line = " · ".join(bits_p)

            end_part = f" · <b>Ends</b> {end_str}" if end_str else ""
            pm_bar = f"<code>{_prob_bar(avg_px, width=5)}</code>"
            if side == "SELL":
                bet_line = f"<b>Sold {safe_out}</b> {pm_bar} <code>{_fmt_usd(total_usd)}</code> @ <code>{int(round(avg_px * 100.0))}¢</code>"
                bq_lines = [bet_line, f"↳ {player_line}{end_part}"]
            else:
                pos_note = f" (pos <code>{_fmt_usd(market_pos_usd)}</code>)" if market_pos_usd >= total_usd * 1.35 else ""
                bq_lines = [
                    f"<b>{safe_out}</b> {pm_bar} <code>{_fmt_usd(total_usd)}</code> @ <code>{int(round(avg_px * 100.0))}¢</code> → <code>{mult:.2f}×</code>",
                    f"<b>Profit</b> <code>+{_fmt_usd(profit_usd)}</code>{pos_note}{end_part}",
                    f"↳ {player_line}",
                ]
            if thin_warn:
                bq_lines.append("⚠️ <b>Thin book</b>")
            elif fill_tag and side == "BUY":
                bq_lines.append(html.escape(fill_tag))

            text = (
                f"{hdr}\n<b>{safe_title}</b>\n"
                "<blockquote>" + "\n".join(bq_lines) + "</blockquote>"
            )
            pm_row = [{"text": "Market", "url": pm_url}]
            pm_cb = encode_pm_odds_callback(item["token_id"], avg_px) if side == "BUY" else ""
            if pm_cb:
                pm_row.append({"text": "🔄 Live Odds", "callback_data": pm_cb})
            kb = {"inline_keyboard": [pm_row]}
            pm_png = None
            try:
                if pm_series_pts and side == "BUY":
                    pm_badge = (
                        "FRESH INSIDER" if is_insider
                        else ("NICHE SNIPER" if is_niche_sniper else ("TOP SHARK" if is_shark else ("ALL-IN" if is_all_in else "BIG POSITION")))
                    )
                    pm_png = await asyncio.to_thread(
                        render_pm_odds_card_png, item["title"], out_label, pm_series_pts,
                        entry_px=avg_px, bet_usd=total_usd, badge=pm_badge,
                        trader_tag=trader_name[:20], fill_tag=fill_tag, ends_tag=ends_tag,
                        liq_usd=mkt_liq, vol24_usd=mkt_vol24, interval_label=pm_series_iv,
                    )
            except Exception:
                pm_png = None
            w_targets = await _send_macro_card(send_fn, client, cfg, PM_TOPIC_SLOT, text, reply_markup=kb, disable_notification=False, photo_bytes=pm_png)
            if side == "BUY":
                self._record_pm_tracked_bet(
                    w_targets,
                    kind="insider" if is_insider else ("niche_sniper" if is_niche_sniper else ("shark" if is_shark else ("conviction" if is_all_in else "big_pos"))),
                    cond_id=cond_id,
                    token_id=item["token_id"],
                    wallet=wallet,
                    trader_name=trader_name,
                    outcome=outcome,
                    entry_px=avg_px,
                    usd=total_usd,
                    shares=float(item["shares"]),
                    title=item["title"],
                    slug=ev_slug,
                    now=now,
                )
            alerts_sent += 1

        self.flush_if_dirty()

    async def _poll_polymarket(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        async def _fetch_page(offset: int) -> list[dict[str, Any]]:
            try:
                resp = await client.get(
                    PM_MARKETS_URL,
                    params={
                        "active": "true",
                        "closed": "false",
                        "order": "volume24hr",
                        "ascending": "false",
                        "limit": 100,
                        "offset": offset,
                    },
                    timeout=15.0,
                )
                if resp.status_code != 200:
                    logger.warning("Polymarket Gamma (offset=%d) HTTP %s", offset, resp.status_code)
                    return []
                data = resp.json()
                return data if isinstance(data, list) else []
            except Exception as exc:
                logger.warning("Polymarket Gamma (offset=%d) error: %s", offset, exc)
                return []

        page1, page2, page3 = await asyncio.gather(_fetch_page(0), _fetch_page(100), _fetch_page(200))
        markets = page1 + page2 + page3
        if not markets:
            return

        now = time.time()
        alerts_sent = 0
        seen_mids: set[str] = set()

        for m in markets:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip()
            if not mid or mid in seen_mids:
                continue
            seen_mids.add(mid)
            if _is_sports_market(m):
                continue
            question = str(m.get("question") or mid).strip()
            evs = m.get("events") or []
            ev_slug = ""
            if isinstance(evs, list) and evs and isinstance(evs[0], dict):
                ev_slug = str(evs[0].get("slug") or "").strip()
            slug = ev_slug or str(m.get("slug") or "").strip()
            if _is_crypto_price_ladder(question, slug):
                continue
            try:
                liq = float(m.get("liquidityNum") or 0.0)
                vol24 = float(m.get("volume24hr") or 0.0)
            except (TypeError, ValueError):
                continue
            raw_end = m.get("endDate")
            cond_id_m = str(m.get("conditionId") or "").strip()
            if cond_id_m:
                if len(self._pm_market_meta) > 600:
                    self._pm_market_meta.clear()
                self._pm_market_meta[cond_id_m] = {
                    "endDate": str(raw_end or ""),
                    "liq": liq,
                    "vol24": vol24,
                    "question": question,
                    "slug": slug,
                }
            if liq < PM_MIN_LIQ_USD or vol24 < PM_MIN_VOL24_USD:
                continue

            outcomes = _parse_json_list(m.get("outcomes"))
            prices = _parse_json_list(m.get("outcomePrices"))
            if len(prices) < 2:
                continue
            try:
                p0 = float(prices[0])
            except (TypeError, ValueError):
                continue
            if not (0.0 <= p0 <= 1.0):
                continue
            outcome_label = str(outcomes[0] if outcomes else "Yes").strip() or "Yes"
            is_under_24h = False
            hrs_left = 0.0
            is_expired_market = False
            if raw_end:
                try:
                    dt_e = datetime.fromisoformat(str(raw_end).replace("Z", "+00:00"))
                    if dt_e.tzinfo is None:
                        dt_e = dt_e.replace(tzinfo=timezone.utc)
                    hrs_left = (dt_e.timestamp() - now) / 3600.0
                    if hrs_left <= 0.0:
                        is_expired_market = True
                    else:
                        is_under_24h = hrs_left <= 24.0
                except Exception:
                    pass
            if is_expired_market:
                continue

            prev_rec = self.pm_snapshots.get(mid)
            if prev_rec is None:
                self.pm_snapshots[mid] = {"p": round(p0, 4), "ts": now, "hist": [[round(now, 1), round(p0, 4)]]}
                self._dirty = True
                continue

            hist = [
                [float(pt[0]), float(pt[1])]
                for pt in (prev_rec.get("hist") or [])
                if isinstance(pt, list) and len(pt) >= 2 and (now - float(pt[0])) <= 4200.0
            ]
            if not hist or (now - hist[-1][0]) >= 120.0:
                hist.append([round(now, 1), round(p0, 4)])
                if len(hist) > 30:
                    hist = hist[-30:]

            self.pm_snapshots[mid] = {"p": round(p0, 4), "ts": now, "hist": hist}
            self._dirty = True

            best_delta = 0.0
            best_ref_p = p0
            best_age = 0.0
            for pt_ts, pt_p in hist:
                age = now - pt_ts
                if 120.0 <= age <= 3900.0:
                    d = p0 - pt_p
                    if abs(d) > abs(best_delta):
                        best_delta = d
                        best_ref_p = pt_p
                        best_age = age

            min_req_delta = 0.12 if is_under_24h else PM_MIN_PROB_DELTA
            if abs(best_delta) < min_req_delta:
                continue
            if not ((0.05 <= p0 <= 0.95) or (0.05 <= best_ref_p <= 0.95)):
                continue

            cd_key = f"pm:{mid}"
            cid_cd_key = f"pm_cid:{cond_id_m}" if cond_id_m else ""
            recent_shocks = [float(t) for t in (self.pm_shock_count_24h.get(mid) or []) if (now - float(t)) <= 86400.0]
            if len(recent_shocks) >= PM_MAX_SHOCKS_24H:
                continue
            if self._on_cooldown(cd_key, 24 * 3600.0, now):
                continue
            if cid_cd_key and self._on_cooldown(cid_cd_key, 24 * 3600.0, now):
                continue

            if not slug or alerts_sent >= 3:
                continue

            ev_cd_key = f"pm_ev:{ev_slug or slug}"
            if self._on_cooldown(ev_cd_key, PM_EV_COOLDOWN_SEC, now):
                continue

            topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, PM_TOPIC_SLOT, PM_TOPIC_TITLE)
            if not topic_ok:
                continue

            self.cooldowns[cd_key] = now
            self.cooldowns[ev_cd_key] = now
            if cid_cd_key:
                self.cooldowns[cid_cd_key] = now
            self.pm_last_alert_prob[mid] = round(p0, 4)
            recent_shocks.append(now)
            self.pm_shock_count_24h[mid] = recent_shocks[-6:]
            self._dirty = True
            self.save(force=False)

            badge = _pm_category_badge(question, slug)
            up = best_delta > 0
            arrow = "⏰" if is_under_24h else "⚡"
            hdr_txt = "EXPIRY SHIFT" if is_under_24h else "BIG ODDS SHIFT"
            old_i = int(round(best_ref_p * 100.0))
            new_i = int(round(p0 * 100.0))
            diff_pct = new_i - old_i
            mins = max(1, int(round(best_age / 60.0)))
            bar = _prob_bar(p0, up=up, width=5)
            pm_url = f"https://polymarket.com/event/{quote(slug, safe='')}"
            safe_q = html.escape(question[:180])
            out_lbl = "YES" if outcome_label.lower() == "yes" else outcome_label[:24]
            safe_out = html.escape(out_lbl)
            dir_word = "Jumped" if up else "Dropped"
            end_str = _format_end_countdown(raw_end, now_ts=now) or html.escape(_format_end_date(raw_end))

            clob_ids = _parse_json_list(m.get("clobTokenIds"))
            tid0 = str(clob_ids[0]) if clob_ids else ""
            # Item #11 + #18: Dropped 2 unused 5s HTTP calls (_fetch_pm_24h_trend, _fetch_pm_holders_skew)
            clob_det = await _fetch_clob_details(client, tid0, outcome_label=out_lbl)
            tot_book = float((clob_det or {}).get("total_usd") or 0.0)
            spread_c = float((clob_det or {}).get("spread_c") or 0.0)
            thin_warn = (0.0 < tot_book < 1_500.0) or (spread_c >= 8.0)
            if thin_warn:
                continue

            bq_lines = [
                f"<b>{safe_out}</b> <code>{bar}</code> <code>{old_i}%→{new_i}%</code> (<code>{diff_pct:+d}%</code> · {mins}m)",
                f"<b>Vol</b> <code>{_fmt_usd(vol24)}</code>/24h · <b>Ends</b> {end_str}",
            ]

            text = (
                f"{arrow} <b>{hdr_txt}</b> · <code>PM</code> · <i>{badge}</i>\n"
                f"<b>{safe_q}</b>\n"
                "<blockquote>" + "\n".join(bq_lines) + "</blockquote>"
            )
            kb = {"inline_keyboard": [[{"text": "Market", "url": pm_url}]]}
            s_targets = await send_fn(client, cfg, PM_TOPIC_SLOT, text, reply_markup=kb, disable_notification=True)
            if cond_id_m:
                shift_outcome = outcome_label if up else (str(outcomes[1]) if len(outcomes) > 1 else "No")
                shift_entry_px = p0 if up else max(0.01, min(0.99, 1.0 - p0))
                self._record_pm_tracked_bet(
                    s_targets,
                    kind="shift",
                    cond_id=cond_id_m,
                    token_id=tid0,
                    wallet="",
                    trader_name="",
                    outcome=shift_outcome,
                    entry_px=shift_entry_px,
                    usd=0.0,
                    shares=0.0,
                    title=question,
                    slug=slug,
                    now=now,
                )
            alerts_sent += 1

        self.flush_if_dirty()

    def _record_pm_tracked_bet(
        self,
        targets: Any,
        *,
        kind: str,
        cond_id: str,
        token_id: str,
        wallet: str,
        trader_name: str,
        outcome: str,
        entry_px: float,
        usd: float,
        shares: float,
        title: str,
        slug: str,
        now: float,
    ) -> None:
        if not cond_id or not isinstance(targets, list) or not targets:
            return
        # Prefer forum group target (tuple with thread_id != None), else first target
        chosen = None
        for t in targets:
            if isinstance(t, (tuple, list)) and len(t) >= 2 and int(t[1] or 0) > 0:
                if len(t) >= 3 and t[2] is not None:
                    chosen = t
                    break
                if chosen is None:
                    chosen = t
        if chosen is None:
            return
        chat_id = str(chosen[0])
        msg_id = int(chosen[1])
        thread_id = int(chosen[2]) if (len(chosen) >= 3 and chosen[2] is not None) else None
        key = f"{chat_id}:{msg_id}"
        if key in self.pm_resolved_keys:
            return
        ts_rounded = round(float(now), 1)
        self.pm_tracked_bets[key] = {
            "chat_id": chat_id,
            "msg_id": msg_id,
            "kind": str(kind),
            "cond_id": str(cond_id),
            "token_id": str(token_id or ""),
            "wallet": str(wallet or "").lower(),
            "trader_name": str(trader_name or "")[:32],
            "outcome": str(outcome or "Yes"),
            "entry_px": round(max(0.01, min(0.99, float(entry_px))), 4),
            "usd": round(max(0.0, float(usd)), 2),
            "shares": round(max(0.0, float(shares)), 4),
            "title": str(title or "")[:120],
            "slug": str(slug or ""),
            "entry_ts": ts_rounded,
            "ts": ts_rounded,
            "milestones_sent": [],
            "player_exited": False,
            "resolved": False,
        }
        if len(self.pm_tracked_bets) > 60:
            ordered = sorted(
                self.pm_tracked_bets.items(),
                key=lambda kv: float(kv[1].get("entry_ts") or 0.0),
                reverse=True,
            )
            self.pm_tracked_bets = dict(ordered[:60])
        self._dirty = True
        self._emit_paper_event(
            {
                "type": "pm_open",
                "cond_id": str(cond_id),
                "token_id": str(token_id or ""),
                "outcome": str(outcome or "Yes"),
                "entry_px": float(entry_px),
                "kind": str(kind),
                "usd": float(usd),
                "title": str(title or "")[:120],
                "slug": str(slug or ""),
                "wallet": str(wallet or "").lower(),
                "trader_name": str(trader_name or "")[:32],
                "chat_id": chat_id,
                "msg_id": msg_id,
                "thread_id": thread_id,
            }
        )

    def get_open_pm_bets_deduped(self, limit: int = 4) -> list[dict[str, Any]]:
        if limit <= 0:
            return []
        open_bets = [
            dict(b)
            for b in self.pm_tracked_bets.values()
            if isinstance(b, dict) and not b.get("resolved")
        ]
        open_bets.sort(
            key=lambda b: (
                float(b.get("entry_ts") or b.get("ts") or 0.0),
                float(b.get("usd") or 0.0),
            ),
            reverse=True,
        )
        out: list[dict[str, Any]] = []
        seen_markets: set[str] = set()
        for b in open_bets:
            m_key = str(b.get("cond_id") or b.get("title") or "").strip().lower()
            if not m_key or m_key in seen_markets:
                continue
            seen_markets.add(m_key)
            out.append(b)
            if len(out) >= limit:
                break
        return out

    def get_pm_summary(self, days: int = 7) -> dict[str, Any]:
        cutoff = time.time() - max(1.0, float(days)) * 86400.0
        wins = 0
        losses = 0
        roi_sum = 0.0
        for row in self.pm_outcomes:
            if not isinstance(row, dict):
                continue
            if float(row.get("ts") or 0.0) < cutoff:
                continue
            if row.get("won"):
                wins += 1
            else:
                losses += 1
            roi_sum += float(row.get("roi_pct") or 0.0)
        tot = wins + losses
        return {
            "wins": wins,
            "losses": losses,
            "open": sum(1 for b in self.pm_tracked_bets.values() if not b.get("resolved")),
            "avg_roi": round(roi_sum / tot, 1) if tot > 0 else 0.0,
        }

    async def _poll_pm_outcomes(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        if not self.pm_tracked_bets:
            return
        now = time.time()
        unique_cids = list({str(b.get("cond_id") or "") for b in self.pm_tracked_bets.values() if b.get("cond_id") and not b.get("resolved")})
        if not unique_cids:
            return

        sem = asyncio.Semaphore(4)
        market_map: dict[str, dict[str, Any]] = {}

        async def _fetch_mkt(cid: str) -> None:
            async with sem:
                try:
                    r = await client.get(PM_MARKETS_URL, params={"condition_ids": cid, "limit": 1}, timeout=6.0)
                    if r.status_code == 200:
                        rows = r.json()
                        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                            market_map[cid] = rows[0]
                except Exception:
                    pass

        for ci in range(0, len(unique_cids), 20):
            await asyncio.gather(*(_fetch_mkt(c) for c in unique_cids[ci : ci + 20]))

        # Collect open wallet bets eligible for round-robin exit checks (age >= 3m)
        wallet_keys = [
            bk
            for bk, b in self.pm_tracked_bets.items()
            if (b.get("wallet") or b.get("secondary_wallet"))
            and not b.get("player_exited")
            and not b.get("resolved")
            and (now - float(b.get("entry_ts") or b.get("ts") or 0.0)) >= 180.0
        ]
        exit_check_keys: set[str] = set()
        if wallet_keys:
            start = self._pm_exit_cursor % len(wallet_keys)
            batch_n = min(12, len(wallet_keys))
            exit_check_keys = {wallet_keys[(start + i) % len(wallet_keys)] for i in range(batch_n)}
            self._pm_exit_cursor = (start + batch_n) % len(wallet_keys)

        any_resolved = False
        for bk in list(self.pm_tracked_bets.keys()):
            bet = self.pm_tracked_bets.get(bk)
            if not bet or bet.get("resolved"):
                continue
            cid = str(bet.get("cond_id") or "")
            m = market_map.get(cid)
            if not m:
                continue
            outcomes = _parse_json_list(m.get("outcomes"))
            prices = _parse_json_list(m.get("outcomePrices"))
            if not prices:
                continue
            is_closed = bool(m.get("closed"))
            parsed_prices: list[float] = []
            for p_raw in prices:
                try:
                    parsed_prices.append(float(p_raw))
                except (TypeError, ValueError):
                    continue
            px_sum = sum(parsed_prices)
            if px_sum <= 0.01:
                continue
            target_out = str(bet.get("outcome") or "Yes").strip().lower()
            idx = 0
            matched = False
            for i, o in enumerate(outcomes):
                if str(o or "").strip().lower() == target_out and i < len(prices):
                    idx = i
                    matched = True
                    break
            if not matched:
                if target_out == "no" and len(prices) > 1:
                    idx = 1
                else:
                    idx = 0
            try:
                cur_px = float(prices[idx])
            except (TypeError, ValueError):
                continue
            cur_px = max(0.0, min(1.0, cur_px))
            entry_px = max(0.01, float(bet.get("entry_px") or 0.5))
            usd = float(bet.get("usd") or 0.0)
            msg_id = int(bet.get("msg_id") or 0)
            if msg_id <= 0:
                continue
            entry_c = int(round(entry_px * 100.0))
            cur_c = int(round(cur_px * 100.0))
            mult = 1.0 / entry_px

            # 1. Final resolution (WON / LOST) — require actual settlement, not just mid-market/glitched price
            uma_resolved = str(m.get("umaResolutionStatus") or "").strip().lower() == "resolved"
            actually_resolved = is_closed or uma_resolved
            if actually_resolved:
                # Item #11: Close voided 50/50 markets immediately instead of re-polling for 90 days
                if 0.45 <= cur_px <= 0.55:
                    self.pm_resolved_keys[bk] = round(now, 1)
                    self.pm_tracked_bets.pop(bk, None)
                    self._dirty = True
                    continue
                if cur_px >= 0.95 or cur_px <= 0.05:
                    won = cur_px >= 0.50
                    self._emit_paper_event(
                        {
                            "type": "pm_tick",
                            "cond_id": cid,
                            "outcome": str(bet.get("outcome") or "Yes"),
                            "cur_px": 1.0 if won else 0.0,
                            "resolved_won": bool(won),
                        }
                    )
                    roi_pct = ((1.0 / entry_px) - 1.0) * 100.0 if won else -100.0
                    pnl_usd = usd * ((1.0 / entry_px) - 1.0) if won else -usd
                    bet_title_esc = html.escape(str(bet.get("title") or "")[:90])
                    bet_out_esc = html.escape(str(bet.get("outcome") or "").upper()[:12])
                    self.pm_outcomes.append(
                        {
                            "ts": round(now, 1),
                            "won": bool(won),
                            "roi_pct": round(roi_pct, 1),
                            "usd": round(usd, 1),
                            "kind": str(bet.get("kind") or ""),
                            "title": str(bet.get("title") or "")[:80],
                        }
                    )
                    self.pm_outcomes = self.pm_outcomes[-300:]
                    is_zero_shift = (str(bet.get("kind") or "") == "shift" and usd <= 0.0)
                    if not is_zero_shift:
                        if won:
                            profit_bit = f" · <code>+{_fmt_usd(pnl_usd)}</code>" if usd > 0.0 else ""
                            bet_bit = f" ({_fmt_usd(usd)})" if usd > 0.0 else ""
                            txt = (
                                f"✅ <b>RESOLVED · WON +{roi_pct:.0f}%</b>{profit_bit} · <b>{bet_out_esc}</b> @ <code>{entry_c}¢</code> ({mult:.2f}×){bet_bit}\n"
                                f"↳ {bet_title_esc}"
                            )
                        else:
                            loss_bit = f" · <code>-{_fmt_usd(usd)}</code>" if usd > 0.0 else ""
                            txt = (
                                f"✖️ <b>RESOLVED · LOST</b>{loss_bit} · <b>{bet_out_esc}</b> @ <code>{entry_c}¢</code>\n"
                                f"↳ {bet_title_esc}"
                            )
                        await send_fn(
                            client,
                            cfg,
                            PM_TOPIC_SLOT,
                            txt,
                            reply_to_message_id=msg_id,
                            disable_notification=True,
                        )
                    self.pm_resolved_keys[bk] = round(now, 1)
                    self.pm_tracked_bets.pop(bk, None)
                    self._dirty = True
                    any_resolved = True
                continue

            # 2. Profit milestones while open (+40% / +100% 2x) + silent ±12¢ odds shift reply
            self._emit_paper_event(
                {
                    "type": "pm_tick",
                    "cond_id": cid,
                    "outcome": str(bet.get("outcome") or "Yes"),
                    "cur_px": float(cur_px),
                    "resolved_won": None,
                }
            )
            roi_now = ((cur_px - entry_px) / entry_px) * 100.0
            ms_sent = list(bet.get("milestones_sent") or [])
            ms_fired_now = False
            if roi_now >= 100.0 and 100 not in ms_sent:
                ms_sent.extend([m_v for m_v in (40, 100) if m_v not in ms_sent])
                bet["milestones_sent"] = ms_sent
                ms_fired_now = True
                paper_pnl = usd * ((cur_px - entry_px) / entry_px)
                pnl_bit = f" · <code>+{_fmt_usd(paper_pnl)} paper</code>" if usd > 0.0 else ""
                txt = (
                    f"🚀 <b>DOUBLED (+{roi_now:.0f}%)</b> · <code>{entry_c}¢ → {cur_c}¢</code> ({cur_px / entry_px:.2f}×){pnl_bit}"
                )
                await send_fn(
                    client,
                    cfg,
                    PM_TOPIC_SLOT,
                    txt,
                    reply_to_message_id=msg_id,
                    disable_notification=True,
                )
                self._dirty = True
            elif roi_now >= 40.0 and 40 not in ms_sent:
                ms_sent.append(40)
                bet["milestones_sent"] = ms_sent
                ms_fired_now = True
                paper_pnl = usd * ((cur_px - entry_px) / entry_px)
                pnl_bit = f" · <code>+{_fmt_usd(paper_pnl)} paper</code>" if usd > 0.0 else ""
                txt = (
                    f"📈 <b>IN PROFIT (+{roi_now:.0f}%)</b> · <code>{entry_c}¢ → {cur_c}¢</code>{pnl_bit}"
                )
                await send_fn(
                    client,
                    cfg,
                    PM_TOPIC_SLOT,
                    txt,
                    reply_to_message_id=msg_id,
                    disable_notification=True,
                )
                self._dirty = True

            delta_c_now = cur_c - entry_c
            odds12_cd_key = f"pm_odds12:{cid}"
            if (
                not ms_fired_now
                and not ms_sent
                and not bet.get("odds_shift_12c_sent")
                and not self._on_cooldown(odds12_cd_key, 24 * 3600.0, now)
                and abs(delta_c_now) >= 12
                and str(bet.get("kind") or "") != "shift"
            ):
                self.cooldowns[odds12_cd_key] = now
                for _ob_k, _ob_v in self.pm_tracked_bets.items():
                    if isinstance(_ob_v, dict) and str(_ob_v.get("cond_id") or "").strip() == cid:
                        _ob_v["odds_shift_12c_sent"] = True
                bet["odds_shift_12c_sent"] = True
                self._dirty = True
                self.save(force=True)
                sh_ico = "📈" if delta_c_now > 0 else "📉"
                sh_txt = (
                    f"{sh_ico} <b>ODDS {delta_c_now:+d}¢</b> · <code>{entry_c}¢ → {cur_c}¢</code> ({roi_now:+.0f}%)"
                )
                await send_fn(
                    client,
                    cfg,
                    PM_TOPIC_SLOT,
                    sh_txt,
                    reply_to_message_id=msg_id,
                    disable_notification=True,
                )

            # 3. Player exited check using verified condition_id filter + truncation safety guard
            if bk in exit_check_keys:
                check_pairs: list[tuple[str, float]] = []
                w_pri = str(bet.get("wallet") or "").strip().lower()
                sh_pri = float(bet.get("shares") or 0.0)
                if w_pri and sh_pri > 0.0:
                    check_pairs.append((w_pri, sh_pri))
                w_sec = str(bet.get("secondary_wallet") or "").strip().lower()
                sh_sec = float(bet.get("secondary_shares") or 0.0)
                if w_sec and w_sec != w_pri and sh_sec > 0.0:
                    check_pairs.append((w_sec, sh_sec))
                b_tid = str(bet.get("token_id") or "").strip()
                cid_low = cid.lower()
                for w_chk, entry_shares in check_pairs:
                    if bet.get("player_exited"):
                        break
                    try:
                        rp = await client.get(
                            PM_POSITIONS_URL,
                            params={"user": w_chk, "condition_id": cid, "limit": 20},
                            timeout=5.0,
                        )
                        if rp.status_code == 200:
                            body_p = rp.json() or {}
                            pdata = body_p.get("data") if isinstance(body_p, dict) else (body_p if isinstance(body_p, list) else None)
                            pag = body_p.get("pagination") if isinstance(body_p, dict) else {}
                            if isinstance(pdata, list):
                                rem_shares = 0.0
                                for prow in pdata:
                                    if not isinstance(prow, dict):
                                        continue
                                    p_tid = str(prow.get("token_id") or prow.get("asset") or "").strip()
                                    p_cid = str(prow.get("condition_id") or prow.get("conditionId") or "").strip().lower()
                                    if p_cid and p_cid != cid_low:
                                        continue
                                    if not p_cid and b_tid and p_tid and p_tid != b_tid:
                                        continue
                                    p_out = str(prow.get("outcome") or "").strip().lower()
                                    raw_oi = prow.get("outcome_index") if prow.get("outcome_index") is not None else prow.get("outcomeIndex")
                                    try:
                                        p_oi = int(raw_oi) if raw_oi is not None else -1
                                    except (TypeError, ValueError):
                                        p_oi = -1
                                    is_match_out = (
                                        (b_tid and p_tid == b_tid)
                                        or p_out == target_out
                                        or (target_out == "yes" and p_oi == 0)
                                        or (target_out == "no" and p_oi == 1)
                                    )
                                    if is_match_out:
                                        try:
                                            sz_val = prow.get("current_size") if prow.get("current_size") is not None else prow.get("size")
                                            rem_shares += float(sz_val or 0.0)
                                        except (TypeError, ValueError):
                                            pass
                                # Safety guard: never fire false exit on truncated/paginated response
                                is_trunc = (len(pdata) >= 20) or bool((pag or {}).get("has_more"))
                                if rem_shares <= entry_shares * 0.25 and not (rem_shares <= 0.0 and is_trunc):
                                    bet["player_exited"] = True
                                    self._dirty = True
                                    est_roi = ((cur_px - entry_px) / entry_px) * 100.0
                                    est_pnl = usd * ((cur_px - entry_px) / entry_px)
                                    pnl_str = f"{'+' if est_pnl >= 0 else ''}{_fmt_usd(est_pnl)}"
                                    disp_tr = str(bet.get("trader_name") or _short_addr(w_chk)) if w_chk == w_pri else _short_addr(w_chk)
                                    safe_tr = html.escape(disp_tr[:32])
                                    is_sniper_kind = str(bet.get("kind") or "") in ("niche_sniper", "insider", "resonance")
                                    ex_hdr = "SNIPER OUT" if is_sniper_kind else "PLAYER EXITED"
                                    ex_quiet = True if not is_sniper_kind else ((now - float(bet.get("entry_ts") or now)) > 24 * 3600.0)
                                    txt = (
                                        f"🚪 <b>{ex_hdr} · {est_roi:+.0f}%</b> (<code>~{pnl_str}</code>) · "
                                        f"<b>{safe_tr}</b> trimmed ≥75% @ <code>{cur_c}¢</code> (entry <code>{entry_c}¢</code>)"
                                    )
                                    await send_fn(
                                        client,
                                        cfg,
                                        PM_TOPIC_SLOT,
                                        txt,
                                        reply_to_message_id=msg_id,
                                        disable_notification=ex_quiet,
                                    )
                                    self._emit_paper_event(
                                        {
                                            "type": "pm_sniper_out",
                                            "cond_id": cid,
                                            "outcome": str(bet.get("outcome") or "Yes"),
                                            "sell_px": float(cur_px),
                                            "trader_name": str(bet.get("trader_name") or ""),
                                        }
                                    )
                    except Exception:
                        pass

        if any_resolved:
            self.save(force=True)
        else:
            self.flush_if_dirty()

    async def _arb_rpc_post(
        self,
        client: httpx.AsyncClient,
        method: str,
        params: list[Any],
    ) -> Any:
        urls: list[str] = []
        env_arb = os.getenv("ARB_RPC_URL", "").strip()
        if env_arb:
            urls.append(env_arb)
        pn_tok = os.getenv("PUBLICNODE_TOKEN", "").strip()
        for base in DEFAULT_ARB_RPCS:
            u = f"{base}/{pn_tok}" if (pn_tok and "publicnode.com" in base and not base.endswith(pn_tok)) else base
            if u not in urls:
                urls.append(u)
        for u in urls:
            try:
                r = await client.post(
                    u,
                    json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
                    timeout=12.0,
                )
                if r.status_code != 200:
                    continue
                data = r.json()
                if isinstance(data, dict) and "result" in data and not data.get("error"):
                    return data["result"]
            except Exception as exc:
                logger.debug("ARB RPC %s (%s) err: %s", method, u[:36], exc)
        return None

    async def _ensure_hl_coin_markets(self, client: httpx.AsyncClient) -> dict[str, CoinMarketInfo]:
        now = time.time()
        if self._hl_coin_markets and (now - self._hl_coin_markets_ts) < 300.0:
            return self._hl_coin_markets
        try:
            r = await client.post(HL_INFO_URL, json={"type": "metaAndAssetCtxs"}, timeout=10.0)
            if r.status_code == 200:
                parsed = parse_meta_and_asset_ctxs(r.json())
                if parsed:
                    self._hl_coin_markets = parsed
                    self._hl_coin_markets_ts = now
        except Exception as exc:
            logger.debug("HL coin_markets fetch err: %s", exc)
        return self._hl_coin_markets

    async def _profile_hl_depositor(
        self,
        client: httpx.AsyncClient,
        dep: AggregatedDepositor,
        coin_markets: dict[str, CoinMarketInfo],
        *,
        now_ts: int,
    ) -> tuple[WalletForensicResult | None, list[dict[str, Any]]]:
        addr = dep.wallet.lower()

        async def _hl_post(body: dict[str, Any]) -> Any:
            try:
                r = await client.post(HL_INFO_URL, json=body, timeout=10.0)
                if r.status_code == 200:
                    return r.json()
            except Exception:
                return None
            return None

        ch_state, spot_state, fills_raw, ledger_raw = await asyncio.gather(
            _hl_post({"type": "clearinghouseState", "user": addr}),
            _hl_post({"type": "spotClearinghouseState", "user": addr}),
            _hl_post({"type": "userFills", "user": addr}),
            _hl_post({"type": "userNonFundingLedgerUpdates", "user": addr, "startTime": 0}),
        )
        if not isinstance(ch_state, dict):
            return None, []
        spot_usdc = 0.0
        if isinstance(spot_state, dict):
            for b in (spot_state.get("balances") or []):
                if isinstance(b, dict) and str(b.get("coin") or "").upper() == "USDC":
                    try:
                        spot_usdc += float(b.get("total") or 0.0)
                    except (TypeError, ValueError):
                        pass
        fills = [f for f in fills_raw if isinstance(f, dict)] if isinstance(fills_raw, list) else []
        ledger = [x for x in ledger_raw if isinstance(x, dict)] if isinstance(ledger_raw, list) else []
        res = classify_hl_wallet(
            dep,
            ch_state,
            fills,
            ledger,
            coin_markets=coin_markets,
            spot_usdc=spot_usdc,
            now_ts=now_ts,
            scan_hours=2.0,
        )
        return res, ledger

    async def _emit_hl_fresh_result(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
        res: WalletForensicResult,
        coin_markets: dict[str, CoinMarketInfo],
        *,
        now: float,
        badge: str = "",
        armed_delay_min: float | None = None,
    ) -> bool:
        should, _is_apex = qualifies_hl_fresh_insider_alert(res)
        if not should:
            return False
        addr = res.wallet.lower()
        coin = res.top_coin.upper()
        side = res.top_direction.upper()
        top_pos = next(
            (p for p in (res.positions or []) if p.coin.upper() == coin),
            res.positions[0] if res.positions else None,
        )
        ntl = float(res.top_notional_usd or (top_pos.notional_usd if top_pos else 0.0))
        ent_px = float(top_pos.entry_px or 0.0) if top_pos else 0.0
        lev_v = int(top_pos.leverage or 1) if top_pos else 1

        # Record into 4h fresh cluster bucket
        ck = f"{coin}:{side}"
        bucket = [
            e for e in (self.hl_recent_fresh_entries.get(ck) or [])
            if isinstance(e, dict) and (now - float(e.get("ts") or 0.0)) <= HL_FRESH_CLUSTER_WINDOW_SEC
        ]
        if not any(str(e.get("addr") or "").lower() == addr for e in bucket):
            bucket.append(
                {
                    "addr": addr,
                    "notional": round(ntl, 2),
                    "deposit_usd": round(float(res.deposit_usd or 0.0), 2),
                    "source": str(res.source or "arb_bridge2"),
                    "ts": round(now, 1),
                }
            )
        self.hl_recent_fresh_entries[ck] = bucket[-10:]
        self._dirty = True

        topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
        if not topic_ok:
            return False

        total_ntl = sum(float(e.get("notional") or 0.0) for e in bucket)
        is_alt = coin not in MAJOR_COINS
        min_cluster_usd = HL_FRESH_CLUSTER_ALT_MIN_USD if is_alt else HL_FRESH_CLUSTER_MAJOR_MIN_USD
        if len(bucket) >= 2 and total_ntl >= min_cluster_usd and not self._on_cooldown(f"hl_fcl:{ck}", HL_POS_COOLDOWN_SEC, now):
            self.cooldowns[f"hl_fcl:{ck}"] = now
            self.cooldowns[f"hl_fr:{addr}:{coin}"] = now
            self.cooldowns[f"hl_frc:{coin}:{side}"] = now
            oi_u = float(coin_markets[coin].open_interest_usd) if coin in coin_markets else 0.0
            cl_txt, cl_kb = format_hl_fresh_cluster_card(coin, side, bucket, oi_usd=oi_u)
            cl_f_png = None
            try:
                cl_f_c, cl_f_tf = await self._fetch_hl_candles_adaptive(client, coin, badge="FRESH CLUSTER", notional_usd=total_ntl)
                if cl_f_c:
                    cl_f_png = await asyncio.to_thread(
                        render_hl_perp_card_png, coin, side, cl_f_c,
                        entry_px=(ent_px if ent_px > 0.0 else cl_f_c[-1][4]),
                        cur_px=float(self._hl_mark_prices.get(coin) or cl_f_c[-1][4]),
                        notional_usd=total_ntl, leverage=lev_v,
                        badge="FRESH CLUSTER",
                        tf_label=cl_f_tf,
                    )
            except Exception:
                cl_f_png = None
            cl_targets = await _send_macro_card(send_fn, client, cfg, HL_TOPIC_SLOT, cl_txt, reply_markup=cl_kb, photo_bytes=cl_f_png)
            cl_lead = max(bucket, key=lambda e: float(e.get("notional") or 0.0)) if bucket else {}
            cl_lead_addr = str(cl_lead.get("addr") or addr).strip().lower()
            self._record_hl_tracked_alert(
                addr=cl_lead_addr,
                whale_name=f"Fresh {_short_addr(cl_lead_addr)}",
                coin=coin,
                side=side,
                entry_px=ent_px,
                notional=total_ntl,
                lev=lev_v,
                targets=cl_targets,
                now=now,
                setup="fresh_cluster",
            )
            logger.info("🔥 HL FRESH INSIDER CLUSTER: %s %s (%d wallets, %s)", coin, side, len(bucket), _fmt_usd(total_ntl))
            return True

        w_cd = f"hl_fr:{addr}:{coin}"
        c_cd = f"hl_frc:{coin}:{side}"
        if self._on_cooldown(w_cd, HL_FRESH_COOLDOWN_SEC, now) or self._on_cooldown(c_cd, HL_FRESH_COIN_COOLDOWN_SEC, now):
            return False
        self.cooldowns[w_cd] = now
        self.cooldowns[c_cd] = now
        bias_ln = self._format_hl_bias_line(coin)
        txt, kb = format_hl_fresh_insider_card(res, badge=badge, armed_delay_min=armed_delay_min, bias_line=bias_ln)
        fr_png = None
        try:
            fr_badge = badge or res.verdict.replace("_", " ")
            fr_candles, fr_tf = await self._fetch_hl_candles_adaptive(client, coin, badge=fr_badge, notional_usd=ntl)
            if fr_candles:
                fr_liq_px = float(getattr(top_pos, "liq_px", 0.0) or 0.0) if top_pos else 0.0
                fr_oi_pct = float(res.top_oi_impact_pct or 0.0)
                fr_png = await asyncio.to_thread(
                    render_hl_perp_card_png, coin, side, fr_candles,
                    entry_px=(ent_px if ent_px > 0.0 else fr_candles[-1][4]),
                    cur_px=float(self._hl_mark_prices.get(coin) or fr_candles[-1][4]),
                    liq_px=fr_liq_px, notional_usd=ntl, leverage=lev_v,
                    badge=fr_badge,
                    oi_pct=(fr_oi_pct if fr_oi_pct > 0.0 else None),
                    bias_text=(re.sub(r"<[^>]+>", "", bias_ln).strip() if bias_ln else ""),
                    tf_label=fr_tf,
                )
        except Exception:
            fr_png = None
        targets = await _send_macro_card(send_fn, client, cfg, HL_TOPIC_SLOT, txt, reply_markup=kb, photo_bytes=fr_png)
        _fr_setup_raw = str(badge or res.verdict or "fresh_insider").strip().lower()
        _fr_setup = (
            "armed_fresh" if "armed" in _fr_setup_raw
            else ("dormant_insider" if "dormant" in _fr_setup_raw else "fresh_insider")
        )
        self._record_hl_tracked_alert(
            addr=addr,
            whale_name=f"Fresh {_short_addr(addr)}",
            coin=coin,
            side=side,
            entry_px=ent_px,
            notional=ntl,
            lev=lev_v,
            targets=targets,
            now=now,
            setup=_fr_setup,
        )
        logger.info("🕵️ HL %s: %s %s %s (%s)", badge or res.verdict, coin, side, _fmt_usd(ntl), _short_addr(addr))
        return True

    async def _poll_hl_fresh_insiders(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        now = time.time()
        now_i = int(now)
        blk_hex = await self._arb_rpc_post(client, "eth_blockNumber", [])
        latest_blk = int(blk_hex, 16) if isinstance(blk_hex, str) and blk_hex.startswith("0x") else 0
        if latest_blk <= 0:
            return

        # Cold-start safety: record watermarks and emit 0 alerts
        if self.hl_bridge_last_block <= 0:
            self.hl_bridge_last_block = latest_blk
            if self.hl_relay_last_ts <= 0:
                self.hl_relay_last_ts = now_i
            self._dirty = True
            return

        raw_bridge_events: list[Any] = []
        from_blk = max(self.hl_bridge_last_block + 1, latest_blk - HL_BRIDGE_MAX_CATCHUP_BLOCKS)
        if from_blk <= latest_blk:
            logs = await self._arb_rpc_post(
                client,
                "eth_getLogs",
                [
                    {
                        "address": ARB_NATIVE_USDC_ADDR,
                        "fromBlock": hex(from_blk),
                        "toBlock": hex(latest_blk),
                        "topics": [ERC20_TRANSFER_TOPIC0, None, HL_BRIDGE2_TOPIC],
                    }
                ],
            )
            if isinstance(logs, list):
                for lg in logs:
                    ev = decode_usdc_transfer_log(lg) if isinstance(lg, dict) else None
                    if ev is not None:
                        raw_bridge_events.append(ev)
                self.hl_bridge_last_block = latest_blk
                self._dirty = True

        depositors: list[AggregatedDepositor] = aggregate_deposits(
            raw_bridge_events, min_deposit_usd=HL_FRESH_MIN_DEPOSIT_USD
        )

        # Source B: Known Relay / Bridge Solvers outgoing HL sends
        if self.hl_relay_last_ts <= 0:
            self.hl_relay_last_ts = now_i
            self._dirty = True
        else:
            solvers = list(HL_KNOWN_BRIDGE_SOLVERS) + [s for s in self.hl_known_solvers if s not in HL_KNOWN_BRIDGE_SOLVERS]
            relay_start_ts = max(0, self.hl_relay_last_ts - 60)
            max_relay_ts = self.hl_relay_last_ts
            relay_by_dst: dict[str, dict[str, Any]] = {}
            for solver in solvers[:5]:
                try:
                    rr = await client.post(
                        HL_INFO_URL,
                        json={"type": "userNonFundingLedgerUpdates", "user": solver, "startTime": relay_start_ts * 1000},
                        timeout=10.0,
                    )
                    if rr.status_code != 200:
                        continue
                    l_rows = rr.json()
                    if not isinstance(l_rows, list):
                        continue
                except Exception:
                    continue
                for s in extract_outgoing_hl_sends(solver, l_rows, since_ts=relay_start_ts):
                    ts_s = int(s.get("timestamp") or 0)
                    if ts_s > max_relay_ts:
                        max_relay_ts = ts_s
                    dst = str(s.get("destination") or "").lower()
                    amt = float(s.get("amount_usd") or 0.0)
                    if not dst or amt <= 0.0:
                        continue
                    ent = relay_by_dst.setdefault(dst, {"amt": 0.0, "cnt": 0, "ts": [], "via": solver})
                    ent["amt"] += amt
                    ent["cnt"] += 1
                    ent["ts"].append(ts_s)
            if max_relay_ts > self.hl_relay_last_ts:
                self.hl_relay_last_ts = max_relay_ts
                self._dirty = True
            for dst, info in sorted(relay_by_dst.items(), key=lambda kv: -kv[1]["amt"]):
                if info["amt"] >= HL_FRESH_MIN_DEPOSIT_USD:
                    depositors.append(
                        AggregatedDepositor(
                            wallet=dst,
                            total_deposit_usd=round(float(info["amt"]), 2),
                            deposit_count=int(info["cnt"]),
                            first_deposit_ts=min(info["ts"]),
                            last_deposit_ts=max(info["ts"]),
                            source="relay_send",
                            via_wallet=str(info["via"]),
                        )
                    )

        if not depositors:
            return

        top40_set = {str(w.get("addr") or "").strip().lower() for w in self.hl_whales if isinstance(w, dict)}
        seen_batch: set[str] = set()
        queue: list[AggregatedDepositor] = []
        for dep in depositors:
            wl = dep.wallet.lower()
            if wl in seen_batch or wl in top40_set or wl in self.hl_armed_wallets:
                continue
            if (now - float(self._hl_fresh_profiled_ts.get(wl) or 0.0)) < 600.0:
                continue
            seen_batch.add(wl)
            queue.append(dep)
            if len(queue) >= 12:
                break
        if not queue:
            return

        coin_markets = await self._ensure_hl_coin_markets(client)
        sem = asyncio.Semaphore(4)

        async def _prof_task(dep: AggregatedDepositor) -> tuple[AggregatedDepositor, WalletForensicResult | None, list[dict[str, Any]]]:
            async with sem:
                res, ledger = await self._profile_hl_depositor(client, dep, coin_markets, now_ts=now_i)
                return dep, res, ledger

        prof_rows = await asyncio.gather(*(_prof_task(d) for d in queue), return_exceptions=True)
        hop_queue: list[AggregatedDepositor] = []
        alerts_sent = 0

        for item in prof_rows:
            if not isinstance(item, tuple):
                continue
            dep, res, ledger = item
            wl = dep.wallet.lower()
            self._hl_fresh_profiled_ts[wl] = now
            if res is None:
                continue
            if res.verdict == "BRIDGE_SOLVER":
                if wl not in HL_KNOWN_BRIDGE_SOLVERS and wl not in self.hl_known_solvers:
                    self.hl_known_solvers.append(wl)
                    self.hl_known_solvers = self.hl_known_solvers[-20:]
                    self._dirty = True
                sends = extract_outgoing_hl_sends(wl, ledger, since_ts=now_i - 1800)
                by_dst_s: dict[str, list[dict[str, Any]]] = {}
                for s in sends:
                    by_dst_s.setdefault(s["destination"], []).append(s)
                for dst, s_items in sorted(by_dst_s.items(), key=lambda kv: -sum(x["amount_usd"] for x in kv[1])):
                    amt_s = sum(x["amount_usd"] for x in s_items)
                    if amt_s >= HL_FRESH_MIN_DEPOSIT_USD and dst not in seen_batch and dst not in top40_set and dst not in self.hl_armed_wallets:
                        seen_batch.add(dst)
                        ts_l = [x["timestamp"] for x in s_items]
                        hop_queue.append(
                            AggregatedDepositor(
                                wallet=dst,
                                total_deposit_usd=round(amt_s, 2),
                                deposit_count=len(s_items),
                                first_deposit_ts=min(ts_l),
                                last_deposit_ts=max(ts_l),
                                source="relay_send",
                                via_wallet=wl,
                            )
                        )
                continue

            if dep.source == "arb_bridge2" and not res.positions:
                sends = extract_outgoing_hl_sends(wl, ledger, since_ts=now_i - 1800)
                if sends:
                    by_dst_f: dict[str, list[dict[str, Any]]] = {}
                    for s in sends:
                        by_dst_f.setdefault(s["destination"], []).append(s)
                    tot_sent = sum(s["amount_usd"] for s in sends)
                    if tot_sent >= dep.total_deposit_usd * 0.5 and len(by_dst_f) <= 4:
                        for dst, f_items in sorted(by_dst_f.items(), key=lambda kv: -sum(x["amount_usd"] for x in kv[1])):
                            amt_f = sum(x["amount_usd"] for x in f_items)
                            if amt_f >= HL_FRESH_MIN_DEPOSIT_USD and dst not in seen_batch and dst not in top40_set and dst not in self.hl_armed_wallets:
                                seen_batch.add(dst)
                                ts_l = [x["timestamp"] for x in f_items]
                                hop_queue.append(
                                    AggregatedDepositor(
                                        wallet=dst,
                                        total_deposit_usd=round(amt_f, 2),
                                        deposit_count=len(f_items),
                                        first_deposit_ts=min(ts_l),
                                        last_deposit_ts=max(ts_l),
                                        source="hl_forward",
                                        via_wallet=wl,
                                        via_dormancy_days=res.prior_dormancy_days,
                                    )
                                )
                        continue

            if res.verdict == "ARMED_FRESH":
                self.hl_armed_wallets[wl] = {
                    "armed_ts": round(now, 1),
                    "expires_at": round(now + HL_ARMED_WATCH_TTL_SEC, 1),
                    "deposit_usd": round(float(res.deposit_usd or 0.0), 2),
                    "idle_usdc": round(float(res.idle_usdc or 0.0), 2),
                    "source": str(res.source or "arb_bridge2"),
                    "via_wallet": str(res.via_wallet or ""),
                    "is_dormant": bool(res.is_dormant_reawakened),
                    "prior_dormancy_days": float(res.prior_dormancy_days or 0.0),
                    "account_age_hours": res.account_age_hours,
                    "total_fills": int(res.total_fills or 0),
                }
                self._dirty = True
                logger.info("🎯 HL ARMED_FRESH queued silently: %s (%s via %s)", _short_addr(wl), _fmt_usd(res.deposit_usd), _hl_fresh_route_label(res.source))
            elif alerts_sent < 3:
                sent_ok = await self._emit_hl_fresh_result(client, cfg, group_ui, send_fn, res, coin_markets, now=now)
                if sent_ok:
                    alerts_sent += 1

        if hop_queue and alerts_sent < 3:
            hop_rows = await asyncio.gather(*(_prof_task(d) for d in hop_queue[:4]), return_exceptions=True)
            for item in hop_rows:
                if not isinstance(item, tuple):
                    continue
                _dep, res, _ledger = item
                if res is None:
                    continue
                wl = res.wallet.lower()
                self._hl_fresh_profiled_ts[wl] = now
                if res.verdict == "ARMED_FRESH":
                    self.hl_armed_wallets[wl] = {
                        "armed_ts": round(now, 1),
                        "expires_at": round(now + HL_ARMED_WATCH_TTL_SEC, 1),
                        "deposit_usd": round(float(res.deposit_usd or 0.0), 2),
                        "idle_usdc": round(float(res.idle_usdc or 0.0), 2),
                        "source": str(res.source or "hl_forward"),
                        "via_wallet": str(res.via_wallet or ""),
                        "is_dormant": bool(res.is_dormant_reawakened),
                        "prior_dormancy_days": float(res.prior_dormancy_days or 0.0),
                        "account_age_hours": res.account_age_hours,
                        "total_fills": int(res.total_fills or 0),
                    }
                    self._dirty = True
                elif alerts_sent < 3:
                    sent_ok = await self._emit_hl_fresh_result(client, cfg, group_ui, send_fn, res, coin_markets, now=now)
                    if sent_ok:
                        alerts_sent += 1

    async def _poll_hl_armed_wallets(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        now = time.time()
        for wk in [k for k, v in self.hl_armed_wallets.items() if float((v or {}).get("expires_at") or 0.0) <= now]:
            self.hl_armed_wallets.pop(wk, None)
            self._dirty = True
        if not self.hl_armed_wallets:
            return

        coin_markets = await self._ensure_hl_coin_markets(client)
        targets = list(self.hl_armed_wallets.items())[:15]
        sem = asyncio.Semaphore(4)

        async def _check_one(addr: str, meta: dict[str, Any]) -> tuple[str, dict[str, Any], dict[str, Any] | None]:
            async with sem:
                try:
                    r = await client.post(
                        HL_INFO_URL,
                        json={"type": "clearinghouseState", "user": addr},
                        timeout=8.0,
                    )
                    if r.status_code == 200 and isinstance(r.json(), dict):
                        return addr, meta, r.json()
                except Exception:
                    pass
                return addr, meta, None

        rows = await asyncio.gather(*(_check_one(a, m) for a, m in targets), return_exceptions=True)
        for item in rows:
            if not isinstance(item, tuple):
                continue
            addr, meta, ch_state = item
            if not isinstance(ch_state, dict):
                continue
            positions = parse_perp_positions(ch_state, coin_markets=coin_markets)
            if not (1 <= len(positions) <= 2):
                continue
            total_ntl = sum(p.notional_usd for p in positions)
            top_pos = positions[0]
            top_pct = (top_pos.notional_usd / total_ntl * 100.0) if total_ntl > 0.0 else 0.0
            if top_pct < 70.0:
                continue
            verdict = "DORMANT_INSIDER" if meta.get("is_dormant") else "FRESH_INSIDER"
            synth = WalletForensicResult(
                wallet=addr,
                verdict=verdict,
                reasons=["armed fresh wallet entered concentrated position"],
                deposit_usd=float(meta.get("deposit_usd") or 0.0),
                deposit_count=1,
                source=str(meta.get("source") or "arb_bridge2"),
                via_wallet=str(meta.get("via_wallet") or ""),
                total_notional_usd=total_ntl,
                positions=positions,
                top_coin=top_pos.coin,
                top_direction=top_pos.direction,
                top_notional_usd=top_pos.notional_usd,
                top_coin_notional_pct=round(top_pct, 1),
                top_oi_impact_pct=top_pos.oi_impact_pct,
                total_fills=int(meta.get("total_fills") or 0),
                account_age_hours=meta.get("account_age_hours"),
                prior_dormancy_days=float(meta.get("prior_dormancy_days") or 0.0),
                is_fresh_account=not bool(meta.get("is_dormant")),
                is_dormant_reawakened=bool(meta.get("is_dormant")),
            )
            should, _is_apex = qualifies_hl_fresh_insider_alert(synth)
            if not should:
                continue
            delay_min = max(0.0, (now - float(meta.get("armed_ts") or now)) / 60.0)
            self.hl_armed_wallets.pop(addr, None)
            self._dirty = True
            await self._emit_hl_fresh_result(
                client,
                cfg,
                group_ui,
                send_fn,
                synth,
                coin_markets,
                now=now,
                badge="ARMED FRESH",
                armed_delay_min=delay_min,
            )

    async def poll_once(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        now_m = time.monotonic()
        tasks: list[Awaitable[None]] = []

        async def _run_hl_whales() -> None:
            try:
                await self._poll_hl_whales(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка HL Whale Radar: %s", exc)
            finally:
                self._busy_hl_whales = False

        async def _run_hl_market() -> None:
            try:
                await self._poll_hl_market(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка HL Market Radar: %s", exc)
            finally:
                self._busy_hl_market = False

        async def _run_hl_insiders() -> None:
            try:
                await self._poll_hl_fresh_insiders(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка HL Fresh Insiders Radar: %s", exc)
            finally:
                self._busy_hl_insiders = False

        async def _run_hl_armed() -> None:
            try:
                await self._poll_hl_armed_wallets(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка HL Armed Watcher: %s", exc)
            finally:
                self._busy_hl_armed = False

        async def _run_pm_whales() -> None:
            try:
                await self._poll_pm_whales(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка PM Whale Radar: %s", exc)
            finally:
                self._busy_pm_whales = False

        async def _run_pm_market() -> None:
            try:
                await self._poll_polymarket(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка Polymarket Radar: %s", exc)
            finally:
                self._busy_pm = False

        async def _run_pm_outcomes() -> None:
            try:
                await self._poll_pm_outcomes(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка Polymarket Outcomes: %s", exc)
            finally:
                self._busy_pm_outcomes = False

        if not self._busy_hl_whales and (now_m - self._last_hl_whales_mono) >= HL_WHALES_INTERVAL_SEC:
            self._busy_hl_whales = True
            self._last_hl_whales_mono = now_m
            tasks.append(_run_hl_whales())

        if not self._busy_hl_market and (now_m - self._last_hl_market_mono) >= HL_MARKET_INTERVAL_SEC:
            self._busy_hl_market = True
            self._last_hl_market_mono = now_m
            tasks.append(_run_hl_market())

        if not self._busy_hl_insiders and (now_m - self._last_hl_insiders_mono) >= HL_INSIDERS_INTERVAL_SEC:
            self._busy_hl_insiders = True
            self._last_hl_insiders_mono = now_m
            tasks.append(_run_hl_insiders())

        if (
            self.hl_armed_wallets
            and not self._busy_hl_armed
            and (now_m - self._last_hl_armed_mono) >= HL_ARMED_INTERVAL_SEC
        ):
            self._busy_hl_armed = True
            self._last_hl_armed_mono = now_m
            tasks.append(_run_hl_armed())

        if not self._busy_pm_whales and (now_m - self._last_pm_whales_mono) >= PM_WHALES_INTERVAL_SEC:
            self._busy_pm_whales = True
            self._last_pm_whales_mono = now_m
            tasks.append(_run_pm_whales())

        if not self._busy_pm and (now_m - self._last_pm_mono) >= PM_POLL_INTERVAL_SEC:
            self._busy_pm = True
            self._last_pm_mono = now_m
            tasks.append(_run_pm_market())

        if (
            self.pm_tracked_bets
            and not self._busy_pm_outcomes
            and (now_m - self._last_pm_outcomes_mono) >= PM_OUTCOME_INTERVAL_SEC
        ):
            self._busy_pm_outcomes = True
            self._last_pm_outcomes_mono = now_m
            tasks.append(_run_pm_outcomes())

        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        self.flush_if_dirty()


MacroRadars = MacroRadarsEngine
