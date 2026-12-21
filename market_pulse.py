from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import logging
import re
from typing import Any, Awaitable, Callable

import httpx

logger = logging.getLogger("dexscreener-bot")

_PULSE_INFLIGHT = False

GT_TRENDING_URL = "https://api.geckoterminal.com/api/v2/networks/{network}/trending_pools"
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
    """Returns (slot_id, label) at 06:00 UTC (AM / 09:00 MSK) or 18:00 UTC (PM / 21:00 MSK)."""
    dt = now_utc or datetime.now(timezone.utc)
    if dt.hour in (6, 7):
        return (f"{dt.strftime('%Y-%m-%d')}:AM", "09:00 MSK")
    if dt.hour in (18, 19):
        return (f"{dt.strftime('%Y-%m-%d')}:PM", "21:00 MSK")
    return None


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
    try:
        vol_h24 = float(((attrs.get("volume_usd") or {}).get("h24")) or 0.0)
        fdv = float(attrs.get("market_cap_usd") or attrs.get("fdv_usd") or 0.0)
        liq = float(attrs.get("reserve_in_usd") or 0.0)
        chg_h24 = float(((attrs.get("price_change_percentage") or {}).get("h24")) or 0.0)
    except (TypeError, ValueError):
        return None
    if vol_h24 < 0.0:
        vol_h24 = 0.0
    age_h = 9999.0
    created_str = str(attrs.get("pool_created_at") or "").strip()
    if created_str:
        try:
            dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
            age_h = max(0.0, (now_ts - dt.timestamp()) / 3600.0)
        except Exception:
            pass
    return {
        "chain": chain_label,
        "symbol": sym[:14],
        "name": raw_name,
        "vol_h24": vol_h24,
        "fdv": fdv,
        "liq": liq,
        "chg_h24": chg_h24,
        "age_h": age_h,
    }


def build_market_pulse_html(
    pools_by_chain: dict[str, list[dict[str, Any]]],
    *,
    hl_coin_bias: dict[str, dict[str, Any]] | None = None,
    pm_snapshots_count: int = 0,
    slot_label: str = "AM",
    scanner_stats: dict[str, int] | None = None,
    now_ts: float | None = None,
) -> str:
    """Builds a crisp, zero-fluff 2x/day Market Map message in Telegram HTML."""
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

    total_vol = sum(chain_vols.values())
    lines: list[str] = [f"🗺 <b>MARKET PULSE · {html.escape(slot_label)}</b>"]

    # 1. Chain Flow Rotation
    rot_lines: list[str] = []
    for _, lbl in sorted(PULSE_CHAINS, key=lambda pair: chain_vols.get(pair[1], 0.0), reverse=True):
        v = chain_vols.get(lbl, 0.0)
        if total_vol <= 0.0:
            rot_lines.append(f"<code>{lbl:4}</code> —")
            continue
        sh = v / total_vol
        rot_lines.append(f"<code>{lbl:4}</code> {_vol_bar(sh)} <b>{int(round(sh * 100))}%</b> (<code>{_fmt_usd_short(v)}</code>)")
    lines.append("<blockquote><b>Chain Rotation (24h trending vol)</b>\n" + "\n".join(rot_lines) + "</blockquote>")

    # 2. Hot Narratives (deterministic zero-LLM clusters across fresh <7d pools)
    fresh_7d_real = [x for x in parsed_all if x["age_h"] <= 168.0]
    used_fallback = not bool(fresh_7d_real)
    fresh_7d = fresh_7d_real or parsed_all
    nar_buckets: dict[str, list[dict[str, Any]]] = {}
    for item in fresh_7d:
        hay = f"{item['symbol']} {item['name']}"
        for n_name, pat in _NARRATIVE_PATTERNS:
            if pat.search(hay):
                nar_buckets.setdefault(n_name, []).append(item)
    if nar_buckets:
        ranked_nar = sorted(
            nar_buckets.items(),
            key=lambda kv: (len({it["symbol"].upper() for it in kv[1]}), sum(it["vol_h24"] for it in kv[1])),
            reverse=True,
        )[:3]
        n_lines: list[str] = []
        for n_name, items in ranked_nar:
            uniq_syms: set[str] = {it["symbol"].upper() for it in items}
            top_syms = []
            seen_s: set[str] = set()
            for it in sorted(items, key=lambda x: x["vol_h24"], reverse=True):
                sl = it["symbol"].upper()
                if sl not in seen_s:
                    seen_s.add(sl)
                    top_syms.append(f"${html.escape(it['symbol'])}")
                if len(top_syms) >= 3:
                    break
            n_lines.append(f"• <b>{html.escape(n_name)}</b> ({len(uniq_syms)}): {', '.join(top_syms)}")
        nar_hdr = "\n<b>Hot Narratives</b>\n" if used_fallback else "\n<b>Hot Narratives (&lt;7d)</b>\n"
        lines.append(nar_hdr + "\n".join(n_lines))

    # 3. Top-3 Fresh Runners (<48h), excluding majors/stables and low-liq pools
    runners_raw = [
        x
        for x in parsed_all
        if x["age_h"] <= 48.0
        and x["chg_h24"] >= 20.0
        and x["fdv"] >= 50_000.0
        and x["liq"] >= 10_000.0
        and x["symbol"].upper() not in _PULSE_IGNORED_SYMS
    ]
    runners_raw.sort(key=lambda x: (x["vol_h24"] * max(1.0, min(5.0, x["chg_h24"] / 100.0))), reverse=True)
    runners_48h: list[dict[str, Any]] = []
    seen_runners: set[tuple[str, str]] = set()
    for it in runners_raw:
        rk = (it["chain"], it["symbol"].upper())
        if rk in seen_runners:
            continue
        seen_runners.add(rk)
        runners_48h.append(it)
        if len(runners_48h) >= 3:
            break
    if runners_48h:
        r_lines: list[str] = []
        for it in runners_48h:
            age_s = f"{int(round(it['age_h']))}h" if it["age_h"] >= 1.0 else "<1h"
            r_lines.append(
                f"• <b>${html.escape(it['symbol'])}</b> <i>{it['chain']}</i> · "
                f"<code>{_fmt_usd_short(it['fdv'])}</code> · <b>+{int(round(it['chg_h24']))}%</b> · "
                f"liq {_fmt_usd_short(it['liq'])} · {age_s}"
            )
        lines.append("\n<b>Fresh Runners (&lt;48h)</b>\n" + "\n".join(r_lines))

    # 4. Macro Pulse (HL Top-25 + PM count)
    macro_bits: list[str] = []
    if isinstance(hl_coin_bias, dict):
        hl_parts: list[str] = []
        for coin in ("BTC", "ETH", "SOL"):
            rec = hl_coin_bias.get(coin)
            if not isinstance(rec, dict):
                continue
            lu = float(rec.get("long_usd") or 0.0)
            su = float(rec.get("short_usd") or 0.0)
            tot = lu + su
            if tot <= 0.0:
                continue
            if lu >= su:
                hl_parts.append(f"{coin} {int(round(lu / tot * 100))}L")
            else:
                hl_parts.append(f"{coin} {int(round(su / tot * 100))}S")
        if hl_parts:
            macro_bits.append("HL: " + " · ".join(hl_parts))
    if pm_snapshots_count > 0:
        macro_bits.append(f"PM: {int(pm_snapshots_count)} mkts")
    if macro_bits:
        lines.append("\n<i>" + html.escape(" | ".join(macro_bits)) + "</i>")
    if isinstance(scanner_stats, dict):
        ws_n = int(scanner_stats.get("ws_events") or 0)
        tok_n = int(scanner_stats.get("tokens_seen") or 0)
        al_n = int(scanner_stats.get("alerts_sent") or 0)
        if ws_n or tok_n or al_n:
            lines.append(
                f"<i>Scanner alive: {ws_n} events · {tok_n} tokens watched · {al_n} alerts (strict filters)</i>"
            )

    return "\n".join(lines)


async def maybe_send_market_pulse(
    *,
    client: httpx.AsyncClient,
    cfg: Any,
    group_ui: Any,
    macro_radars: Any,
    send_text_fn: Callable[..., Awaitable[int | None]],
    scanner_stats: dict[str, int] | None = None,
) -> bool:
    """Sends the silent 2x/day Market Map to FOMO COMBO (_4), deduplicated via macro_radar_state.json."""
    global _PULSE_INFLIGHT
    if not group_ui or not getattr(group_ui, "group_chat_id", "") or macro_radars is None:
        return False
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
        msg_html = build_market_pulse_html(
            pools_by_chain,
            hl_coin_bias=getattr(macro_radars, "hl_coin_bias", None),
            pm_snapshots_count=len(getattr(macro_radars, "pm_snapshots", None) or {}),
            slot_label=slot_label,
            scanner_stats=scanner_stats,
        )
        msg_id = await send_text_fn(
            client,
            cfg,
            msg_html,
            chat_id=group_ui.group_chat_id,
            message_thread_id=tid,
            disable_notification=True,
        )
        if msg_id:
            macro_radars.last_market_pulse_slot = slot_id
            macro_radars._dirty = True
            macro_radars.save(force=True)
            logger.info("🗺 Market Pulse (%s) sent to PULSE & DIGEST", slot_id)
            return True
        return False
    finally:
        _PULSE_INFLIGHT = False
