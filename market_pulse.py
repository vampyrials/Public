from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import logging
import math
import re
import time
from typing import Any, Awaitable, Callable

import httpx

from chart_renderer import render_market_pulse_png
from formatting_ui import _trim_caption_html, format_gmgn_token_url, is_sane_mcap_for_liq

logger = logging.getLogger("hex-oracle")

_PULSE_INFLIGHT = False

GT_TRENDING_URL = "https://api.geckoterminal.com/api/v2/networks/{network}/trending_pools"
DEFILLAMA_DEX_URL = "https://api.defillama.com/overview/dexs/{chain}?excludeTotalDataChart=true&excludeTotalDataChartBreakdown=true"
COINGECKO_GLOBAL_URL = "https://api.coingecko.com/api/v3/global"
ALTME_FNG_URL = "https://api.alternative.me/fng/?limit=1"
HL_INFO_URL = "https://api.hyperliquid.xyz/info"

_PULSE_IGNORED_SYMS = {
    "USDC", "USDT", "SOL", "WSOL", "WETH", "ETH", "WBNB", "BNB",
    "WBTC", "CBETH", "CBBTC", "DAI", "USDS", "USD1", "USDE", "SUSDE", "STETH", "WSTETH",
    "OKB", "WOKB", "USDG", "USDT0", "USD₮0", "XETH", "XBTC",
}
PULSE_CHAINS: tuple[tuple[str, str], ...] = (
    ("solana", "SOL"),
    ("base", "BASE"),
    ("bsc", "BSC"),
    ("eth", "ETH"),
    ("x-layer", "XLAYER"),
    ("ink", "INK"),
)
_LLAMA_CHAIN_MAP: tuple[tuple[str, str], ...] = (
    ("solana", "SOL"),
    ("base", "BASE"),
    ("bsc", "BSC"),
    ("ethereum", "ETH"),
    ("X Layer", "XLAYER"),
    ("Ink", "INK"),
)

_NARRATIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AI / Agents", re.compile(r"\b(ai|agent|gpt|bot|neural|llm|claw|node|cyber|robo|mind|oracle|swarm|grok)\b", re.IGNORECASE)),
    ("Memes / Animals", re.compile(r"\b(cat|dog|pepe|doge|frog|shib|inu|bear|bull|duck|ape|monkey|kitty|pup|penguin|whale|wojak|chad|meme)\b", re.IGNORECASE)),
    ("Politics / Macro", re.compile(r"\b(trump|biden|elon|musk|fed|war|iran|usd|gold|oil|usa|china|america|senate|tax|tariff|maga)\b", re.IGNORECASE)),
    ("DeFi / Perps", re.compile(r"\b(swap|dex|perp|yield|vault|lend|farm|fi|pay|protocol|pool|stake|bridge|layer|liquid)\b", re.IGNORECASE)),
    ("Tech / Science", re.compile(r"\b(bio|dna|quantum|lab|gene|space|mars|gpu|chip|data|code|dev|zk|aero|synth)\b", re.IGNORECASE)),
)

# Shared lightweight TTL caches (Item #18)
_HL_MIDS_CACHE: tuple[float, dict[str, float]] = (0.0, {})
_LLAMA_DEX_CACHE: tuple[float, dict[str, dict[str, Any]]] = (0.0, {})
_LIVE_MACRO_CACHE: tuple[float, dict[str, Any]] = (0.0, {})


def _fmt_usd_short(val: float) -> str:
    n = abs(float(val or 0.0))
    if n >= 1_000_000_000:
        return f"${n / 1_000_000_000:.2f}B"
    if n >= 1_000_000:
        return f"${n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"${n / 1_000:.0f}K"
    return f"${n:.0f}"


def current_pulse_slot(now_utc: datetime | None = None) -> tuple[str, str] | None:
    """Returns monotonic (slot_id, label) 4x/day: 07:00, 13:00, 17:00, 21:00 MSK."""
    dt = now_utc or datetime.now(timezone.utc)
    if dt.hour in (4, 5):
        return (f"{dt.strftime('%Y-%m-%d')}:AM", "07:00 MSK")
    if dt.hour in (10, 11):
        return (f"{dt.strftime('%Y-%m-%d')}:DAY", "13:00 MSK")
    if dt.hour in (14, 15):
        return (f"{dt.strftime('%Y-%m-%d')}:EVE", "17:00 MSK")
    if dt.hour in (18, 19):
        return (f"{dt.strftime('%Y-%m-%d')}:PM", "21:00 MSK")
    return None


def compute_hl_liq_magnets(
    hl_whale_positions: dict[str, dict[str, dict[str, Any]]] | None,
    hl_mark_prices: dict[str, float] | None,
    max_items: int = 3,
) -> list[dict[str, Any]]:
    """
    Item #13 fix: clusters liquidations into REAL ±3% price bands around each whale's liq_px
    instead of averaging a +4% whale with a +30% whale into a phantom middle level!
    """
    if not isinstance(hl_whale_positions, dict) or not isinstance(hl_mark_prices, dict):
        return []
    raw_pts: dict[tuple[str, str], list[tuple[float, float, float]]] = {}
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
            if (side == "SHORT" and liq_px <= mark_px) or (side == "LONG" and liq_px >= mark_px):
                continue
            dist_pct = abs(liq_px - mark_px) / mark_px * 100.0
            if not (2.0 <= dist_pct <= 30.0):
                continue
            raw_pts.setdefault((coin, side), []).append((liq_px, ntl, mark_px))

    clusters: list[dict[str, Any]] = []
    for (coin, side), pts in raw_pts.items():
        pts.sort(key=lambda x: x[0])
        cur: list[tuple[float, float, float]] = []
        for pt in pts:
            if not cur or abs(pt[0] - cur[0][0]) / max(cur[0][0], 1e-9) <= 0.03:
                cur.append(pt)
            else:
                tot_n = sum(x[1] for x in cur)
                if tot_n >= 1_000_000.0:
                    w_liq = sum(x[0] * x[1] for x in cur) / tot_n
                    mp = cur[0][2]
                    clusters.append({
                        "coin": coin,
                        "side": side,
                        "notional": round(tot_n, 2),
                        "liq_px": w_liq,
                        "mark_px": mp,
                        "dist_pct": round(abs(w_liq - mp) / mp * 100.0, 1),
                    })
                cur = [pt]
        if cur:
            tot_n = sum(x[1] for x in cur)
            if tot_n >= 1_000_000.0:
                w_liq = sum(x[0] * x[1] for x in cur) / tot_n
                mp = cur[0][2]
                clusters.append({
                    "coin": coin,
                    "side": side,
                    "notional": round(tot_n, 2),
                    "liq_px": w_liq,
                    "mark_px": mp,
                    "dist_pct": round(abs(w_liq - mp) / mp * 100.0, 1),
                })

    clusters.sort(key=lambda x: x["notional"] / max(x["dist_pct"], 2.0), reverse=True)
    return clusters[:max_items]


def normalize_funding_apr(funding_rate: float, venue_key: str, meta: dict[str, Any] | None = None) -> float:
    """
    Item #13 CRITICAL FIX: normalizes funding rate to annualized APR using fundingIntervalHours!
    Prevents the 8x inflation bug where Binance/Bybit 8h rates were multiplied by 24*365 instead of 3*365!
    """
    default_iv = 1.0 if venue_key == "HlPerp" else 8.0
    raw_iv = (meta or {}).get("fundingIntervalHours") if isinstance(meta, dict) else None
    try:
        iv_h = float(raw_iv) if raw_iv not in (None, "", 0, "0") else default_iv
    except (TypeError, ValueError):
        iv_h = default_iv
    if not math.isfinite(iv_h) or iv_h <= 0.0:
        iv_h = default_iv
    return float(funding_rate) * (24.0 / iv_h) * 365.0 * 100.0


async def fetch_top_funding_carries(
    client: httpx.AsyncClient,
    hl_oi_snapshots: dict[str, Any] | None = None,
    *,
    limit: int = 5,
    min_spread_apr: float = 15.0,
) -> list[dict[str, Any]]:
    """Returns Top N verified cross-exchange APR funding dislocations (HL / Bin / Bybit, accurately normalized)."""
    try:
        r = await client.post(HL_INFO_URL, json={"type": "predictedFundings"}, timeout=5.0)
        if r.status_code != 200:
            return []
        raw = r.json()
        if not isinstance(raw, list):
            return []
        focus = {str(k).upper() for k in (hl_oi_snapshots or {}).keys()} | {
            "BTC", "ETH", "SOL", "HYPE", "XRP", "ZEC", "SUI", "ENA", "DOGE", "VVV", "ARB", "LINK", "AVAX", "AAVE"
        }
        found: list[dict[str, Any]] = []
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
                if not math.isfinite(fr):
                    continue
                aprs[lbl] = normalize_funding_apr(fr, vn, ve[1])
            if "HL" not in aprs:
                continue
            hl_a = aprs["HL"]
            best_alt_sp = 0.0
            best_rec: dict[str, Any] | None = None
            for alt_v in ("Bin", "Bybit"):
                if alt_v not in aprs:
                    continue
                alt_a = aprs[alt_v]
                sp = abs(hl_a - alt_a)
                if sp >= min_spread_apr and sp > best_alt_sp:
                    best_alt_sp = sp
                    short_v = "HL" if hl_a > alt_a else alt_v
                    long_v = alt_v if hl_a > alt_a else "HL"
                    best_rec = {
                        "coin": coin,
                        "spread_apr": round(sp, 1),
                        "short_v": short_v,
                        "long_v": long_v,
                        "short_apr": round(max(hl_a, alt_a), 1),
                        "long_apr": round(min(hl_a, alt_a), 1),
                    }
            if best_rec is not None:
                found.append(best_rec)
        found.sort(key=lambda x: x["spread_apr"], reverse=True)
        return found[:max(1, int(limit))]
    except Exception:
        return []


async def fetch_top_funding_carry(
    client: httpx.AsyncClient,
    hl_oi_snapshots: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Backward-compatible helper returning the single widest normalized APR carry."""
    carries = await fetch_top_funding_carries(client, hl_oi_snapshots=hl_oi_snapshots, limit=1, min_spread_apr=15.0)
    return carries[0] if carries else None


async def fetch_hl_mids_fast(client: httpx.AsyncClient, ttl_sec: float = 15.0) -> dict[str, float]:
    """Shared cached Hyperliquid allMids fetcher (Item #18)."""
    global _HL_MIDS_CACHE
    now_m = time.monotonic()
    if _HL_MIDS_CACHE[1] and (now_m - _HL_MIDS_CACHE[0]) <= ttl_sec:
        return dict(_HL_MIDS_CACHE[1])
    try:
        r = await client.post(HL_INFO_URL, json={"type": "allMids"}, timeout=4.5)
        if r.status_code != 200:
            return dict(_HL_MIDS_CACHE[1])
        data = r.json()
        if not isinstance(data, dict):
            return {}
        out: dict[str, float] = {}
        for k, v in data.items():
            try:
                f = float(v)
                if f > 0 and math.isfinite(f):
                    out[str(k).upper()] = f
            except (TypeError, ValueError):
                continue
        if out:
            _HL_MIDS_CACHE = (now_m, out)
        return dict(out)
    except Exception:
        return dict(_HL_MIDS_CACHE[1])


async def fetch_defillama_chain_dex_volumes(
    client: httpx.AsyncClient,
    ttl_sec: float = 600.0,
) -> dict[str, dict[str, Any]]:
    """
    Item #13 fix: fetches REAL 24h DEX volume + 1d/7d rotation deltas per chain from DefiLlama ($0).
    Returns { 'SOL': {'vol_24h': float, 'change_1d': float|None, 'change_7d': float|None, 'ok': bool}, ... }.
    """
    global _LLAMA_DEX_CACHE
    now_m = time.monotonic()
    if _LLAMA_DEX_CACHE[1] and (now_m - _LLAMA_DEX_CACHE[0]) <= ttl_sec:
        return dict(_LLAMA_DEX_CACHE[1])

    async def _one(llama_name: str, lbl: str) -> tuple[str, dict[str, Any]]:
        try:
            r = await client.get(DEFILLAMA_DEX_URL.format(chain=llama_name), timeout=5.0)
            if r.status_code == 200:
                data = r.json() or {}
                v24 = float(data.get("total24h") or 0.0)
                c1 = float(data["change_1d"]) if data.get("change_1d") is not None else None
                c7 = float(data["change_7d"]) if data.get("change_7d") is not None else None
                if v24 > 0.0 and math.isfinite(v24):
                    return lbl, {"vol_24h": v24, "change_1d": c1, "change_7d": c7, "ok": True}
        except Exception as exc:
            logger.debug("DefiLlama DEX vol error (%s): %s", llama_name, exc)
        return lbl, {"vol_24h": 0.0, "change_1d": None, "change_7d": None, "ok": False}

    results = await asyncio.gather(*(_one(ln, lbl) for ln, lbl in _LLAMA_CHAIN_MAP))
    out = {lbl: rec for lbl, rec in results}
    if sum(1 for v in out.values() if v.get("ok")) >= 2:
        _LLAMA_DEX_CACHE = (now_m, out)
    return out


async def fetch_live_macro_snapshot(
    client: httpx.AsyncClient,
    ttl_sec: float = 600.0,
) -> dict[str, Any]:
    """
    Item #13 fix: REAL live macro data ($0, parallel, 10m TTL cache):
    - Hyperliquid metaAndAssetCtxs -> BTC, ETH, SOL, HYPE exact markPx, 24h %, OI ($), vol, funding.
    - CoinGecko /api/v3/global -> BTC.D, ETH.D, total market cap & 24h %.
    - Alternative.me /fng/?limit=1 -> Fear & Greed index + label.
    """
    global _LIVE_MACRO_CACHE
    now_m = time.monotonic()
    if _LIVE_MACRO_CACHE[1] and (now_m - _LIVE_MACRO_CACHE[0]) <= ttl_sec:
        return dict(_LIVE_MACRO_CACHE[1])

    async def _hl_meta() -> dict[str, dict[str, float]]:
        majors: dict[str, dict[str, float]] = {}
        try:
            r = await client.post(HL_INFO_URL, json={"type": "metaAndAssetCtxs"}, timeout=5.0)
            if r.status_code == 200:
                raw = r.json()
                if isinstance(raw, list) and len(raw) >= 2:
                    universe = (raw[0] or {}).get("universe") or []
                    ctxs = raw[1] or []
                    for u, c in zip(universe, ctxs):
                        nm = str((u or {}).get("name") or "").upper()
                        if nm not in ("BTC", "ETH", "SOL", "HYPE") or not isinstance(c, dict):
                            continue
                        mark_px = float(c.get("markPx") or 0.0)
                        prev_px = float(c.get("prevDayPx") or 0.0)
                        oi_coin = float(c.get("openInterest") or 0.0)
                        day_vlm = float(c.get("dayNtlVlm") or 0.0)
                        fr_1h = float(c.get("funding") or 0.0)
                        chg_24h = ((mark_px - prev_px) / prev_px * 100.0) if (mark_px > 0 and prev_px > 0) else 0.0
                        majors[nm] = {
                            "mark_px": mark_px,
                            "chg_24h": round(chg_24h, 2),
                            "oi_usd": round(oi_coin * mark_px, 0) if (oi_coin > 0 and mark_px > 0) else 0.0,
                            "vol_24h": round(day_vlm, 0),
                            "funding_apr": round(fr_1h * 24.0 * 365.0 * 100.0, 1),
                        }
        except Exception as exc:
            logger.debug("HL metaAndAssetCtxs macro error: %s", exc)
        return majors

    async def _cg_global() -> dict[str, float]:
        out: dict[str, float] = {}
        try:
            r = await client.get(COINGECKO_GLOBAL_URL, timeout=5.0)
            if r.status_code == 200:
                d = (r.json() or {}).get("data") or {}
                mcap_pct = d.get("market_cap_percentage") or {}
                if mcap_pct.get("btc"):
                    out["btc_d"] = round(float(mcap_pct["btc"]), 2)
                if mcap_pct.get("eth"):
                    out["eth_d"] = round(float(mcap_pct["eth"]), 2)
                if d.get("market_cap_change_percentage_24h_usd") is not None:
                    out["total_mcap_chg_24h"] = round(float(d["market_cap_change_percentage_24h_usd"]), 2)
                tot_usd = (d.get("total_market_cap") or {}).get("usd")
                if tot_usd:
                    out["total_mcap_usd"] = float(tot_usd)
        except Exception as exc:
            logger.debug("CoinGecko global macro error: %s", exc)
        return out

    async def _fng() -> dict[str, Any]:
        try:
            r = await client.get(ALTME_FNG_URL, timeout=5.0)
            if r.status_code == 200:
                rows = (r.json() or {}).get("data") or []
                if rows and isinstance(rows[0], dict):
                    return {
                        "fng_value": int(rows[0].get("value") or 0),
                        "fng_label": str(rows[0].get("value_classification") or "").strip(),
                    }
        except Exception as exc:
            logger.debug("Alternative.me F&G error: %s", exc)
        return {}

    majors, cg, fng = await asyncio.gather(_hl_meta(), _cg_global(), _fng())
    snap: dict[str, Any] = {"majors": majors, **cg, **fng}
    if majors or cg or fng:
        _LIVE_MACRO_CACHE = (now_m, snap)
    return snap


def compute_market_regime(
    hl_coin_bias: dict[str, dict[str, Any]] | None,
    velocity_count: int = 0,
    dip_count: int = 0,
    *,
    live_macro: dict[str, Any] | None = None,
    chain_vols: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Computes market regime using real BTC/ETH/SOL 24h returns, Fear & Greed, DEX delta & whale bias."""
    _ = dip_count
    lm = live_macro if isinstance(live_macro, dict) else {}
    majors = lm.get("majors") if isinstance(lm.get("majors"), dict) else {}
    chgs = [float(majors[c]["chg_24h"]) for c in ("BTC", "ETH", "SOL") if isinstance(majors.get(c), dict) and "chg_24h" in majors[c]]
    avg_chg = (sum(chgs) / len(chgs)) if chgs else 0.0
    fng_v = lm.get("fng_value")
    fng = int(fng_v) if fng_v is not None else 50

    if chgs:
        if avg_chg >= 3.0 or (avg_chg >= 1.5 and fng >= 60):
            return {"label": "RISK-ON", "color_key": "emerald", "summary": f"Majors averaging {avg_chg:+.1f}% (24h), F&G {fng}."}
        if avg_chg <= -3.0 or (avg_chg <= -1.5 and fng <= 35):
            return {"label": "RISK-OFF", "color_key": "crimson", "summary": f"Majors averaging {avg_chg:+.1f}% (24h), F&G {fng}."}

    lu_tot = su_tot = 0.0
    if isinstance(hl_coin_bias, dict):
        for coin in ("BTC", "ETH", "SOL"):
            rec = hl_coin_bias.get(coin)
            if isinstance(rec, dict):
                lu_tot += float(rec.get("long_usd") or 0.0)
                su_tot += float(rec.get("short_usd") or 0.0)
    tot = lu_tot + su_tot
    if tot >= 5_000_000.0:
        short_pct = su_tot / tot * 100.0
        if short_pct >= 68.0:
            return {"label": "WHALES SHORT", "color_key": "crimson", "summary": f"HL Top-40 whales {int(round(short_pct))}% short on majors."}
        if short_pct <= 32.0:
            return {"label": "WHALES LONG", "color_key": "emerald", "summary": f"HL Top-40 whales {int(round(100 - short_pct))}% long on majors."}

    if isinstance(chain_vols, dict):
        d1s = [float(v["change_1d"]) for v in chain_vols.values() if isinstance(v, dict) and v.get("ok") and v.get("change_1d") is not None]
        if d1s and (sum(d1s) / len(d1s)) >= 25.0:
            return {"label": "DEX EXPANSION", "color_key": "gold", "summary": "On-chain DEX volume accelerating across active chains."}
    if velocity_count >= 4:
        return {"label": "ACTIVE TAPE", "color_key": "gold", "summary": f"{velocity_count} verified 24h breakouts."}
    return {"label": "CHOP / NEUTRAL", "color_key": "cyan", "summary": "Mixed positioning — be selective."}


async def fetch_trending_pools_all_chains(
    client: httpx.AsyncClient,
    timeout: float = 8.0,
) -> dict[str, list[dict[str, Any]]]:
    async def _one(slug: str) -> tuple[str, list[dict[str, Any]]]:
        for attempt in range(2):
            try:
                r = await client.get(
                    GT_TRENDING_URL.format(network=slug),
                    params={"page": 1},
                    headers={"Accept": "application/json", "User-Agent": "hex-oracle/8.0"},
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
        vol_h24 = max(0.0, float(vol_d.get("h24") or 0.0))
        vol_h1 = max(0.0, float(vol_d.get("h1") or 0.0))
        fdv = float(attrs.get("market_cap_usd") or attrs.get("fdv_usd") or 0.0)
        liq = float(attrs.get("reserve_in_usd") or 0.0)
        chg_h24 = float(chg_d.get("h24") or 0.0)
        chg_h1 = float(chg_d.get("h1") or 0.0)
        buys_h1 = int(tx_h1.get("buys") or 0)
        sells_h1 = int(tx_h1.get("sells") or 0)
    except (TypeError, ValueError):
        return None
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
        "chain": chain_label, "symbol": sym[:14], "name": raw_name,
        "vol_h24": vol_h24, "vol_h1": vol_h1, "vel_ratio": vel_ratio,
        "fdv": fdv, "liq": liq, "chg_h24": chg_h24, "chg_h1": chg_h1,
        "buys_h1": buys_h1, "sells_h1": sells_h1, "age_h": age_h, "token_addr": token_addr,
    }


def _compute_gt_non_stable_chain_vols(pools_by_chain: dict[str, list[dict[str, Any]]], now_ts: float) -> dict[str, dict[str, Any]]:
    """Fallback when DefiLlama is unavailable: excludes stables/majors & deduplicates by base token address."""
    out: dict[str, dict[str, Any]] = {}
    for slug, lbl in PULSE_CHAINS:
        rows = pools_by_chain.get(slug) or []
        seen_toks: set[str] = set()
        v_sum = 0.0
        for p in rows[:20]:
            item = _parse_pool_entry(lbl, p, now_ts)
            if not item or item["symbol"].upper() in _PULSE_IGNORED_SYMS:
                continue
            dk = (item["token_addr"].lower() or item["symbol"].upper())
            if dk in seen_toks:
                continue
            seen_toks.add(dk)
            v_sum += item["vol_h24"]
        out[lbl] = {"vol_24h": v_sum, "change_1d": None, "change_7d": None, "ok": bool(rows)}
    return out


def _extract_narratives(parsed_all: list[dict[str, Any]]) -> list[tuple[str, int, list[str]]]:
    fresh_7d = [x for x in parsed_all if x["age_h"] <= 168.0 and x["symbol"].upper() not in _PULSE_IGNORED_SYMS] or parsed_all
    nar_buckets: dict[str, list[dict[str, Any]]] = {}
    for item in fresh_7d:
        hay = f"{item['symbol']} {item['name']}"
        for n_name, pat in _NARRATIVE_PATTERNS:
            if pat.search(hay):
                nar_buckets.setdefault(n_name, []).append(item)
                break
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
        top_syms = [f"${html.escape(it['symbol'])}" for it in sorted(items, key=lambda x: x["vol_h24"], reverse=True)[:3]]
        out.append((n_name, len(uniq), top_syms))
    return out


def _norm_chain_short(ch: str) -> str:
    c = str(ch or "").strip().lower()
    if c in ("sol", "solana"):
        return "SOL"
    if c == "base":
        return "BASE"
    if c in ("bsc", "bnb"):
        return "BSC"
    if c in ("eth", "ethereum"):
        return "ETH"
    if c in ("xlayer", "x-layer"):
        return "XLAYER"
    if c == "ink":
        return "INK"
    if c in ("ely", "elysium"):
        return "ELY"
    return c[:4].upper() if c else ""


def select_bot_top_signals(
    trader_stats: Any = None,
    macro_radars: Any = None,
    *,
    learning_ledger: dict[str, Any] | None = None,
    active_callouts: dict[Any, Any] | None = None,
    now_ts: float | None = None,
    max_tokens: int = 20,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """
    Item #13 fix: returns ALL verified 24h bot runners (up to max_tokens=20, NO [:2] slice!)
    merging trader_stats + learning_ledger + active_callouts (excluding rugs & retired Elysium).
    """
    ts = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    cutoff_tok = ts - 86400.0
    cutoff_pm = ts - 48 * 3600.0
    best_tokens: dict[tuple[str, str], dict[str, Any]] = {}

    def _consider_trade(rec: dict[str, Any], *, from_ledger: bool = False) -> None:
        if not isinstance(rec, dict) or bool(rec.get("is_rug")):
            return
        if str(rec.get("outcome") or "").strip().lower() == "rug":
            return
        if rec.get("alerted") is False:
            return
        raw_ch = str(rec.get("chain_id") or rec.get("chain") or "").strip().lower()
        ch = _norm_chain_short(raw_ch)
        if not ch or ch == "ELY" or raw_ch in ("ely", "elysium", ""):
            return
        raw_ts = float(rec.get("ts") or rec.get("entry_ts") or rec.get("alert_ts") or rec.get("opened_at") or rec.get("closed_at") or 0.0)
        if from_ledger and raw_ts < cutoff_tok:
            return
        if (not from_ledger) and raw_ts > 0.0 and raw_ts < cutoff_tok:
            return
        entry_mc = float(rec.get("entry_mcap") or rec.get("alert_mcap") or 0.0)
        peak_mc = float(rec.get("alert_peak_mcap") or rec.get("peak_mcap") or 0.0)
        pm = max(float(rec.get("peak_mult") or 0.0), float(rec.get("max_mult") or 0.0))
        if pm <= 0.0 and entry_mc > 0.0 and peak_mc > 0.0:
            pm = peak_mc / entry_mc
        last_liq = float(rec.get("peak_liq") or rec.get("last_liq") or rec.get("liq_usd") or 0.0)
        if peak_mc > 0.0 and last_liq > 0.0 and not is_sane_mcap_for_liq(peak_mc, last_liq):
            return
        if pm < 1.5:
            return
        cur_mcap = float(rec.get("cur_mcap") or rec.get("last_mcap") or peak_mc or entry_mc)
        if last_liq < 10_000.0 and entry_mc < 25_000.0:
            if not (pm >= 2.0 and (last_liq >= 4_000.0 or (entry_mc > 0.0 and cur_mcap >= entry_mc))):
                return
        ca = str(rec.get("raw_address") or rec.get("ca") or rec.get("token_address") or "").strip()
        sym = str(rec.get("symbol") or "").strip().lstrip("$")
        if not sym or sym.upper() in _PULSE_IGNORED_SYMS:
            return
        key = (ch, ca.lower() or sym.upper())
        buyers = rec.get("buyers")
        buyers_cnt = len(buyers) if isinstance(buyers, (list, set, tuple)) else int(rec.get("whales") or len(rec.get("entries") or {}) or 0)
        pm_val = round(pm, 2)
        prev = best_tokens.get(key)
        if prev is None or pm_val > prev["peak_mult"]:
            best_tokens[key] = {
                "symbol": sym[:14], "chain": ch, "ca": ca or (prev["ca"] if prev else ""),
                "peak_mult": pm_val, "entry_mcap": entry_mc or (prev["entry_mcap"] if prev else 0.0),
                "peak_mcap": peak_mc or (prev["peak_mcap"] if prev else 0.0),
                "buyers_cnt": max(buyers_cnt, prev["buyers_cnt"] if prev else 0),
            }

    if trader_stats is not None:
        for rec in (getattr(trader_stats, "active_trades", None) or {}).values():
            _consider_trade(rec)
        for rec in (getattr(trader_stats, "recent_closed", None) or [])[-200:]:
            _consider_trade(rec)
    if isinstance(learning_ledger, dict):
        for rec in learning_ledger.values():
            _consider_trade(rec, from_ledger=True)
    if isinstance(active_callouts, dict):
        for rec in active_callouts.values():
            _consider_trade(rec, from_ledger=True)

    top_toks = sorted(best_tokens.values(), key=lambda x: (x["peak_mult"], x["buyers_cnt"]), reverse=True)[:max(1, int(max_tokens))]

    pm_by_market: dict[str, tuple[tuple[float, float], dict[str, Any]]] = {}
    if macro_radars is not None:
        bets = getattr(macro_radars, "pm_tracked_bets", None)
        if isinstance(bets, dict):
            for rec in bets.values():
                if not isinstance(rec, dict) or (rec.get("resolved") is True and rec.get("won") is False):
                    continue
                b_ts = float(rec.get("entry_ts") or rec.get("ts") or rec.get("created_at") or 0.0)
                if b_ts > 0.0 and b_ts < cutoff_pm:
                    continue
                usd = float(rec.get("usd") or 0.0)
                title = str(rec.get("title") or "").strip()
                if usd < 5_000.0 or not title:
                    continue
                dk = str(rec.get("cond_id") or "").strip().lower() or title.lower()
                rk = (usd, b_ts)
                cand = {
                    "cond_id": str(rec.get("cond_id") or "").strip(), "title": title[:80],
                    "outcome": str(rec.get("outcome") or "Yes").strip()[:16],
                    "entry_px": max(0.01, min(0.99, float(rec.get("entry_px") or 0.5))),
                    "usd": usd, "trader_name": str(rec.get("trader_name") or "").strip()[:24],
                    "kind": str(rec.get("kind") or "").strip(),
                }
                if dk not in pm_by_market or rk > pm_by_market[dk][0]:
                    pm_by_market[dk] = (rk, cand)
    pm_candidates = [v[1] for v in sorted(pm_by_market.values(), key=lambda x: x[0], reverse=True)]
    return top_toks, pm_candidates[:5]


def compute_smart_flow_rotation(
    trader_stats: Any,
    *,
    window_sec: float = 7200.0,
    now_ts: float | None = None,
) -> list[tuple[str, float, float]]:
    """Aggregates recent non-fade whale buy USD per active chain (excludes Elysium)."""
    if trader_stats is None:
        return []
    now = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    cutoff = now - max(60.0, float(window_sec))
    allowed = {"solana", "base", "bsc", "ethereum", "xlayer", "ink"}
    totals: dict[str, float] = {}
    has_tier_fn = callable(getattr(trader_stats, "get_edge_tier", None))

    for tr in (getattr(trader_stats, "active_trades", None) or {}).values():
        if not isinstance(tr, dict):
            continue
        ch = str(tr.get("chain_id") or "").strip().lower()
        if ch not in allowed:
            continue
        for ent in (tr.get("entries") or {}).values():
            if not isinstance(ent, dict):
                continue
            ets = float(ent.get("entry_ts") or 0.0)
            usd = float(ent.get("buy_usd") or 0.0)
            if ets < cutoff or usd <= 0.0:
                continue
            h = str(ent.get("handle") or "").strip()
            if h and has_tier_fn and trader_stats.get_edge_tier(h, chain_id=ch) == "fade":
                continue
            totals[ch] = totals.get(ch, 0.0) + usd

    for rc in (getattr(trader_stats, "recent_closed", None) or []):
        if not isinstance(rc, dict):
            continue
        ch = str(rc.get("chain_id") or "").strip().lower()
        if ch not in allowed:
            continue
        ts_rc = float(rc.get("alert_ts") or rc.get("closed_at") or 0.0)
        usd_rc = float(rc.get("total_buy_usd") or 0.0)
        if ts_rc < cutoff or usd_rc <= 0.0:
            continue
        buyers = [str(b).strip() for b in (rc.get("buyers") or []) if b]
        if buyers and has_tier_fn and all(trader_stats.get_edge_tier(b, chain_id=ch) == "fade" for b in buyers):
            continue
        totals[ch] = totals.get(ch, 0.0) + usd_rc

    grand = sum(totals.values())
    if grand < 2_000.0:
        return []
    out: list[tuple[str, float, float]] = []
    for ch, usd in sorted(totals.items(), key=lambda kv: -kv[1]):
        pct = (usd / grand) * 100.0
        if pct >= 5.0:
            out.append((_norm_chain_short(ch), round(pct, 1), round(usd, 1)))
    return out


def build_market_pulse_html(
    pools_by_chain: dict[str, list[dict[str, Any]]],
    *,
    hl_coin_bias: dict[str, dict[str, Any]] | None = None,
    hl_liq_magnets: list[dict[str, Any]] | None = None,
    bot_token_signals: list[dict[str, Any]] | None = None,
    bot_pm_signals: list[dict[str, Any]] | None = None,
    smart_flow_rotation: list[tuple[str, float, float]] | None = None,
    top_carry: dict[str, Any] | None = None,
    top_carries: list[dict[str, Any]] | None = None,
    live_macro: dict[str, Any] | None = None,
    regime: dict[str, str] | None = None,
    pm_snapshots_count: int = 0,
    slot_label: str = "13:00 MSK",
    scanner_stats: dict[str, int] | None = None,
    branch_activity: dict[str, int] | None = None,
    now_ts: float | None = None,
) -> str:
    """X-style Market Pulse caption showing ALL 24h Top Calls, Top 3 Real Carries & Live Macro (<=1000 UTF-16)."""
    _ = (pools_by_chain, hl_liq_magnets, bot_pm_signals, pm_snapshots_count, scanner_stats, now_ts)
    tok_sigs = [x for x in (bot_token_signals or []) if isinstance(x, dict)][:15]
    reg = regime if isinstance(regime, dict) else compute_market_regime(hl_coin_bias, len(tok_sigs), 0, live_macro=live_macro)
    reg_lbl = html.escape(str(reg.get("label") or "NEUTRAL"))
    lines: list[str] = [f"<b>HEX // ORACLE · PULSE</b> · <code>{html.escape(slot_label)}</code> · <code>{reg_lbl}</code>"]

    # Compact live macro line
    lm = live_macro if isinstance(live_macro, dict) else {}
    majors = lm.get("majors") if isinstance(lm.get("majors"), dict) else {}
    m_bits: list[str] = []
    for c in ("BTC", "ETH", "SOL"):
        md = majors.get(c)
        if isinstance(md, dict) and float(md.get("mark_px") or 0.0) > 0:
            m_bits.append(f"{c} <code>{float(md.get('chg_24h') or 0.0):+.1f}%</code>")
    if lm.get("btc_d"):
        m_bits.append(f"BTC.D <code>{float(lm['btc_d']):.1f}%</code>")
    if lm.get("fng_value") is not None:
        m_bits.append(f"F&amp;G <code>{int(lm['fng_value'])}</code>")
    if m_bits:
        lines.append(" · ".join(m_bits))

    # ALL qualifying 24h calls (clickable GMGN links!)
    if tok_sigs:
        sig_lines: list[str] = []
        for i, it in enumerate(tok_sigs, 1):
            sym_e = html.escape(str(it.get("symbol") or ""))
            ta = str(it.get("ca") or "").strip()
            ch_raw = str(it.get("chain") or "")
            sym_html = (
                f'<a href="{html.escape(format_gmgn_token_url(ch_raw, ta), quote=True)}"><b>${sym_e}</b></a>'
                if ta else f"<b>${sym_e}</b>"
            )
            mc_s = f" · <code>{_fmt_usd_short(float(it.get('entry_mcap') or 0.0))}</code>" if float(it.get("entry_mcap") or 0.0) > 0 else ""
            sig_lines.append(f"{i}. {sym_html} <code>{html.escape(ch_raw)}</code> <b>×{float(it.get('peak_mult') or 0.0):.1f}</b>{mc_s}")
        lines.append(f"<blockquote><b>TOP CALLS 24H ({len(tok_sigs)})</b>\n" + "\n".join(sig_lines) + "</blockquote>")

    # Compact HL Whales Bias line
    if isinstance(hl_coin_bias, dict):
        hl_b_bits: list[str] = []
        for c_hl in ("BTC", "ETH", "SOL"):
            rec_hl = hl_coin_bias.get(c_hl)
            if not isinstance(rec_hl, dict):
                continue
            lu = float(rec_hl.get("long_usd") or 0.0)
            su = float(rec_hl.get("short_usd") or 0.0)
            tot_hl = lu + su
            if tot_hl <= 0.0:
                continue
            dom_hl = f"{int(round(lu / tot_hl * 100.0))}% L" if lu >= su else f"{int(round(su / tot_hl * 100.0))}% S"
            hl_b_bits.append(f"{c_hl} <code>{dom_hl}</code>")
        if hl_b_bits:
            lines.append("<b>HL Whales:</b> " + " · ".join(hl_b_bits))

    # Smart Flow Rotation (non-fade whale buys, last 2h)
    if smart_flow_rotation:
        sf_bits = [f"<code>{html.escape(str(ch))} {float(pct):.0f}%</code>" for ch, pct, _usd in smart_flow_rotation[:4]]
        if sf_bits:
            lines.append("<b>Smart Flow 2h:</b> " + " · ".join(sf_bits))

    # 24h Activity across all 6 topics
    if isinstance(branch_activity, dict) and sum(int(v or 0) for v in branch_activity.values()) > 0:
        act_order = ("SOL", "EVM", "L2", "CALL", "HL", "PM")
        act_bits = [f"{k} {int(branch_activity.get(k) or 0)}" for k in act_order]
        lines.append("<b>Activity 24h:</b> <code>" + " · ".join(act_bits) + "</code>")

    # Compact Top PM Smart Bet line
    pm_sigs = [x for x in (bot_pm_signals or []) if isinstance(x, dict)]
    if pm_sigs:
        top_pm = pm_sigs[0]
        pm_usd_s = _fmt_usd_short(float(top_pm.get("usd") or 0.0))
        pm_out_s = html.escape(str(top_pm.get("outcome") or "YES").upper()[:6])
        pm_px_i = int(round(max(0.01, min(0.99, float(top_pm.get("entry_px") or 0.5))) * 100.0))
        pm_t_s = html.escape(str(top_pm.get("title") or "").strip()[:48])
        if pm_t_s:
            lines.append(f"<b>PM:</b> <code>{pm_usd_s} {pm_out_s} {pm_px_i}¢</code> — {pm_t_s}")

    # Top 3 accurate carries
    carries = [c for c in (top_carries or []) if isinstance(c, dict) and float(c.get("spread_apr") or 0.0) >= 15.0][:3]
    if not carries and isinstance(top_carry, dict) and float(top_carry.get("spread_apr") or 0.0) >= 15.0:
        carries = [top_carry]
    if carries:
        c_bits = [
            f"<b>${html.escape(str(c['coin']))}</b> <code>{float(c['spread_apr']):.0f}%</code> ({html.escape(str(c['short_v']))}/{html.escape(str(c['long_v']))})"
            for c in carries
        ]
        lines.append("<b>Carries:</b> " + " · ".join(c_bits))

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
    active_callouts: dict[Any, Any] | None = None,
    scanner_stats: dict[str, int] | None = None,
    force_slot_label: str | None = None,
) -> bool:
    """Sends the silent 2x/day X Terminal Dark Market Pulse to 📊 PULSE & DIGEST (NEVER falls back to APEX)."""
    global _PULSE_INFLIGHT
    if not group_ui or not getattr(group_ui, "group_chat_id", "") or macro_radars is None:
        return False
    if force_slot_label:
        slot_id, slot_label = "", force_slot_label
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
        # Item #9: NEVER fall back to APEX topic!
        logger.warning("Market Pulse skipped: digest topic missing")
        return False

    _PULSE_INFLIGHT = True
    try:
        hl_oi = getattr(macro_radars, "hl_oi_snapshots", None) or {}
        pools_by_chain, llama_vols, hl_mids_fetched, top_carries, live_macro = await asyncio.gather(
            fetch_trending_pools_all_chains(client),
            fetch_defillama_chain_dex_volumes(client),
            fetch_hl_mids_fast(client),
            fetch_top_funding_carries(client, hl_oi_snapshots=hl_oi, limit=5),
            fetch_live_macro_snapshot(client),
        )
        now_ts = datetime.now(timezone.utc).timestamp()
        parsed_all: list[dict[str, Any]] = []
        for slug, lbl in PULSE_CHAINS:
            for p in (pools_by_chain.get(slug) or [])[:20]:
                item = _parse_pool_entry(lbl, p, now_ts)
                if item:
                    parsed_all.append(item)

        if sum(1 for v in llama_vols.values() if isinstance(v, dict) and v.get("ok")) >= 2:
            chain_vols: dict[str, dict[str, Any]] = llama_vols
            rotation_source = "DefiLlama"
        else:
            chain_vols = _compute_gt_non_stable_chain_vols(pools_by_chain, now_ts)
            rotation_source = "GT non-stable"

        hl_mids: dict[str, float] = dict(getattr(macro_radars, "_hl_mark_prices", None) or {})
        hl_mids.update(hl_mids_fetched or {})
        hl_bias = getattr(macro_radars, "hl_coin_bias", None) or {}
        hl_pos = getattr(macro_radars, "hl_whale_positions", None) or {}
        hl_liq_magnets = compute_hl_liq_magnets(hl_pos, hl_mids, max_items=3)

        bot_token_signals, bot_pm_signals = select_bot_top_signals(
            trader_stats, macro_radars, learning_ledger=learning_ledger, active_callouts=active_callouts, now_ts=now_ts, max_tokens=20
        )
        smart_flow = compute_smart_flow_rotation(trader_stats, now_ts=now_ts)
        regime = compute_market_regime(hl_bias, len(bot_token_signals), 0, live_macro=live_macro, chain_vols=chain_vols)
        narratives = [(nm, cnt) for nm, cnt, _ in _extract_narratives(parsed_all)]
        pm_cnt = len(getattr(macro_radars, "pm_snapshots", None) or {})
        top_carry = top_carries[0] if top_carries else None

        branch_activity: dict[str, int] = {"SOL": 0, "EVM": 0, "L2": 0, "CALL": 0, "HL": 0, "PM": 0}
        cutoff_24h = now_ts - 86400.0
        for rec_ll in (learning_ledger or {}).values():
            if not isinstance(rec_ll, dict) or rec_ll.get("shadow_only"):
                continue
            if float(rec_ll.get("ts") or 0.0) < cutoff_24h:
                continue
            src_ll = str(rec_ll.get("source") or "").strip().lower()
            ch_ll = str(rec_ll.get("chain") or "").strip().lower()
            if src_ll == "callouts":
                branch_activity["CALL"] += 1
            elif ch_ll in ("xlayer", "x-layer", "ink"):
                branch_activity["L2"] += 1
            elif ch_ll == "solana":
                branch_activity["SOL"] += 1
            elif ch_ll in ("base", "bsc", "ethereum", "eth"):
                branch_activity["EVM"] += 1
        for hl_rec in (getattr(macro_radars, "hl_tracked_alerts", None) or {}).values():
            if isinstance(hl_rec, dict) and float(hl_rec.get("entry_ts") or 0.0) >= cutoff_24h:
                branch_activity["HL"] += 1
        for pm_rec in (getattr(macro_radars, "pm_tracked_bets", None) or {}).values():
            if isinstance(pm_rec, dict) and float(pm_rec.get("entry_ts") or pm_rec.get("ts") or 0.0) >= cutoff_24h:
                branch_activity["PM"] += 1

        msg_html = build_market_pulse_html(
            pools_by_chain,
            hl_coin_bias=hl_bias,
            hl_liq_magnets=hl_liq_magnets,
            bot_token_signals=bot_token_signals,
            bot_pm_signals=bot_pm_signals,
            smart_flow_rotation=smart_flow,
            top_carry=top_carry,
            top_carries=top_carries,
            live_macro=live_macro,
            regime=regime,
            pm_snapshots_count=pm_cnt,
            slot_label=slot_label,
            scanner_stats=scanner_stats,
            branch_activity=branch_activity,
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
                    top_carries=top_carries,
                    live_macro=live_macro,
                    hot_narratives=narratives,
                    pm_snapshots_count=pm_cnt,
                    rotation_source=rotation_source,
                )
                msg_id = await send_photo_fn(
                    client, cfg, png_bytes, msg_html,
                    chat_id=group_ui.group_chat_id, message_thread_id=tid, disable_notification=True,
                )
            except Exception as exc:
                logger.warning("Market Pulse PNG send failed, falling back to text: %s", exc)
        if not msg_id:
            msg_id = await send_text_fn(
                client, cfg, msg_html,
                chat_id=group_ui.group_chat_id, message_thread_id=tid, disable_notification=True,
            )
        if msg_id:
            prev_mid = int(getattr(macro_radars, "last_market_pulse_msg_id", 0) or 0)
            if prev_mid > 0 and prev_mid != msg_id and delete_msg_fn is not None:
                try:
                    await delete_msg_fn(client, cfg, group_ui.group_chat_id, prev_mid)
                except Exception:
                    pass
            macro_radars.last_market_pulse_msg_id = int(msg_id)
            if slot_id:
                macro_radars.last_market_pulse_slot = slot_id
            macro_radars._dirty = True
            if hasattr(macro_radars, "save"):
                macro_radars.save(force=True)
            logger.info("🗺 Market Pulse (%s) sent to PULSE & DIGEST", slot_id or slot_label)
            return True
        return False
    finally:
        _PULSE_INFLIGHT = False
