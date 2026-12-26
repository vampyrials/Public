from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import logging
import math
import re
from typing import Any, Awaitable, Callable

import httpx

from chart_renderer import render_market_pulse_png
from formatting_ui import _trim_caption_html, format_gmgn_token_url, is_sane_mcap_for_liq

logger = logging.getLogger("dexscreener-bot")

_PULSE_INFLIGHT = False

GT_TRENDING_URL = "https://api.geckoterminal.com/api/v2/networks/{network}/trending_pools"
HL_INFO_URL = "https://api.hyperliquid.xyz/info"
_PULSE_IGNORED_SYMS = {
    "USDC", "USDT", "SOL", "WSOL", "WETH", "ETH", "WBNB", "BNB",
    "WBTC", "CBETH", "CBBTC", "DAI", "USDS", "USD1",
}
PULSE_CHAINS: tuple[tuple[str, str], ...] = (
    ("solana", "SOL"),
    ("base", "BASE"),
    ("bsc", "BSC"),
    ("eth", "ETH"),
)

_NARRATIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AI / Agents", re.compile(r"\b(ai|agent|gpt|bot|neural|llm|claw|node|cyber|robo|mind|oracle|swarm|grok)\b", re.IGNORECASE)),
    ("Memes / Animals", re.compile(r"\b(cat|dog|pepe|doge|frog|shib|inu|bear|bull|duck|ape|monkey|kitty|pup|penguin|whale|wojak|chad|meme)\b", re.IGNORECASE)),
    ("Politics / Macro", re.compile(r"\b(trump|biden|elon|musk|fed|war|iran|usd|gold|oil|usa|china|america|senate|tax|tariff|maga)\b", re.IGNORECASE)),
    ("DeFi / Perps", re.compile(r"\b(swap|dex|perp|yield|vault|lend|farm|fi|pay|protocol|pool|stake|bridge|layer|liquid)\b", re.IGNORECASE)),
    ("Tech / Science", re.compile(r"\b(bio|dna|quantum|lab|gene|space|mars|gpu|chip|data|code|dev|zk|aero|synth)\b", re.IGNORECASE)),
)


def _fmt_usd_short(val: float) -> str:
    n = abs(float(val or 0.0))
    if n >= 1_000_000_000:
        return f"${n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"${n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"${n / 1_000:.0f}K"
    return f"${n:.0f}"


def _vol_bar(share: float, width: int = 8) -> str:
    s = max(0.0, min(1.0, float(share or 0.0)))
    filled = max(0, min(width, round(s * width)))
    if s > 0.01 and filled == 0:
        filled = 1
    return ("🟩" * filled) + ("⬜" * (width - filled))


def current_pulse_slot(now_utc: datetime | None = None) -> tuple[str, str] | None:
    """Returns (slot_id, label) at 10:00 UTC (13:00 MSK) or 18:00 UTC (21:00 MSK) — zero overlap with 09:00 MSK Digest."""
    dt = now_utc or datetime.now(timezone.utc)
    if dt.hour in (10, 11):
        return (f"{dt.strftime('%Y-%m-%d')}:DAY", "13:00 MSK")
    if dt.hour in (18, 19):
        return (f"{dt.strftime('%Y-%m-%d')}:PM", "21:00 MSK")
    return None


def _fmt_px_short(px: float) -> str:
    p = float(px or 0.0)
    if p <= 0:
        return "—"
    if p >= 1_000:
        return f"${p:,.0f}"
    if p >= 1.0:
        return f"${p:,.2f}"
    return f"${p:.4f}"


def _token_links_html(chain_label: str, token_addr: str) -> str:
    ta = str(token_addr or "").strip()
    if not ta:
        return ""
    cl = str(chain_label or "").upper()
    gmgn_ch = {"SOL": "sol", "BASE": "base", "BSC": "bsc", "ETH": "eth"}.get(cl, "")
    dex_ch = {"SOL": "solana", "BASE": "base", "BSC": "bsc", "ETH": "ethereum"}.get(cl, "")
    if not gmgn_ch or not dex_ch:
        return ""
    g_url = html.escape(f"https://gmgn.ai/{gmgn_ch}/token/{ta}", quote=True)
    d_url = html.escape(f"https://dexscreener.com/{dex_ch}/{ta}", quote=True)
    return f'<a href="{g_url}">GMGN</a> · <a href="{d_url}">Dex</a>'


def compute_hl_liq_magnets(
    hl_whale_positions: dict[str, dict[str, dict[str, Any]]] | None,
    hl_mark_prices: dict[str, float] | None,
    max_items: int = 3,
) -> list[dict[str, Any]]:
    """Groups closest Top-25 Hyperliquid whale liquidation levels (3%..35% from mark)."""
    if not isinstance(hl_whale_positions, dict) or not isinstance(hl_mark_prices, dict):
        return []
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for coins_map in hl_whale_positions.values():
        if not isinstance(coins_map, dict):
            continue
        for coin_raw, pos in coins_map.items():
            if not isinstance(pos, dict):
                continue
            coin = str(coin_raw or "").upper()
            mark_px = float(hl_mark_prices.get(coin) or 0.0)
            if mark_px <= 0.0:
                continue
            try:
                ntl = float(pos.get("notional") or 0.0)
                liq_px = float(pos.get("liq_px") or 0.0)
            except (TypeError, ValueError):
                continue
            side = str(pos.get("side") or "").upper()
            if ntl < 500_000.0 or liq_px <= 0.0 or side not in ("LONG", "SHORT"):
                continue
            if side == "SHORT" and liq_px <= mark_px:
                continue
            if side == "LONG" and liq_px >= mark_px:
                continue
            dist_pct = abs(liq_px - mark_px) / mark_px * 100.0
            if not (3.0 <= dist_pct <= 35.0):
                continue
            key = (coin, side)
            b = buckets.get(key)
            if b is None:
                buckets[key] = {"coin": coin, "side": side, "notional": ntl, "w_liq": liq_px * ntl, "mark_px": mark_px}
            else:
                b["notional"] += ntl
                b["w_liq"] += liq_px * ntl
    out: list[dict[str, Any]] = []
    for b in buckets.values():
        ntl = float(b["notional"])
        if ntl < 1_000_000.0:
            continue
        avg_liq = b["w_liq"] / max(ntl, 1.0)
        mark_px = float(b["mark_px"])
        dist_pct = abs(avg_liq - mark_px) / mark_px * 100.0
        out.append({
            "coin": b["coin"],
            "side": b["side"],
            "notional": round(ntl, 2),
            "liq_px": avg_liq,
            "mark_px": mark_px,
            "dist_pct": round(dist_pct, 1),
        })
    out.sort(key=lambda x: x["notional"] / max(x["dist_pct"], 3.0), reverse=True)
    return out[:max_items]


async def fetch_top_funding_carry(
    client: httpx.AsyncClient,
    hl_oi_snapshots: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Returns the single widest APR funding dislocation across HL / Binance / Bybit ($0)."""
    try:
        r = await client.post(HL_INFO_URL, json={"type": "predictedFundings"}, timeout=5.0)
        if r.status_code != 200:
            return None
        raw = r.json()
        if not isinstance(raw, list):
            return None
        focus = {str(k).upper() for k in (hl_oi_snapshots or {}).keys()} | {"BTC", "ETH", "SOL", "HYPE", "XRP", "ZEC", "SUI", "ENA", "DOGE", "VVV"}
        best: dict[str, Any] | None = None
        for item in raw:
            if not (isinstance(item, list) and len(item) >= 2 and isinstance(item[1], list)):
                continue
            coin = str(item[0] or "").strip().upper()
            if focus and coin not in focus:
                continue
            aprs: dict[str, float] = {}
            for ve in item[1]:
                if not (isinstance(ve, list) and len(ve) >= 2 and isinstance(ve[1], dict)):
                    continue
                vn = str(ve[0])
                lbl = {"HlPerp": "HL", "BinPerp": "Bin", "BybitPerp": "Bybit"}.get(vn)
                if not lbl:
                    continue
                try:
                    fr = float(ve[1].get("fundingRate"))
                except (TypeError, ValueError):
                    continue
                aprs[lbl] = fr * 24.0 * 365.0 * 100.0
            if "HL" not in aprs:
                continue
            hl_a = aprs["HL"]
            for alt_v in ("Bin", "Bybit"):
                if alt_v not in aprs:
                    continue
                alt_a = aprs[alt_v]
                sp = abs(hl_a - alt_a)
                if sp >= 20.0 and (best is None or sp > best["spread_apr"]):
                    short_v = "HL" if hl_a > alt_a else alt_v
                    long_v = alt_v if hl_a > alt_a else "HL"
                    best = {
                        "coin": coin,
                        "spread_apr": round(sp, 1),
                        "short_v": short_v,
                        "long_v": long_v,
                        "short_apr": round(max(hl_a, alt_a), 1),
                        "long_apr": round(min(hl_a, alt_a), 1),
                    }
        return best
    except Exception:
        return None


async def fetch_hl_mids_fast(client: httpx.AsyncClient) -> dict[str, float]:
    try:
        r = await client.post(HL_INFO_URL, json={"type": "allMids"}, timeout=4.5)
        if r.status_code != 200:
            return {}
        data = r.json()
        if not isinstance(data, dict):
            return {}
        out: dict[str, float] = {}
        for k, v in data.items():
            try:
                f = float(v)
                if f > 0:
                    out[str(k).upper()] = f
            except (TypeError, ValueError):
                continue
        return out
    except Exception:
        return {}


def compute_market_regime(
    hl_coin_bias: dict[str, dict[str, Any]] | None,
    velocity_count: int = 0,
    dip_count: int = 0,
) -> dict[str, str]:
    lu_tot = 0.0
    su_tot = 0.0
    if isinstance(hl_coin_bias, dict):
        for coin in ("BTC", "ETH", "SOL"):
            rec = hl_coin_bias.get(coin)
            if isinstance(rec, dict):
                lu_tot += float(rec.get("long_usd") or 0.0)
                su_tot += float(rec.get("short_usd") or 0.0)
    tot = lu_tot + su_tot
    short_pct = (su_tot / tot * 100.0) if tot > 0.0 else 50.0
    if tot >= 5_000_000.0 and short_pct >= 68.0:
        return {
            "label": "BEARISH WHALES",
            "color_key": "crimson",
            "summary": f"Top-40 HL whales are {int(round(short_pct))}% short on majors — keep sizes tight, favor fast dips & squeeze plays.",
        }
    if tot >= 5_000_000.0 and short_pct <= 32.0:
        return {
            "label": "RISK-ON",
            "color_key": "emerald",
            "summary": f"Top-40 HL whales are {int(round(100.0 - short_pct))}% long on majors — trend favors momentum & fresh breakouts.",
        }
    if velocity_count >= 2:
        return {
            "label": "DEGEN ROTATION",
            "color_key": "gold",
            "summary": "Majors are balanced while fresh DEX pools are accelerating — focus on velocity breakouts with hard stops.",
        }
    if dip_count >= 1:
        return {
            "label": "CHOP / REVERSAL",
            "color_key": "cyan",
            "summary": "Choppy tape with capitulation bounces — focus on liquid V-reversals only, avoid chasing late candles.",
        }
    return {
        "label": "CHOP / NEUTRAL",
        "color_key": "cyan",
        "summary": "Mixed whale positioning — be selective and wait for confirmed volume before sizing up.",
    }


async def fetch_trending_pools_all_chains(
    client: httpx.AsyncClient,
    timeout: float = 8.0,
) -> dict[str, list[dict[str, Any]]]:
    """Fetches free ($0) GeckoTerminal trending pools across SOL, BASE, BSC, ETH."""

    async def _one(slug: str) -> tuple[str, list[dict[str, Any]]]:
        for attempt in range(2):
            try:
                r = await client.get(
                    GT_TRENDING_URL.format(network=slug),
                    params={"page": 1},
                    headers={"Accept": "application/json", "User-Agent": "hex-oracle/12.0"},
                    timeout=timeout,
                )
                if r.status_code == 200:
                    rows = (r.json() or {}).get("data") or []
                    return slug, [x for x in rows if isinstance(x, dict)]
                if (r.status_code == 429 or r.status_code >= 500) and attempt == 0:
                    await asyncio.sleep(1.5)
                    continue
                return slug, []
            except Exception as exc:
                logger.debug("MarketPulse GeckoTerminal %s error: %s", slug, exc)
                if attempt == 0:
                    await asyncio.sleep(1.0)
                    continue
                return slug, []
        return slug, []

    results = await asyncio.gather(*(_one(slug) for slug, _ in PULSE_CHAINS))
    return {slug: rows for slug, rows in results}


def _parse_pool_entry(chain_label: str, pool: dict[str, Any], now_ts: float) -> dict[str, Any] | None:
    attrs = pool.get("attributes") or {}
    raw_name = str(attrs.get("name") or "").strip()
    sym = raw_name.split("/")[0].strip().lstrip("$") if "/" in raw_name else raw_name.lstrip("$")
    if not sym:
        return None
    vol_d = attrs.get("volume_usd") or {}
    chg_d = attrs.get("price_change_percentage") or {}
    tx_h1 = (attrs.get("transactions") or {}).get("h1") or {}
    try:
        vol_h24 = float(vol_d.get("h24") or 0.0)
        vol_h1 = float(vol_d.get("h1") or 0.0)
        fdv = float(attrs.get("market_cap_usd") or attrs.get("fdv_usd") or 0.0)
        liq = float(attrs.get("reserve_in_usd") or 0.0)
        chg_h24 = float(chg_d.get("h24") or 0.0)
        chg_h1 = float(chg_d.get("h1") or 0.0)
        buys_h1 = int(tx_h1.get("buys") or 0)
        sells_h1 = int(tx_h1.get("sells") or 0)
    except (TypeError, ValueError):
        return None
    if vol_h24 < 0.0:
        vol_h24 = 0.0
    if vol_h1 < 0.0:
        vol_h1 = 0.0
    token_addr = ""
    rel_bt = (((pool.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id")
    if isinstance(rel_bt, str) and "_" in rel_bt:
        token_addr = rel_bt.split("_", 1)[1].strip()
    age_h = 9999.0
    created_str = str(attrs.get("pool_created_at") or "").strip()
    if created_str:
        try:
            dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
            age_h = max(0.0, (now_ts - dt.timestamp()) / 3600.0)
        except Exception:
            pass
    vel_ratio = (vol_h1 * 24.0) / max(vol_h24, 1.0) if vol_h1 > 0.0 and vol_h24 > 0.0 else 0.0
    return {
        "chain": chain_label,
        "symbol": sym[:14],
        "name": raw_name,
        "vol_h24": vol_h24,
        "vol_h1": vol_h1,
        "vel_ratio": vel_ratio,
        "fdv": fdv,
        "liq": liq,
        "chg_h24": chg_h24,
        "chg_h1": chg_h1,
        "buys_h1": buys_h1,
        "sells_h1": sells_h1,
        "age_h": age_h,
        "token_addr": token_addr,
    }


def select_ultra_plays(parsed_all: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Selects Top-2 Velocity Breakouts (h1 surge) and Top-1 V-Reversal Dip Snipe."""
    vel_raw = [
        x
        for x in parsed_all
        if x["age_h"] <= 48.0
        and x["liq"] >= 15_000.0
        and x["fdv"] >= 50_000.0
        and x["vol_h1"] >= 8_000.0
        and x["vol_h24"] >= 25_000.0
        and x["vel_ratio"] >= 2.0
        and x["chg_h1"] >= 0.0
        and x["buys_h1"] >= x["sells_h1"]
        and x["symbol"].upper() not in _PULSE_IGNORED_SYMS
    ]
    vel_raw.sort(key=lambda x: x["vel_ratio"] * math.log10(max(x["vol_h1"], 10.0)), reverse=True)
    vel_plays: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for it in vel_raw:
        k = (it["chain"], it["symbol"].upper())
        if k in seen_keys:
            continue
        seen_keys.add(k)
        vel_plays.append(it)
        if len(vel_plays) >= 2:
            break

    dip_raw = [
        x
        for x in parsed_all
        if -78.0 <= x["chg_h24"] <= -35.0
        and x["liq"] >= 25_000.0
        and x["vol_h24"] >= 100_000.0
        and x["chg_h1"] >= 5.0
        and x["buys_h1"] > x["sells_h1"]
        and x["symbol"].upper() not in _PULSE_IGNORED_SYMS
        and (x["chain"], x["symbol"].upper()) not in seen_keys
    ]
    dip_raw.sort(
        key=lambda x: x["chg_h1"] * (x["buys_h1"] / max(1, x["buys_h1"] + x["sells_h1"])),
        reverse=True,
    )
    return vel_plays, dip_raw[:1]


def _extract_narratives(parsed_all: list[dict[str, Any]]) -> list[tuple[str, int, list[str]]]:
    fresh_7d = [x for x in parsed_all if x["age_h"] <= 168.0] or parsed_all
    nar_buckets: dict[str, list[dict[str, Any]]] = {}
    for item in fresh_7d:
        hay = f"{item['symbol']} {item['name']}"
        for n_name, pat in _NARRATIVE_PATTERNS:
            if pat.search(hay):
                nar_buckets.setdefault(n_name, []).append(item)
    if not nar_buckets:
        return []
    ranked = sorted(
        nar_buckets.items(),
        key=lambda kv: (len({it["symbol"].upper() for it in kv[1]}), sum(it["vol_h24"] for it in kv[1])),
        reverse=True,
    )[:3]
    out: list[tuple[str, int, list[str]]] = []
    for n_name, items in ranked:
        uniq = {it["symbol"].upper() for it in items}
        top_syms: list[str] = []
        seen_s: set[str] = set()
        for it in sorted(items, key=lambda x: x["vol_h24"], reverse=True):
            sl = it["symbol"].upper()
            if sl not in seen_s:
                seen_s.add(sl)
                top_syms.append(f"${html.escape(it['symbol'])}")
            if len(top_syms) >= 3:
                break
        out.append((n_name, len(uniq), top_syms))
    return out


def _norm_chain_short(ch: str) -> str:
    c = str(ch or "").strip().lower()
    if c in ("sol", "solana"):
        return "SOL"
    if c in ("base",):
        return "BASE"
    if c in ("bsc", "bnb"):
        return "BSC"
    if c in ("eth", "ethereum"):
        return "ETH"
    if c in ("ely", "elysium"):
        return "ELY"
    return c[:4].upper() if c else ""


def select_bot_top_signals(
    trader_stats: Any = None,
    macro_radars: Any = None,
    *,
    learning_ledger: dict[str, Any] | None = None,
    now_ts: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Selects verified 24h bot token runners (no rugs) & top active Polymarket whale/insider bets."""
    ts = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    cutoff_tok = ts - 86400.0
    cutoff_pm = ts - 48 * 3600.0

    best_tokens: dict[tuple[str, str], dict[str, Any]] = {}

    def _consider_trade(rec: dict[str, Any], *, from_ledger: bool = False) -> None:
        if not isinstance(rec, dict) or bool(rec.get("is_rug")):
            return
        if str(rec.get("outcome") or "").strip().lower() == "rug":
            return
        # Strictly show real bot signals (alerted=True) and exclude retired Elysium chain
        if rec.get("alerted") is False:
            return
        raw_ch = str(rec.get("chain_id") or rec.get("chain") or "").strip().lower()
        ch = _norm_chain_short(raw_ch)
        if not ch or ch == "ELY" or raw_ch in ("ely", "elysium", ""):
            return
        if from_ledger:
            raw_ts = float(rec.get("ts") or rec.get("alert_ts") or rec.get("opened_at") or 0.0)
            if raw_ts < cutoff_tok:
                return
        else:
            raw_ts = float(rec.get("closed_at") or rec.get("alert_ts") or rec.get("opened_at") or rec.get("ts") or 0.0)
            if raw_ts > 0.0 and raw_ts < cutoff_tok:
                return
        entry_mc = float(rec.get("entry_mcap") or rec.get("alert_mcap") or 0.0)
        peak_mc = float(rec.get("alert_peak_mcap") or rec.get("peak_mcap") or 0.0)
        entry_liq = float(rec.get("entry_liq") or 0.0)
        pm = max(float(rec.get("peak_mult") or 0.0), float(rec.get("max_mult") or 0.0))
        if pm <= 0.0 and entry_mc > 0.0 and peak_mc > 0.0:
            pm = peak_mc / entry_mc
        last_liq = float(rec.get("last_liq") or rec.get("liq_usd") or 0.0)
        if peak_mc > 0.0 and last_liq > 0.0 and not is_sane_mcap_for_liq(peak_mc, last_liq):
            return
        if from_ledger and str(rec.get("source") or "").lower() == "callouts" and entry_liq <= 0.0 and pm >= 5.0:
            return
        if "cur_mcap" in rec or "last_mcap" in rec:
            cur_mcap = float(rec.get("cur_mcap") or rec.get("last_mcap") or 0.0)
        else:
            cur_mcap = peak_mc if peak_mc > 0.0 else entry_mc
        if pm < 1.5:
            return
        if last_liq < 10_000.0 and entry_mc < 25_000.0:
            if not (pm >= 2.0 and (last_liq >= 4_000.0 or (entry_mc > 0.0 and cur_mcap >= entry_mc))):
                return
        ca = str(rec.get("raw_address") or rec.get("ca") or rec.get("token_address") or "").strip()
        sym = str(rec.get("symbol") or "").strip().lstrip("$")
        if not sym or sym.upper() in _PULSE_IGNORED_SYMS:
            return
        key = (ch, ca.lower() or sym.upper())
        buyers = rec.get("buyers")
        if isinstance(buyers, (list, set, tuple)):
            buyers_cnt = len(buyers)
        elif isinstance(rec.get("entries"), dict) and rec["entries"]:
            buyers_cnt = len(rec["entries"])
        else:
            buyers_cnt = int(rec.get("whales") or 0)
        pm_val = round(pm, 2)
        prev = best_tokens.get(key)
        if prev is None:
            best_tokens[key] = {
                "symbol": sym[:14],
                "chain": ch,
                "ca": ca,
                "peak_mult": pm_val,
                "entry_mcap": entry_mc,
                "buyers_cnt": buyers_cnt,
            }
        else:
            if ca and (not prev["ca"] or prev["ca"] == prev["ca"].lower()):
                prev["ca"] = ca
            if pm_val > prev["peak_mult"]:
                prev["peak_mult"] = pm_val
                if entry_mc > 0.0:
                    prev["entry_mcap"] = entry_mc
                prev["symbol"] = sym[:14]
            elif prev["entry_mcap"] <= 0.0 and entry_mc > 0.0:
                prev["entry_mcap"] = entry_mc
            if buyers_cnt > prev["buyers_cnt"]:
                prev["buyers_cnt"] = buyers_cnt

    if trader_stats is not None:
        act = getattr(trader_stats, "active_trades", None)
        if isinstance(act, dict):
            for rec in act.values():
                _consider_trade(rec)
        closed = getattr(trader_stats, "recent_closed", None)
        if isinstance(closed, list):
            for rec in closed[-120:]:
                _consider_trade(rec)
    if isinstance(learning_ledger, dict):
        for rec in learning_ledger.values():
            _consider_trade(rec, from_ledger=True)

    top_toks = sorted(best_tokens.values(), key=lambda x: (x["peak_mult"], x["buyers_cnt"]), reverse=True)[:2]

    pm_by_market: dict[str, tuple[tuple[float, float], dict[str, Any]]] = {}
    if macro_radars is not None:
        bets = getattr(macro_radars, "pm_tracked_bets", None)
        if isinstance(bets, dict):
            for rec in bets.values():
                if not isinstance(rec, dict):
                    continue
                if rec.get("resolved") is True and rec.get("won") is False:
                    continue
                b_ts = float(rec.get("entry_ts") or rec.get("ts") or rec.get("created_at") or 0.0)
                if b_ts > 0.0 and b_ts < cutoff_pm:
                    continue
                usd = float(rec.get("usd") or 0.0)
                if usd < 5_000.0:
                    continue
                title = str(rec.get("title") or "").strip()
                if not title:
                    continue
                cond_id = str(rec.get("cond_id") or "").strip()
                dedup_key = cond_id.lower() or title.lower()
                rank_key = (usd, b_ts)
                cand = {
                    "cond_id": cond_id,
                    "title": title[:80],
                    "outcome": str(rec.get("outcome") or "Yes").strip()[:16],
                    "entry_px": max(0.01, min(0.99, float(rec.get("entry_px") or 0.5))),
                    "usd": usd,
                    "trader_name": str(rec.get("trader_name") or "").strip()[:24],
                    "kind": str(rec.get("kind") or "").strip(),
                }
                prev_pm = pm_by_market.get(dedup_key)
                if prev_pm is None or rank_key > prev_pm[0]:
                    pm_by_market[dedup_key] = (rank_key, cand)
    pm_candidates = [
        pair[1]
        for pair in sorted(pm_by_market.values(), key=lambda x: x[0], reverse=True)
    ]
    return top_toks, pm_candidates[:2]


def build_market_pulse_html(
    pools_by_chain: dict[str, list[dict[str, Any]]],
    *,
    hl_coin_bias: dict[str, dict[str, Any]] | None = None,
    hl_liq_magnets: list[dict[str, Any]] | None = None,
    bot_token_signals: list[dict[str, Any]] | None = None,
    bot_pm_signals: list[dict[str, Any]] | None = None,
    top_carry: dict[str, Any] | None = None,
    regime: dict[str, str] | None = None,
    pm_snapshots_count: int = 0,
    slot_label: str = "13:00 MSK",
    scanner_stats: dict[str, int] | None = None,
    now_ts: float | None = None,
) -> str:
    """Builds a crisp, clickable Pro-Terminal Market Pulse caption (<=1000 visible chars)."""
    ts = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    parsed_all: list[dict[str, Any]] = []
    chain_vols: dict[str, float] = {}

    for slug, lbl in PULSE_CHAINS:
        rows = pools_by_chain.get(slug) or []
        v_sum = 0.0
        for p in rows[:20]:
            item = _parse_pool_entry(lbl, p, ts)
            if not item:
                continue
            parsed_all.append(item)
            v_sum += item["vol_h24"]
        chain_vols[lbl] = v_sum

    tok_sigs = [x for x in (bot_token_signals or []) if isinstance(x, dict)][:3]
    reg = regime if isinstance(regime, dict) else compute_market_regime(hl_coin_bias, len(tok_sigs), 0)
    reg_lbl = html.escape(str(reg.get("label") or "CHOP"))
    lines: list[str] = [f"🗺 <b>MARKET PULSE · {html.escape(slot_label)}</b> · <code>{reg_lbl}</code>"]

    # 1. Verified Bot Top Signals (24h) — direct GMGN links on symbol (no Dex/FOMO clutter)
    sig_lines: list[str] = []
    for it in tok_sigs:
        sym_e = html.escape(str(it.get("symbol") or ""))
        ta = str(it.get("ca") or "").strip()
        ch_raw = str(it.get("chain") or "")
        if ta:
            g_url = html.escape(format_gmgn_token_url(ch_raw, ta), quote=True)
            sym_html = f'<a href="{g_url}"><b>${sym_e}</b></a>'
        else:
            sym_html = f"<b>${sym_e}</b>"
        ch_s = f" <i>{html.escape(ch_raw)}</i>" if ch_raw else ""
        mc_s = f" · <code>{_fmt_usd_short(float(it.get('entry_mcap') or 0.0))}</code>" if float(it.get("entry_mcap") or 0.0) > 0 else ""
        sig_lines.append(
            f"🟢 {sym_html}{ch_s} · <b>×{float(it.get('peak_mult') or 0.0):.1f}</b>{mc_s}"
        )
    if sig_lines:
        lines.append("<blockquote><b>🏆 BOT TOP SIGNALS (24H)</b>\n" + "\n".join(sig_lines) + "</blockquote>")

    # 2. Top Funding Carry (compact 1-liner; Liq Magnets & Narratives are already visualized on the PNG above)
    if isinstance(top_carry, dict) and float(top_carry.get("spread_apr") or 0.0) >= 20.0:
        lines.append(
            f"⚡ <b>Top Carry:</b> <b>${html.escape(str(top_carry['coin']))}</b> · "
            f"<code>{float(top_carry['spread_apr']):.0f}% APR</code> "
            f"(SHORT {html.escape(str(top_carry['short_v']))} / LONG {html.escape(str(top_carry['long_v']))})"
        )

    return _trim_caption_html("\n".join(lines), limit=1000)


async def maybe_send_market_pulse(
    *,
    client: httpx.AsyncClient,
    cfg: Any,
    group_ui: Any,
    macro_radars: Any,
    send_text_fn: Callable[..., Awaitable[int | None]],
    send_photo_fn: Callable[..., Awaitable[int | None]] | None = None,
    delete_msg_fn: Callable[..., Awaitable[bool]] | None = None,
    trader_stats: Any = None,
    learning_ledger: dict[str, Any] | None = None,
    scanner_stats: dict[str, int] | None = None,
    force_slot_label: str | None = None,
) -> bool:
    """Sends the silent 2x/day Obsidian PNG Market Pulse to 📊 PULSE & DIGEST."""
    global _PULSE_INFLIGHT
    if not group_ui or not getattr(group_ui, "group_chat_id", "") or macro_radars is None:
        return False
    if force_slot_label:
        slot_id = ""
        slot_label = force_slot_label
    else:
        slot_info = current_pulse_slot()
        if slot_info is None:
            return False
        slot_id, slot_label = slot_info
        if str(getattr(macro_radars, "last_market_pulse_slot", "") or "") == slot_id:
            return False
    if _PULSE_INFLIGHT:
        return False
    topics = getattr(group_ui, "topics", None) or {}
    tid = int(topics.get("digest") or 0)
    if tid <= 0 and hasattr(group_ui, "ensure_topic") and getattr(cfg, "telegram_bot_token", ""):
        created_tid = await group_ui.ensure_topic(client, cfg.telegram_bot_token, "digest", "📊 PULSE & DIGEST")
        if created_tid:
            tid = int(created_tid)
            if hasattr(group_ui, "sync_to_github"):
                try:
                    await group_ui.sync_to_github(client)
                except Exception:
                    pass
    if tid <= 0:
        tid = int(topics.get("combo") or 0)
    if tid <= 0:
        return False
    _PULSE_INFLIGHT = True
    try:
        pools_by_chain = await fetch_trending_pools_all_chains(client)
        if sum(1 for rows in pools_by_chain.values() if rows) < 3:
            return False

        # Live prop-desk HL enrichment (graceful fail-open if mock client in tests)
        hl_mids: dict[str, float] = dict(getattr(macro_radars, "_hl_mark_prices", None) or {})
        hl_oi = getattr(macro_radars, "hl_oi_snapshots", None) or {}
        for c_k, c_v in hl_oi.items():
            if isinstance(c_v, dict) and c_k not in hl_mids and float(c_v.get("mark_px") or 0.0) > 0.0:
                hl_mids[str(c_k).upper()] = float(c_v["mark_px"])
        top_carry = None
        if client is not None and hasattr(client, "post"):
            fetched_mids, top_carry = await asyncio.gather(
                fetch_hl_mids_fast(client),
                fetch_top_funding_carry(client, hl_oi_snapshots=hl_oi),
            )
            hl_mids.update(fetched_mids)

        hl_bias = getattr(macro_radars, "hl_coin_bias", None) or {}
        hl_pos = getattr(macro_radars, "hl_whale_positions", None) or {}
        hl_liq_magnets = compute_hl_liq_magnets(hl_pos, hl_mids, max_items=3)

        now_ts = datetime.now(timezone.utc).timestamp()
        parsed_all: list[dict[str, Any]] = []
        chain_vols: dict[str, float] = {}
        for slug, lbl in PULSE_CHAINS:
            v_sum = 0.0
            for p in (pools_by_chain.get(slug) or [])[:20]:
                item = _parse_pool_entry(lbl, p, now_ts)
                if item:
                    parsed_all.append(item)
                    v_sum += item["vol_h24"]
            chain_vols[lbl] = v_sum
        bot_token_signals, bot_pm_signals = select_bot_top_signals(
            trader_stats,
            macro_radars,
            learning_ledger=learning_ledger,
            now_ts=now_ts,
        )
        regime = compute_market_regime(hl_bias, len(bot_token_signals), 0)
        narratives = [(nm, cnt) for nm, cnt, _ in _extract_narratives(parsed_all)]
        pm_cnt = len(getattr(macro_radars, "pm_snapshots", None) or {})

        msg_html = build_market_pulse_html(
            pools_by_chain,
            hl_coin_bias=hl_bias,
            hl_liq_magnets=hl_liq_magnets,
            bot_token_signals=bot_token_signals,
            bot_pm_signals=bot_pm_signals,
            top_carry=top_carry,
            regime=regime,
            pm_snapshots_count=pm_cnt,
            slot_label=slot_label,
            scanner_stats=scanner_stats,
            now_ts=now_ts,
        )

        msg_id: int | None = None
        if send_photo_fn is not None:
            try:
                png_bytes = await asyncio.to_thread(
                    render_market_pulse_png,
                    slot_label=slot_label,
                    regime=regime,
                    chain_vols=chain_vols,
                    hl_coin_bias=hl_bias,
                    hl_liq_magnets=hl_liq_magnets,
                    bot_token_signals=bot_token_signals,
                    bot_pm_signals=bot_pm_signals,
                    top_carry=top_carry,
                    hot_narratives=narratives,
                    pm_snapshots_count=pm_cnt,
                )
                msg_id = await send_photo_fn(
                    client,
                    cfg,
                    png_bytes,
                    msg_html,
                    chat_id=group_ui.group_chat_id,
                    message_thread_id=tid,
                    disable_notification=True,
                )
            except Exception as exc:
                logger.warning("Market Pulse PNG error (falling back to text): %s", exc)

        if not msg_id:
            msg_id = await send_text_fn(
                client,
                cfg,
                msg_html,
                chat_id=group_ui.group_chat_id,
                message_thread_id=tid,
                disable_notification=True,
            )
        if msg_id:
            prev_mp_id = int(getattr(macro_radars, "last_market_pulse_msg_id", 0) or 0)
            if delete_msg_fn is not None and prev_mp_id > 1 and prev_mp_id != int(msg_id):
                try:
                    await delete_msg_fn(client, cfg, group_ui.group_chat_id, prev_mp_id)
                except Exception:
                    pass
            if slot_id:
                macro_radars.last_market_pulse_slot = slot_id
                macro_radars.last_market_pulse_msg_id = int(msg_id)
                macro_radars._dirty = True
                macro_radars.save(force=True)
            logger.info("🗺 Market Pulse (%s) sent to PULSE & DIGEST", slot_id or "PREVIEW")
            return True
        return False
    finally:
        _PULSE_INFLIGHT = False
