from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
import html
import json
import logging
import os
import re
import signal
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from alpha_hunter import AlphaHunter
from chart_renderer import (
    fetch_elysium_ohlcv,
    render_digest_card_png,
    render_token_chart_png,
    render_token_splash_png,
)
from cloud_bridge import CloudBridge, build_full_sync_payload
from config import Config
from fomo_tracker import (
    ElysiumFomoRadar,
    FomoDirectory,
    MUTED_SOLO_TRADERS,
    VIP_FOMO_TRADERS,
    check_evm_multichain_security,
    explorer_address_url,
    explorer_tx_url,
    is_blocked_kol_handle,
    is_blocked_kol_wallet,
    is_ignored_token,
)
from group_ui import DEFAULT_EMOJI_FALLBACKS, GroupUIConfig
from macro_radars import MacroRadarsEngine
from callouts_engine import CalloutsEngine
from formatting_ui import (
    _VALID_SOL_MINT_RE,
    _is_valid_token_address,
    format_usd,
    format_pct,
    format_age,
    _extract_pair_age_min,
    _ru_whales,
    extract_links,
    format_compact_num,
    _format_mc_delta,
    _is_low_effort_thesis,
    build_live_mc_button,
    extract_buys_sells,
    compute_signal_score,
    _format_age_and_sec_rows,
    build_metrics_blockquote,
    _pack_lines_38,
    format_socials_inline,
    _extract_metrics_blockquote,
    _replace_metrics_blockquote,
    patch_metrics_blockquote_live,
    apply_jupiter_price_overlay,
    _strip_raw_urls,
    _risk_gauge_label,
    _patch_keyboard_action_row,
    _trim_caption_html,
    select_best_pair,
    is_one_sided_dex_pair,
    _is_mature_token,
    _early_badge,
    _is_sideways_accumulation_entry,
    _has_volume_breakout,
    compute_alpha_score,
    _check_anti_chase,
    format_buyer_links_html,
    format_fomo_token_url,
    format_gmgn_token_url,
    is_sane_mcap_for_liq,
    confirm_peak_mcap_tick,
    extract_risk_flags,
    crossed_x_milestones,
    cap_header_tags,
    format_thesis_quote_block,
    _truncate_dos_handle,
    detect_onchain_catalyst,
    build_digest_keyboard,
    PreChartEventEngine,
    build_position_guard_keyboard,
    detect_pre_chart_holder_surge,
    detect_pre_chart_vol_ignition,
    estimate_dip_drawdown_pct,
    evaluate_conviction_entry_badge,
    evaluate_fading_peak_signal,
    evaluate_lp_drain_signal,
    evaluate_midcap_accumulation,
    evaluate_position_guard_alerts,
    evaluate_revival_signal,
    evaluate_smart_dip_reclaim,
    evaluate_weak_5m_signal,
    format_conviction_entry_line,
    format_fading_peak_reply,
    format_lp_drain_reply,
    format_position_guard_event_dm,
    format_revival_reply,
    format_weak_5m_reply,
    build_entry_plan_html,
)
from web_intel import (
    DEX_TOKENS_URL,
    GECKO_NETWORK_SLUGS,
    set_emoji_provider,
    _redact_secrets,
    request_json_safe,
    fetch_dex_token_cached,
    fetch_geckoterminal_token_pairs,
    geckoterminal_pool_to_dex_pair,
    get_cached_live_pair,
    put_cached_live_pair,
    fetch_jupiter_v3_prices,
    fetch_fomo_social_leaders,
    fetch_pumpfun_social_leaders,
    fetch_solana_roundtrip_quote_impact,
    fetch_twitter_info,
    call_llm_with_fallback,
    verify_twitter_url,
)
from market_pulse import (
    compute_hl_liq_magnets,
    fetch_hl_mids_fast,
    fetch_live_macro_snapshot,
    fetch_top_funding_carries,
    fetch_top_funding_carry,
    maybe_send_market_pulse,
    select_bot_top_signals,
)
from paper_trader import (
    PaperTraderEngine,
    MAX_OPEN_BY_MARKET as _PAPER_MAX_OPEN,
    MEME_ALLOWED_CHAINS as _PAPER_MEME_CHAINS,
    MEME_ALLOWED_SETUPS as _PAPER_MEME_SETUPS,
    MEME_TIER1_SETUPS as _PAPER_TIER1_SETUPS,
)
from telegram_io import (
    _ALERT_RENDERED_TEXT_CACHE,
    _ALERT_META_CACHE,
    bind_fomo_radar,
    _get_msg_lock,
    _get_token_lock,
    _prune_lru,
    _cache_alert_html,
    _get_cached_alert_html,
    _get_cached_alert_markup,
    _is_cached_alert_photo,
    _get_active_tab,
    send_telegram_message,
    pin_telegram_message,
    unpin_telegram_message,
    delete_telegram_message,
    export_recent_sent_msgs,
    send_telegram_photo,
    send_telegram_document,
    edit_telegram_caption,
    edit_alert_smart,
    edit_telegram_message,
    answer_callback_query,
    edit_telegram_reply_markup,
    is_dead_message,
)
from digest_ui import bind_digest_ui_providers, format_digest_tab_caption


from evm_wss_radar import EVM_WSS_CHAINS, run_evm_multichain_wss_loops
from scam_firewall import (
    SetupCircuitBreaker,
    check_entry_volume_quality,
    evaluate_evm_firewall,
    evaluate_evm_volume_candidate,
    evaluate_jupiter_dip_reclaim_candidate,
    evaluate_jupiter_volume_candidate,
    evaluate_solana_firewall,
)
from solana_explorer import (
    check_chain_dex_paid,
    check_solana_creator_balance_pct,
    check_solana_dex_paid,
    detect_solana_bundles,
    fetch_solana_deep_snapshot,
    run_pumpportal_ws_loop,
    run_solana_shadow_ws_loop,
)
from trader_stats import TraderStatsEngine

# Подключаем встроенный ончейн-скилл launch-check (Gkisokay/crypto-skills)
LAUNCH_CHECK_DIR = Path(__file__).resolve().parent / "launch_check_pkg"
if LAUNCH_CHECK_DIR.exists() and str(LAUNCH_CHECK_DIR) not in sys.path:
    sys.path.insert(0, str(LAUNCH_CHECK_DIR))

LAUNCH_CHECK_SUPPORTED_CHAINS = {
    "elysium",
    "ethereum",
    "base",
    "bsc",
    "xlayer",
    "ink",
    "robinhood",
    "hyperevm",
    "solana",
}
_L2_ALPHA_CHAINS = frozenset({"xlayer", "ink"})
_EVM_ALL_CHAINS: tuple[str, ...] = ("base", "bsc", "ethereum", "xlayer", "ink")


def _topic_slot_for_chain(chain: str) -> str:
    c = str(chain or "").strip().lower()
    if c == "solana":
        return "solana"
    if c in ("xlayer", "x-layer", "ink"):
        return "xlayer_ink"
    return "multichain"


def _topic_title_for_slot(slot: str) -> str:
    if slot == "xlayer_ink":
        return "X LAYER · INK"
    if slot == "solana":
        return "SOLANA"
    return "EVM MULTICHAIN"
_LAUNCH_CHECK_SEMAPHORES: dict[int, asyncio.Semaphore] = {}
_LAUNCH_CHECK_CACHE: dict[str, tuple[float, str]] = {}
_LAUNCH_CHECK_IN_FLIGHT: dict[str, asyncio.Task[Any]] = {}
_AUTO_AI_SUMMARY_SENT: set[str] = set()


def _get_launch_check_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    lid = id(loop)
    sem = _LAUNCH_CHECK_SEMAPHORES.get(lid)
    if sem is None:
        if len(_LAUNCH_CHECK_SEMAPHORES) > 4:
            _LAUNCH_CHECK_SEMAPHORES.clear()
        sem = asyncio.Semaphore(1)
        _LAUNCH_CHECK_SEMAPHORES[lid] = sem
    return sem
_LAST_MILESTONE_CHECK_MONO: float = 0.0
_LAST_SHADOW_REPRICE_MONO: float = 0.0
_LAST_VOL_RADAR_MONO: float = 0.0
_DIGEST_SENT_DAYS_MEM: set[str] = set()


def _merge_last_digest_day(day_str: str) -> None:
    d = str(day_str or "").strip()
    if not d:
        return
    _DIGEST_SENT_DAYS_MEM.add(d)
    if _TRADER_STATS is not None and d > str(getattr(_TRADER_STATS, "last_digest_day", "") or ""):
        _TRADER_STATS.last_digest_day = d
        _TRADER_STATS._dirty = True
_VOL_RADAR_SOL_IDX: int = 0
_VOL_RADAR_EVM_IDX: int = 0
_VOL_RADAR_L2_IDX: int = 0
_VOL_RADAR_SEEN: dict[str, float] = {}
_VOL_RADAR_SENT_TS: list[float] = []
_EVM_VOL_RADAR_SENT_TS: list[float] = []
_L2_VOL_RADAR_SENT_TS: list[float] = []
_INFLIGHT_VOL_BREAKOUTS: set[str] = set()
_SMART_DIP_SENT_TS: list[float] = []
_EVM_SMART_DIP_SENT_TS: list[float] = []
_L2_SMART_DIP_SENT_TS: list[float] = []
_INFLIGHT_SMART_DIPS: set[str] = set()


def _should_cache_security_block(reason: str) -> bool:
    r_low = str(reason or "").strip().lower()
    if not r_low:
        return True
    return not any(tok in r_low for tok in ("unavailable", "timeout", "busy", "rate limit", "429", "rpc error"))
_USER_POSITIONS_CACHE: dict[str, dict[str, Any]] = {}
_USER_POSITIONS_LAST_PULL_MONO: float = 0.0
_POS_CONFIRM_STATE: dict[str, dict[str, Any]] = {}
_LAST_ALPHA_SCAN_MONO: float = 0.0
_LAST_SOL_DEV_DUMP_MONO: float = 0.0
_LAST_STREAM_WATCHDOG_MONO: float = 0.0
_WATCHDOG_PERSIST: dict[str, Any] = {}
_STREAM_HEALTH: dict[str, dict[str, Any]] = {}
_LAST_TELEMETRY_LOG_MONO: float = 0.0
_TELEMETRY_STARTED_AT: int = int(time.time())
_STREAM_TELEMETRY: dict[str, Any] = {
    "evm_wss_raw": {},
    "evm_wss_ev": {},
    "helius_ws": {},
    "alerts_sent": {},
}
_INFLIGHT_EDGE_CMD_IDS: set[int] = set()
_BACKGROUND_TASKS: set[asyncio.Task[Any]] = set()
_SNAP_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_MISSING_CARD_CACHE: dict[tuple[str, int], float] = {}
_FOMO_DIR: FomoDirectory | None = None
_FOMO_RADAR: ElysiumFomoRadar | None = None
_ALPHA_HUNTER: AlphaHunter | None = None
_TRADER_STATS: TraderStatsEngine | None = None
_GROUP_UI: GroupUIConfig | None = None
_CLOUD_BRIDGE: CloudBridge | None = None
_MACRO_RADARS: MacroRadarsEngine | None = None
_CALLOUTS: CalloutsEngine | None = None

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_KEY_PARAM_RE = re.compile(r"([?&](?:key|api_key|api-key|apikey|token)=)[^&\s'\"]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)






def _on_bg_done(task: asyncio.Task[Any]) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    try:
        exc = task.exception()
    except Exception:
        return
    if exc is not None:
        logger.warning("Фоновая задача упала: %s: %s", type(exc).__name__, _redact_secrets(exc))


def _spawn_bg(coro: Any) -> asyncio.Task[Any]:
    """Запускает фоновую задачу с сильной ссылкой и логированием неперехваченных ошибок."""
    try:
        task = asyncio.create_task(coro)
    except RuntimeError:
        coro.close()
        raise
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_on_bg_done)
    return task


















def _ui_emoji(slot: str) -> str:
    if _GROUP_UI is not None:
        return _GROUP_UI.emoji(slot)
    return DEFAULT_EMOJI_FALLBACKS.get(slot, "🔥")


def _fomo_token_url(chain_id: str, address: str) -> str:
    return format_gmgn_token_url(chain_id, address)


def _fomo_profile_url(handle: str) -> str:
    # Item #1: NEVER fabricate fomo.family or guessed x.com links!
    _ = handle
    return ""


def _buyer_links(
    handle: str,
    *,
    chain: str = "",
    wallet: str = "",
    bold: bool = False,
    include_wallet_links: bool = True,
    token_ca: str = "",
    role: str = "",
) -> str:
    w = str(wallet or "").strip()
    prof: dict[str, Any] = {}
    if _FOMO_DIR is not None:
        h_l = str(handle or "").strip().lower().lstrip("@")
        item = (_FOMO_DIR.by_handle or {}).get(h_l) if h_l else None
        if isinstance(item, dict):
            prof = item
            if not w:
                w = str(item.get("solana" if str(chain or "").lower() == "solana" else "evm") or "").strip()
        elif w and hasattr(_FOMO_DIR, "lookup_wallet"):
            item_w = _FOMO_DIR.lookup_wallet(w)
            if isinstance(item_w, dict):
                prof = item_w
    return format_buyer_links_html(
        handle,
        profile_url="",
        chain=chain,
        wallet=w,
        bold_handle=bold,
        include_wallet_links=include_wallet_links,
        verified_x_url=str(prof.get("x_url") or ""),
        source=str(prof.get("external_source") or ""),
        role=role,
        token_ca=token_ca,
    )


# Настройка логирования
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("hex-oracle")
logging.getLogger("httpx").setLevel(logging.WARNING)

class BotRuntimeStats:
    """Счётчики работы бота для удалённой проверки с телефона через /status."""

    def __init__(self) -> None:
        self.started_at: float = time.time()
        self.cycles: int = 0
        self.alerts_sent: int = 0
        self.paused: bool = False
        self.last_model_used: str = "-"
























_MAX_SITE_BYTES = 262_144




















def _run_launch_check_sync(token_address: str, chain_id: str | None) -> dict[str, Any]:
    """Синхронный запуск ончейн-скилла launch-check (вызывается в отдельном потоке)."""
    import launch_check as lc
    import creator as cr
    import creator_network as cn
    import dump_explainer as de
    import serial_launcher as sl

    lc.MAX_LOGS = 35_000
    lc.FUNDING_BUDGET_S = 25
    cr.MAX_HISTORY_SECONDS = 15
    sl.SERIAL_MAX_SECONDS = 20
    sl.SOURCE_FUNDING_SECONDS = 12
    cn.CREATOR_NETWORK_SECONDS = 20
    de.DUMP_SECONDS = 30
    de.DUMP_LOG_CAP = 30_000
    return lc.check(token_address, chain=chain_id)


ONCHAIN_SUMMARY_PROMPT = (
    "You condense an on-chain launch-check report into an ultra-short, accurate English summary for a trader. "
    "STRICT RULES:\n"
    "- NEVER fabricate or distort facts.\n"
    "- DO NOT mention 'no v2 router / sell simulation skipped' (normal on Uniswap v4).\n"
    "- DO NOT add a 'Limitations' section or complain about timeouts/RPC — ONLY report verified, actionable facts.\n"
    "- NO long 0x hashes, NO FUD, NO markdown asterisks **.\n"
    "Strictly 3 short bullets starting with •:\n"
    "• Dev: (% held, sold/burned, wallet age / tx count / other launches if known)\n"
    "• Launch (first 3m): (wallets & % bought, snipers/bundles, remaining vs sold)\n"
    "• Contract / LP / Dump: (contract traps, LP control / hooks, and who dumped if available)"
)




async def format_launch_check_telegram(
    client: httpx.AsyncClient,
    cfg: Config,
    r: dict[str, Any],
    stats: BotRuntimeStats | None = None,
    elysium_snap: dict[str, Any] | None = None,
) -> str:
    """Компактная, точная русская ончейн-карточка на основе полного официального отчёта launch_check.fmt(r) + Explorer API."""
    import launch_check as lc

    sym = html.escape(str(r.get("symbol") or "TOKEN"))
    chain_raw = str(r.get("chain") or "").lower()
    chain = html.escape(chain_raw.upper())
    addr_raw = str(r.get("address") or "")
    addr = html.escape(addr_raw)

    lines = [f"{_ui_emoji('check')} <b>${sym}</b> · <code>{chain}</code> · DEEP"]

    # Берём полный официальный текстовый отчёт из launch_check.fmt(r) — включая
    # новые модули dump_explainer, creator_network, serial_launcher, flags, notes и cant_check!
    full_official_report = lc.fmt(r)
    # Вырезаем сырой список 12 адресов топ-холдеров из текста для ИИ (мы их красиво выводим ниже с FOMO-никами)
    report_for_llm = re.sub(
        r"Top holders[^\n]*:\n(?:\s+0x[0-9a-fA-F]+[^\n]*\n|\s+[1-9A-HJ-NP-Za-km-z]{32,44}[^\n]*\n)+",
        "",
        full_official_report,
    )

    launch = r.get("launch") or {}
    creator_addr = str(launch.get("creator") or r.get("creator") or "")
    creator_share = float(r.get("creator_share") or 0.0) * 100.0
    if not creator_addr and elysium_snap and elysium_snap.get("creator"):
        creator_addr = str(elysium_snap["creator"])
        creator_share = float(elysium_snap.get("creator_pct") or 0.0)
    flags_list = r.get("flags") or []

    translated_bullets: str | None = None
    if cfg.openai_api_key:
        fast_cfg = replace(
            cfg,
            openai_model=cfg.openai_fallback_model or cfg.openai_model,
            openai_fallback_model=cfg.openai_model,
        )
        tmp_stats = stats or BotRuntimeStats()
        summary = await call_llm_with_fallback(
            client, fast_cfg, ONCHAIN_SUMMARY_PROMPT, report_for_llm[:4500], tmp_stats
        )
        if summary and not summary.startswith("⚠️"):
            translated_bullets = summary.replace("**", "").strip()

    if translated_bullets:
        lines.append("")
        lines.append(html.escape(translated_bullets))
    else:
        if launch:
            lines.append(f"👤 <b>Dev holds:</b> {creator_share:.1f}%")
        if flags_list:
            for fl in flags_list[:4]:
                lines.append(f"• {html.escape(str(fl)[:160])}")
        else:
            lines.append("✅ No red flags found across checked items")

    if creator_addr:
        short_dev = f"{creator_addr[:6]}...{creator_addr[-4:]}" if len(creator_addr) > 12 else creator_addr
        dev_url = explorer_address_url(chain_raw, creator_addr)
        funder_note = ""
        if elysium_snap and elysium_snap.get("creator_funder"):
            f_addr = str(elysium_snap["creator_funder"])
            f_url = explorer_address_url("elysium", f_addr)
            f_eth = float(elysium_snap.get("creator_funder_eth") or 0.0)
            funder_note = f' • funder: <a href="{html.escape(f_url, quote=True)}">{f_addr[:6]}..{f_addr[-4:]}</a> ({f_eth:.2f})'
        lines.append(
            f'\n{_ui_emoji("user")} <b>Dev wallet:</b> <a href="{html.escape(dev_url, quote=True)}">{html.escape(short_dev)}</a> ({creator_share:.1f}%){funder_note}'
        )

    holders = (r.get("holders") or {}).get("top") or []
    # Приоритет для FOMO-холдеров и Топ-5 людей: Explorer API (полный Топ-50) > launch-check holders
    if elysium_snap and elysium_snap.get("ok"):
        big_contracts = [(a, p) for a, p in (elysium_snap.get("contracts_top") or []) if p >= 5.0]
        if big_contracts:
            c_parts = [
                f'<a href="{html.escape(explorer_address_url("elysium", a), quote=True)}">{a[:6]}..{a[-4:]}</a> ({p:.1f}%)'
                for a, p in big_contracts[:2]
            ]
            lines.append(f"{_ui_emoji('bank')} <b>Large contracts:</b> {' · '.join(c_parts)}")
        fomo_h = elysium_snap.get("fomo_holders") or []
        if fomo_h:
            fh_str = " · ".join(
                f"{_buyer_links(h, chain='elysium', bold=False, include_wallet_links=False)} ({p:.2f}%)"
                for h, p in fomo_h[:6]
            )
            lines.append(f"{_ui_emoji('gem')} <b>FOMO whales in Top-50:</b> {fh_str}")
        p_top = (elysium_snap.get("people_top") or [])[:5]
        if p_top:
            top_str = " · ".join(f"{p:.1f}%" for _, p in p_top)
            lines.append(f"{_ui_emoji('whale')} <b>Top-5 holders (EOA):</b> {top_str} (Top-10: {float(elysium_snap.get('people_top10_pct') or 0.0):.1f}%)")
    else:
        if _FOMO_DIR is not None and holders:
            fomo_holders: list[str] = []
            for x in holders:
                h_addr = str(x.get("address") or "")
                matched = _FOMO_DIR.lookup_wallet(h_addr)
                if matched:
                    h_name = html.escape(str(matched["handle"]))
                    fomo_holders.append(
                        f"{_buyer_links(str(matched['handle']), chain=chain_raw, wallet=h_addr, bold=False, include_wallet_links=False)} ({float(x['share']) * 100:.1f}%)"
                    )
            if fomo_holders:
                lines.append(f"{_ui_emoji('gem')} <b>FOMO whales holding:</b> {' · '.join(fomo_holders[:6])}")

        people_top = [x for x in holders if str(x.get("kind", "")).startswith("person")][:5]
        if people_top:
            top_str = " · ".join(f"{float(x['share']) * 100:.1f}%" for x in people_top)
            lines.append(f"{_ui_emoji('whale')} <b>Top-5 holders (EOA):</b> {top_str}")

    lines.append(f"{_ui_emoji('ca')} <code>{addr}</code>")
    return "\n".join(lines)


async def run_and_reply_launch_check(
    client: httpx.AsyncClient,
    cfg: Config,
    chain_id: str,
    token_address: str,
    reply_to_message_id: int | None = None,
    chat_id: str | None = None,
    message_thread_id: int | None = None,
    targets: list[tuple[str, int, int | None]] | None = None,
    manual: bool = False,
    deep: bool = False,
) -> None:
    """Асинхронно запускает гибридную ончейн-проверку (Explorer API + launch-check) с кэшем 10 мин."""
    async def _deliver(msg_text: str, markup: dict[str, Any] | None = None) -> None:
        if targets:
            for t_chat, t_reply_id, t_thread_id in targets:
                await send_telegram_message(
                    client,
                    cfg,
                    msg_text,
                    reply_markup=markup,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                )
        else:
            await send_telegram_message(
                client,
                cfg,
                msg_text,
                reply_markup=markup,
                chat_id=chat_id,
                reply_to_message_id=reply_to_message_id,
                message_thread_id=message_thread_id,
            )

    if not LAUNCH_CHECK_DIR.exists():
        if manual:
            await _deliver("⚠️ launch-check module not found.")
        return

    norm_chain = chain_id.lower() if chain_id else ""
    best_pair: dict[str, Any] | None = None
    pair_addresses: set[str] = set()
    age_hours: float = 0.0

    # За 0.3 сек берём DexScreener/GeckoTerminal-метаданные: сеть, возраст, адреса всех пулов
    if norm_chain == "xlayer":
        pairs = await fetch_geckoterminal_token_pairs(client, "xlayer", [token_address], ttl_sec=10.0, timeout=8.0)
        tdata = {"pairs": pairs}
    else:
        tdata = await request_json_safe(
            client, "GET", DEX_TOKENS_URL.format(address=token_address), timeout=8.0, max_retries=1
        )
        pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
        if (not isinstance(pairs, list) or not pairs) and token_address.lower().startswith("0x") and norm_chain in ("", "ink"):
            fb_ch = "ink" if norm_chain == "ink" else "xlayer"
            fb_pairs = await fetch_geckoterminal_token_pairs(client, fb_ch, [token_address], ttl_sec=10.0, timeout=8.0)
            if fb_pairs:
                pairs = fb_pairs
                if not norm_chain:
                    norm_chain = fb_ch
    if isinstance(pairs, list) and pairs:
        if not norm_chain:
            addr_low = token_address.lower()
            exact_pairs = [
                p
                for p in pairs
                if str((p.get("baseToken") or {}).get("address") or "").lower() == addr_low
            ]
            if exact_pairs:
                top_exact = max(
                    exact_pairs,
                    key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0.0),
                )
                norm_chain = str(top_exact.get("chainId") or "").lower()
            else:
                norm_chain = str(pairs[0].get("chainId") or "").lower()
        best_pair = select_best_pair(pairs, norm_chain, token_address)
        for p in pairs:
            if (
                str(p.get("chainId") or "").lower() == norm_chain
                and str((p.get("baseToken") or {}).get("address") or "").lower() == token_address.lower()
                and p.get("pairAddress")
            ):
                pair_addresses.add(str(p["pairAddress"]).lower())
        created_ms = (best_pair or {}).get("pairCreatedAt")
        if created_ms:
            age_hours = max(0.0, (time.time() * 1000.0 - float(created_ms)) / 3_600_000.0)

    if norm_chain == "solana" and not os.getenv("HELIUS_API_KEY") and not os.getenv("RPC_SOLANA"):
        if manual:
            await _deliver(
                "⚠️ On-chain <code>launch-check</code> on <b>Solana</b> requires a free <code>HELIUS_API_KEY</code> from helius.dev (1M credits/mo free). Elysium/Base/BSC work without keys."
            )
        return

    if norm_chain and norm_chain not in LAUNCH_CHECK_SUPPORTED_CHAINS:
        if manual:
            await _deliver(
                f"⚠️ Chain <code>{html.escape(norm_chain)}</code> is not yet supported in launch-check."
            )
        return

    # При ручном /check добавляем 1 чистый ряд кнопок (🤖 Paper Buy строго в ЛС владельца!)
    check_markup: dict[str, Any] | None = None
    if manual and norm_chain:
        chk_row: list[dict[str, str]] = [
            {"text": "GMGN", "url": cfg.gmgn_url_template.format(chain=norm_chain, address=token_address)},
        ]
        if (
            not targets
            and norm_chain in ("solana", "base", "bsc", "xlayer", "ink")
            and str(chat_id or "") == str(cfg.telegram_chat_id)
            and not str(chat_id or "").startswith("-")
        ):
            ch_s = "sol" if norm_chain == "solana" else norm_chain
            chk_row.append({"text": "🤖 Paper Buy", "callback_data": f"pp:mbuy:{ch_s}:{token_address}"})
        check_markup = {"inline_keyboard": [chk_row]}

    cache_key = f"{norm_chain}:{token_address.lower()}:{'deep' if deep else 'fast'}"
    cached = _LAUNCH_CHECK_CACHE.get(cache_key)
    if cached and (time.monotonic() - cached[0] < 600.0):
        await _deliver(cached[1], markup=check_markup)
        return

    # Если этот же контракт уже проверяется в фоне, ждём его вместо двойной нагрузки на RPC
    existing_task = _LAUNCH_CHECK_IN_FLIGHT.get(cache_key)
    if existing_task and not existing_task.done():
        try:
            await existing_task
        except Exception:
            pass
        cached = _LAUNCH_CHECK_CACHE.get(cache_key)
        if cached:
            await _deliver(cached[1], markup=check_markup)
            return

    timeout_sec = 300.0 if manual else 120.0

    async def _execute() -> str:
        async with _get_launch_check_semaphore():
            elysium_snap: dict[str, Any] | None = None
            tw_line: str | None = None
            logger.info("🕵️‍♂️ Старт глубокого launch-check для %s (%s)...", token_address, norm_chain or "auto")
            try:
                result = await asyncio.wait_for(
                    asyncio.to_thread(_run_launch_check_sync, token_address, norm_chain or None),
                    timeout=timeout_sec,
                )
                report_html = await format_launch_check_telegram(client, cfg, result, elysium_snap=elysium_snap)
            except (Exception, SystemExit):
                raise
            _LAUNCH_CHECK_CACHE[cache_key] = (time.monotonic(), report_html)
            _prune_lru(_LAUNCH_CHECK_CACHE, max_size=200, drop=50)
            return report_html

    task = asyncio.create_task(_execute())
    _LAUNCH_CHECK_IN_FLIGHT[cache_key] = task
    try:
        report_html = await task
        await _deliver(report_html, markup=check_markup)
        logger.info("✅ Ончейн launch-check для %s отправлен в Telegram.", token_address)
    except asyncio.TimeoutError:
        logger.warning("⏱ Ончейн launch-check для %s превысил таймаут %.0f сек.", token_address, timeout_sec)
        if manual:
            await _deliver(
                f"⏱ On-chain check for <code>{html.escape(token_address)}</code> timed out after {int(timeout_sec)}s (public RPC busy)."
            )
    except (Exception, SystemExit) as exc:
        safe_exc = _redact_secrets(exc)
        logger.warning("Ошибка ончейн launch-check для %s: %s", token_address, safe_exc)
        if manual:
            await _deliver(
                f"⚠️ launch-check error for <code>{html.escape(token_address)}</code>:\n<code>{html.escape(safe_exc[:300])}</code>"
            )
    finally:
        if _LAUNCH_CHECK_IN_FLIGHT.get(cache_key) is task:
            _LAUNCH_CHECK_IN_FLIGHT.pop(cache_key, None)


def _build_multichain_holders_blockquote(
    chain: str,
    ca: str,
    sec_data: dict[str, Any] | None = None,
    fomo_h_data: dict[str, Any] | None = None,
) -> str:
    """Строит компактный 3–4-строчный блок [Холдеры] для Base / ETH / BSC (GoPlus + FOMO holders)."""
    exp_label, exp_tpl = _MULTICHAIN_EXPLORERS.get(chain, ("Expl", "https://dexscreener.com/" + chain + "/{ca}"))
    exp_url = html.escape(exp_tpl.format(ca=ca), quote=True)
    dex_raw_url = (
        f"https://www.geckoterminal.com/x-layer/tokens/{ca}"
        if chain in ("xlayer", "x-layer")
        else f"https://dexscreener.com/{chain}/{ca}"
    )
    dex_url = html.escape(dex_raw_url, quote=True)
    ch_short = "ETH" if chain == "ethereum" else chain.upper()
    h_lines = [f"<b>HOLDERS · {html.escape(ch_short)}</b>"]
    if isinstance(sec_data, dict) and sec_data.get("ok"):
        flags: list[str] = []
        if sec_data.get("is_honeypot"):
            flags.append("HONEYPOT")
        if sec_data.get("cannot_buy"):
            flags.append("Cannot buy")
        if sec_data.get("owner_change_balance"):
            flags.append("Modifies balances")
        if sec_data.get("selfdestruct"):
            flags.append("Selfdestruct")
        if sec_data.get("transfer_pausable"):
            flags.append("Trading pausable")
        bt = float(sec_data.get("buy_tax_pct") or 0.0)
        st = float(sec_data.get("sell_tax_pct") or 0.0)
        if bt >= 2.0 or st >= 2.0:
            flags.append(f"Tax {bt:.0f}/{st:.0f}%")
        if sec_data.get("slippage_modifiable"):
            flags.append("Modifiable tax")
        if sec_data.get("is_blacklisted"):
            flags.append("Blacklist")
        if sec_data.get("is_mintable"):
            flags.append("Mint")
        if sec_data.get("can_reclaim"):
            flags.append("Reclaim")
        if sec_data.get("is_proxy"):
            flags.append("Proxy")
        if flags:
            h_lines.append("⚠️ <b>Risks:</b> <code>" + html.escape(" · ".join(flags[:4])) + "</code>")

        dev_p = float(sec_data.get("dev_pct") or 0.0)
        t1_p = float(sec_data.get("top1_pct") or 0.0)
        t10_p = float(sec_data.get("top10_pct") or 0.0)
        h_cnt = int(sec_data.get("holder_count") or 0)
        lp_lock = sec_data.get("lp_locked_pct")
        stat_parts = [f"<b>Dev</b> <code>{dev_p:.1f}%</code>", f"<b>Top-1</b> <code>{t1_p:.1f}%</code>", f"<b>Top-10</b> <code>{t10_p:.1f}%</code>"]
        if h_cnt > 0:
            stat_parts.append(f"<b>Holders</b> <code>{format_compact_num(h_cnt)}</code>")
        if lp_lock is not None:
            stat_parts.append(f"<b>LP Lock</b> <code>{float(lp_lock):.0f}%</code>")
        h_lines.append(" · ".join(stat_parts[:3]))
        if len(stat_parts) > 3:
            h_lines.append(" · ".join(stat_parts[3:]))

    f_list = (fomo_h_data or {}).get("holders") or []
    f_tot = int((fomo_h_data or {}).get("total_holders") or len(f_list))
    if f_list:
        top_parts: list[str] = []
        for fh in f_list[:4]:
            fh_name = str(fh.get("handle") or "").strip().lstrip("@")
            fh_usd = float(fh.get("value_usd") or fh.get("usd_value") or 0.0)
            if fh_name:
                top_parts.append(
                    f"{_buyer_links(fh_name, chain=chain_id, wallet=str(fh.get('evm') or fh.get('wallet') or ''), bold=False, include_wallet_links=False)} {format_usd(fh_usd)}"
                )
        if top_parts:
            h_lines.append(f"<b>FOMO ({f_tot}):</b> " + " · ".join(top_parts))
    h_lines.append(f'<a href="{exp_url}">{exp_label}</a> · <a href="{dex_url}">DexScreener</a>')
    return "<blockquote>" + "\n".join(h_lines) + "</blockquote>"


async def run_and_reply_solana_dm_check(
    client: httpx.AsyncClient,
    cfg: Config,
    mint: str,
    *,
    reply_to_message_id: int | None = None,
    chat_id: str | None = None,
    message_thread_id: int | None = None,
) -> None:
    """Мгновенный Pro-Terminal чек Solana-минта по голому адресу в личке владельца."""
    clean_mint = str(mint or "").strip()
    target_chat = str(chat_id or cfg.telegram_chat_id)
    if not _VALID_SOL_MINT_RE.fullmatch(clean_mint):
        return
    tdata = await request_json_safe(
        client, "GET", DEX_TOKENS_URL.format(address=clean_mint), timeout=8.0, max_retries=1
    )
    pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
    bp = select_best_pair(pairs, "solana", clean_mint) if isinstance(pairs, list) and pairs else None
    if not bp:
        await send_telegram_message(
            client,
            cfg,
            f"⚠️ Solana pool for <code>{html.escape(clean_mint)}</code> not found on DexScreener.",
            chat_id=target_chat,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id,
        )
        return

    p_addrs = {
        str(p.get("pairAddress") or "").strip()
        for p in (pairs or [])
        if isinstance(p, dict) and p.get("pairAddress")
    }
    links = extract_links({}, bp)
    snap, paid_info, tw_res = await asyncio.gather(
        fetch_solana_deep_snapshot(
            client,
            clean_mint,
            p_addrs,
            cfg.helius_api_key,
            _FOMO_DIR,
            sol_shadow_wallets=(_ALPHA_HUNTER.sol_shadow_wallets if _ALPHA_HUNTER is not None else None),
        ),
        check_solana_dex_paid(client, clean_mint, _FOMO_RADAR.sol_dex_paid_cache if _FOMO_RADAR else None),
        fetch_twitter_info(client, links.get("twitter", ""), clean_mint) if links.get("twitter") else asyncio.sleep(0, result=(None, "")),
        return_exceptions=True,
    )
    if not isinstance(snap, dict):
        snap = {"ok": False}
    if not isinstance(paid_info, dict):
        paid_info = {}
    tw_line = tw_res[0] if isinstance(tw_res, tuple) and len(tw_res) >= 1 else None

    cr_ms = bp.get("pairCreatedAt")
    age_min = max(0.0, (time.time() * 1000.0 - float(cr_ms)) / 60_000.0) if cr_ms else None
    if snap.get("ok") and cfg.helius_api_key:
        try:
            snap["bundle"] = await detect_solana_bundles(client, clean_mint, snap, cfg.helius_api_key, cr_ms)
        except Exception:
            pass

    sym_raw = str((bp.get("baseToken") or {}).get("symbol") or "TOKEN")
    mcap = bp.get("marketCap") or bp.get("fdv")
    mcap_val = float(mcap or 0.0)
    liq_usd = float((bp.get("liquidity") or {}).get("usd") or 0.0)
    vol_h1 = (bp.get("volume") or {}).get("h1")
    pc_m5 = (bp.get("priceChange") or {}).get("m5")
    pc_h1 = (bp.get("priceChange") or {}).get("h1")
    buys, sells, buys_pct = extract_buys_sells(bp, age_min)
    sec_line = format_sec_compact(snap) if snap.get("ok") else ""

    tags = ["SOL"]
    early_b = _early_badge(mcap_val)
    if early_b:
        tags.append(early_b)
    if paid_info.get("is_paid"):
        tags.append("💎 DEX PAID")
    lines = [
        f"{_ui_emoji('check')} <b>CHECK · ${html.escape(sym_raw)}</b>  <i>{' · '.join(tags)}</i>",
        build_metrics_blockquote(
            mcap, liq_usd, vol_h1, pc_m5, pc_h1, age_min, sec_text=sec_line, buys=buys, sells=sells, buys_pct=buys_pct
        ),
    ]
    soc_s = format_socials_inline(links, tw_line)
    if soc_s:
        lines.append(soc_s)
    lines.append(f"<code>{html.escape(clean_mint)}</code>")
    full_html = "\n".join(lines)

    dex_url = str(bp.get("url") or f"https://dexscreener.com/solana/{clean_mint}")
    sol_url = f"https://solscan.io/token/{clean_mint}"
    markup = build_pro_keyboard(
        cfg=cfg,
        token_address=clean_mint,
        dex_url=dex_url,
        tx_url=sol_url,
        cur_mcap=mcap,
        entry_mcap=mcap_val,
        topic_slot="solana",
        tx_label="Solscan",
        chain="solana",
    )
    if str(target_chat) == str(cfg.telegram_chat_id) and not str(target_chat).startswith("-"):
        kb_rows = list((markup or {}).get("inline_keyboard") or [])
        kb_rows.append([
            {"text": "🤖 Paper Buy", "callback_data": f"pp:mbuy:sol:{clean_mint}"},
            {"text": "📊 Portfolio", "callback_data": "pp:dash"},
        ])
        markup = {"inline_keyboard": kb_rows}
    chart_png = await _render_live_chart_for_pair(
        client, bp, age_min, entry_mcap=mcap_val, buys_pct=buys_pct, network="solana"
    )
    msg_id: int | None = None
    is_photo = False
    if chart_png:
        msg_id = await send_telegram_photo(
            client,
            cfg,
            chart_png,
            full_html,
            reply_markup=markup,
            chat_id=target_chat,
            message_thread_id=message_thread_id,
        )
        is_photo = bool(msg_id)
    if not msg_id:
        msg_id = await send_telegram_message(
            client,
            cfg,
            full_html,
            reply_markup=markup,
            chat_id=target_chat,
            reply_to_message_id=reply_to_message_id,
            message_thread_id=message_thread_id,
        )
    if msg_id:
        _cache_alert_html(
            target_chat,
            msg_id,
            full_html,
            markup,
            is_photo=is_photo,
            active_tab="overview",
            meta={"entry_mcap": mcap_val, "ca": clean_mint.lower()},
        )
        if snap.get("ok"):
            _SNAP_CACHE[clean_mint.lower()] = (time.monotonic(), snap)
            _prune_lru(_SNAP_CACHE, max_size=300, drop=80)
        if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
            card_item = {
                "card_key": f"{target_chat}:{int(msg_id)}",
                "ca": clean_mint.lower(),
                "chat_id": target_chat,
                "msg_id": int(msg_id),
                "thread_id": message_thread_id,
                "is_photo": is_photo,
                "entry_mcap": mcap_val,
                "overview_html": full_html,
                "markup": markup,
                "active_tab": "overview",
            }
            snaps_payload = (
                [{"ca": clean_mint.lower(), "holders_html": build_holders_blockquote(snap, clean_mint, chain="solana")}]
                if snap.get("ok")
                else None
            )
            _spawn_bg(_CLOUD_BRIDGE.push_sync(client, cards=[card_item], snapshots=snaps_payload))








def format_sec_compact(snap: dict[str, Any] | None) -> str:
    """Dark Cockpit: emits ONLY real ⚠️ risk warnings (empty string when clean)."""
    if not snap or not snap.get("ok"):
        return ""
    parts: list[str] = []
    if _ALPHA_HUNTER is not None and snap.get("creator"):
        r_meta = _ALPHA_HUNTER.get_rugger_dev(str(snap.get("creator") or ""))
        if r_meta:
            parts.append(f"⚠️ RUGGER ({int(r_meta.get('count') or 2)})")
    if snap.get("rugged"):
        parts.append("⚠️ RUGGED")
    if snap.get("mint_active"):
        parts.append("⚠️ Mint")
    if snap.get("freeze_active"):
        parts.append("⚠️ Freeze")
    if snap.get("has_toxic_ext"):
        parts.append(f"⚠️ {str(snap.get('toxic_reason') or 'Token2022')}")
    lp_locked = snap.get("lp_locked_pct")
    if lp_locked is not None and float(lp_locked) < 80.0:
        parts.append(f"⚠️ LP {float(lp_locked):.0f}%")
    if snap.get("has_v4_lp_trap"):
        parts.append("⚠️ LP RISK")
    if snap.get("has_custom_v4_hook"):
        parts.append("⚠️ Custom Hook")
    if snap.get("has_upgradable_proxy"):
        parts.append("⚠️ Proxy")
    if snap.get("has_active_owner"):
        parts.append("⚠️ Owner")
    elif snap.get("is_custom_contract") and not snap.get("is_verified") and not snap.get("has_upgradable_proxy"):
        parts.append("⚠️ Custom")

    creator_pct = float(snap.get("creator_pct") or 0.0)
    if creator_pct >= 5.0:
        parts.append(f"⚠️ Dev {creator_pct:.0f}%")

    bundle = snap.get("bundle") if isinstance(snap.get("bundle"), dict) else None
    b_pct = float((bundle or {}).get("pct") or 0.0)
    fresh_pct = float((bundle or {}).get("fresh_pct") or 0.0)
    fresh_cnt = int((bundle or {}).get("fresh_wallets") or 0)
    early_pct = float((bundle or {}).get("early_insiders_pct") or 0.0)
    early_cnt = int((bundle or {}).get("early_insiders_cnt") or 0)
    top10 = float(snap.get("people_top10_pct") or 0.0)
    top1 = float(snap.get("top1_pct") or 0.0)
    if b_pct >= 12.0:
        parts.append(f"⚠️ Bundle {b_pct:.0f}%")
    elif top10 >= 50.0:
        parts.append(f"⚠️ Top-10 {top10:.0f}%")

    if top1 >= 6.0:
        parts.append(f"⚠️ Top-1 {top1:.0f}%")
    if fresh_cnt >= 2 and fresh_pct >= 10.0:
        parts.append(f"⚠️ Fresh {fresh_pct:.0f}%")
    if early_cnt >= 3 and early_pct >= 20.0 and b_pct < 12.0:
        parts.append(f"⚠️ Early {early_pct:.0f}%")

    pool_pct = float(snap.get("pool_pct") or 0.0)
    is_sol_snap = str(snap.get("chain") or "elysium").lower() == "solana"
    if 0.0 < pool_pct < 3.0 and (not is_sol_snap or lp_locked is None or float(lp_locked) < 80.0):
        parts.append(f"⚠️ Thin LP {pool_pct:.1f}%")
    elif pool_pct >= 90.0:
        parts.append(f"⚠️ Pool {pool_pct:.0f}%")

    return " · ".join(parts)








def build_pro_keyboard(
    cfg: Config,
    token_address: str,
    dex_url: str,
    tx_url: str,
    cur_mcap: float | int | None,
    entry_mcap: float = 0.0,
    topic_slot: str = "combo",
    handle: str = "",
    token_muted: bool = False,
    trader_muted: bool = False,
    tx_label: str = "Tx",
    chain: str = "elysium",
) -> dict[str, Any]:
    """v7 ultra-clean 1-row terminal keyboard: [⚡ GMGN] [MC]."""
    _ = (dex_url, tx_url, topic_slot, handle, token_muted, trader_muted, tx_label)
    c_low = str(chain or "elysium").strip().lower()
    is_sol = c_low == "solana"
    ca = token_address if is_sol else (token_address.lower() if token_address.startswith("0x") else token_address)
    gmgn_chain = {
        "solana": "sol",
        "elysium": "elysium",
        "base": "base",
        "ethereum": "eth",
        "eth": "eth",
        "bsc": "bsc",
        "bnb": "bsc",
        "xlayer": "xlayer",
        "x-layer": "xlayer",
        "ink": "ink",
    }.get(c_low, "elysium")
    gmgn_url = cfg.gmgn_url_template.format(chain=gmgn_chain, address=token_address)
    return {
        "inline_keyboard": [
            [
                {"text": "⚡ GMGN", "url": gmgn_url},
                build_live_mc_button(ca, cur_mcap, entry_mcap),
                {"text": "📌 Track", "callback_data": f"trk:{ca}"},
            ]
        ]
    }




















def build_holders_blockquote(
    snap: dict[str, Any],
    token_address: str,
    fomo_holders_data: dict[str, Any] | None = None,
    chain: str = "elysium",
) -> str:
    """Компактная вкладка [Холдеры] (3–4 строки чистого сигнала: риски, Дев + Топ-1/Топ-10, инсайдеры, Топ-3 FOMO)."""
    eff_chain = str(snap.get("chain") or chain or "elysium").lower()
    pool_p = float(snap.get("pool_pct") or 0.0)
    lp_locked = snap.get("lp_locked_pct")
    risk_flags: list[str] = []
    if snap.get("mint_active"):
        risk_flags.append("⚠️ <b>Mint</b>")
    if snap.get("freeze_active"):
        risk_flags.append("⚠️ <b>Freeze</b>")
    if snap.get("has_toxic_ext"):
        risk_flags.append(f"⚠️ <b>{html.escape(str(snap.get('toxic_reason') or 'Token2022'))}</b>")
    if lp_locked is not None and float(lp_locked) < 80.0:
        risk_flags.append(f"⚠️ <b>LP</b> <code>{float(lp_locked):.0f}%</code>")
    if snap.get("has_v4_lp_trap"):
        risk_flags.append("⚠️ <b>LP RISK</b>")
    if snap.get("has_custom_v4_hook"):
        h_risks = ", ".join(str(x) for x in (snap.get("v4_hook_risks") or [])[:2])
        risk_flags.append(f"⚠️ <b>Hook</b> <i>({html.escape(h_risks)})</i>" if h_risks else "⚠️ <b>Custom Hook</b>")
    if snap.get("has_active_owner"):
        risk_flags.append("⚠️ <b>Owner</b>")
    if snap.get("has_upgradable_proxy"):
        risk_flags.append("⚠️ <b>Proxy</b>")
    if 0.0 < pool_p < 3.0 and (eff_chain != "solana" or lp_locked is None or float(lp_locked) < 80.0):
        risk_flags.append(f"⚠️ <b>Thin LP</b> <code>{pool_p:.1f}%</code>")
    elif pool_p >= 90.0:
        risk_flags.append(f"⚠️ <b>Pool</b> <code>{pool_p:.0f}%</code>")

    hdr_tag = " · <i>Custom</i>" if snap.get("is_custom_contract") else (" · 🟢 <i>Clean</i>" if not risk_flags else "")
    lines = [f"<b>HOLDERS</b>{hdr_tag}"]
    if risk_flags:
        lines.append(" · ".join(risk_flags))

    # Dev + Top-1 / Top-10 concentration
    creator = str(snap.get("creator") or "")
    if creator:
        short_dev = f"{creator[:6]}..{creator[-4:]}"
        dev_url = html.escape(explorer_address_url(eff_chain, creator), quote=True)
        dev_pct = float(snap.get("creator_pct") or 0.0)
        dev_st = str(snap.get("dev_status") or "")
        dev_st_map = {
            "держит": "holding",
            "продал всё": "sold all",
            "сжёг": "burned",
            "в пул": "in LP",
            "не брал": "0 bought",
        }
        dev_st_en = dev_st_map.get(dev_st, dev_st)
        st_part = f" <i>({html.escape(dev_st_en)})</i>" if (dev_st_en and dev_st_en != "holding") else ""
        lines.append(f'<b>Dev</b> <a href="{dev_url}">{short_dev}</a> <code>{dev_pct:.1f}%</code>{st_part}')

    top1_p = float(snap.get("top1_pct") or 0.0)
    top10_p = float(snap.get("people_top10_pct") or 0.0)
    burn_p = float(snap.get("burn_pct") or 0.0)
    stat_parts: list[str] = []
    if top1_p >= 0.05:
        t1_w = "⚠️ " if top1_p >= 6.0 else ""
        stat_parts.append(f"{t1_w}<b>Top-1</b> <code>{top1_p:.1f}%</code>")
    if top10_p >= 0.05:
        t10_w = "⚠️ " if top10_p >= 50.0 else ""
        stat_parts.append(f"{t10_w}<b>Top-10</b> <code>{top10_p:.1f}%</code>")
    if burn_p >= 20.0:
        stat_parts.append(f"<b>Burn</b> <code>{burn_p:.0f}%</code>")
    if stat_parts:
        lines.append(" · ".join(stat_parts))

    bundle = snap.get("bundle") if isinstance(snap.get("bundle"), dict) else None
    b_pct = float((bundle or {}).get("pct") or 0.0)
    b_cnt = int((bundle or {}).get("wallets") or 0)
    if b_pct >= 8.0 and b_cnt >= 1:
        b_reasons = " · ".join(str(r) for r in ((bundle or {}).get("reasons") or [])[:2])
        warn_ico = "⚠️ " if b_pct >= 12.0 else ""
        base_b = f"{warn_ico}<b>Bundle</b> <code>{b_pct:.0f}% · {b_cnt}w</code>"
        plain_b = f"{warn_ico}Bundle {b_pct:.0f}% · {b_cnt}w ({b_reasons})"
        if b_reasons and len(plain_b) <= 36:
            lines.append(f"{base_b} <i>({html.escape(b_reasons)})</i>")
        else:
            lines.append(base_b)
            if b_reasons:
                lines.append(f"<i>{html.escape(b_reasons)}</i>")

    fresh_pct = float((bundle or {}).get("fresh_pct") or 0.0)
    fresh_cnt = int((bundle or {}).get("fresh_wallets") or 0)
    if fresh_cnt >= 2 and fresh_pct >= 10.0:
        lines.append(f"⚠️ <b>Fresh</b> <code>{fresh_pct:.0f}% · {fresh_cnt}w</code>")

    early_pct = float((bundle or {}).get("early_insiders_pct") or 0.0)
    early_cnt = int((bundle or {}).get("early_insiders_cnt") or 0)
    if early_cnt >= 3 and early_pct >= 15.0:
        lines.append(f"⚠️ <b>Early (2m)</b> <code>{early_pct:.0f}% · {early_cnt}w</code>")

    big_c = [(a, p) for a, p in (snap.get("contracts_top") or []) if p >= 5.0][:2]
    if len(big_c) == 1:
        a0, p0 = big_c[0]
        c_u = html.escape(explorer_address_url(eff_chain, a0), quote=True)
        lines.append(f'<b>Contract</b> <a href="{c_u}">{a0[:6]}..{a0[-4:]}</a> <code>{p0:.1f}%</code>')
    elif len(big_c) > 1:
        c_items = [
            f'<a href="{html.escape(explorer_address_url(eff_chain, a_c), quote=True)}">{a_c[:6]}..{a_c[-4:]}</a> <code>{p_c:.1f}%</code>'
            for a_c, p_c in big_c
        ]
        lines.append("<b>Contracts:</b> " + " · ".join(c_items))

    # Top-3 FOMO holders
    fh_rows = (fomo_holders_data or {}).get("holders") or []
    if fh_rows:
        tot_fh = int((fomo_holders_data or {}).get("total_holders") or len(fh_rows))
        lines.append(f"<b>FOMO</b> <code>{tot_fh} holders</code>")
        thesis_note = ""
        for h_row in fh_rows[:3]:
            h_name = str(h_row.get("handle") or "")
            val_u = float(h_row.get("value_usd") or 0.0)
            pnl_u = float(h_row.get("pnl_usd") or 0.0)
            pnl_s = f"+{format_usd(pnl_u)}" if pnl_u >= 0 else f"-{format_usd(abs(pnl_u))}"
            dev_tag = " <i>(dev)</i>" if h_row.get("is_dev") else ""
            lines.append(
                f"• {_buyer_links(h_name, chain=eff_chain, wallet=str(h_row.get('evm') or h_row.get('wallet') or ''), bold=False, include_wallet_links=False)}{dev_tag} <code>{format_usd(val_u)}</code> (<code>{pnl_s}</code>)"
            )
            if not thesis_note and h_row.get("thesis"):
                t_no_url = re.sub(r"https?://\S+", "", str(h_row["thesis"]))
                t_raw = re.sub(r"\s+", " ", t_no_url).strip()
                if t_raw:
                    thesis_note = t_raw[:85] + ("…" if len(t_raw) > 85 else "")
        if thesis_note:
            lines.append(f"💬 <i>«{html.escape(thesis_note)}»</i>")
    else:
        shadow_h = (snap.get("shadow_holders") or [])[:3] if eff_chain == "solana" else []
        if shadow_h:
            sh_items = [
                f'<a href="{html.escape(explorer_address_url("solana", w_a), quote=True)}">{w_a[:4]}..{w_a[-4:]}</a> <code>{w_p:.1f}%</code> ({w_n}w)'
                for w_a, w_p, w_n in shadow_h
            ]
            lines.append("🕵️ <b>Shadow:</b> " + " · ".join(sh_items))
        fomo_h = (snap.get("fomo_holders") or [])[:3]
        if fomo_h:
            f_items = [
                f"{_buyer_links(h, chain=eff_chain, bold=False, include_wallet_links=False)} <code>{p:.1f}%</code>"
                for h, p in fomo_h
            ]
            if len(f_items) == 1:
                lines.append(f"<b>FOMO</b> {f_items[0]}")
            else:
                lines.append("<b>FOMO:</b>")
                lines.extend(_pack_lines_38(f_items))

    return "<blockquote>" + "\n".join(lines) + "</blockquote>"










def _patch_overview_html_with_enrichment(
    canonical_html: str,
    *,
    sec_compact: str = "",
    heavy_bundle: bool = False,
    soc_line: str | None = None,
    ai_text: str | None = None,
    ca_line: str = "",
) -> str:
    """
    Аккуратно вклеивает фоновое обогащение (SEC, [B]-даунгрейд, X-соцсети, AI-сводку) в канонический
    HTML вкладки [Обзор], НЕ перетирая свежие MC/LIQ/дельту от нажатия ref:.
    """
    out = canonical_html
    _ = heavy_bundle

    if sec_compact:
        cur_bq = _extract_metrics_blockquote(out)
        if cur_bq and "<b>ХОЛДЕРЫ" not in cur_bq and "ХОЛДЕРЫ ·" not in cur_bq and "<b>HOLDERS" not in cur_bq and "HOLDERS ·" not in cur_bq and "ПОТОК FOMO" not in cur_bq:
            inner = cur_bq[len("<blockquote>") : -len("</blockquote>")]
            bq_lines = inner.splitlines()
            new_bq_lines: list[str] = []
            patched_age = False
            for ln in bq_lines:
                m_age = re.match(r"^(<b>(?:AGE|Возраст)</b>\s*<code>([^<]*)</code>)", ln)
                if m_age:
                    age_lbl = html.unescape(m_age.group(2))
                    new_bq_lines.extend(_format_age_and_sec_rows(age_lbl, sec_compact))
                    patched_age = True
                    break
                new_bq_lines.append(ln)
            if not patched_age:
                new_bq_lines.extend(_format_age_and_sec_rows("?", sec_compact))
                patched_age = True
            if patched_age:
                out = _replace_metrics_blockquote(out, "<blockquote>" + "\n".join(new_bq_lines) + "</blockquote>")

    if soc_line and ca_line and ca_line in out:
        lines = out.splitlines()
        try:
            ca_idx = lines.index(ca_line)
        except ValueError:
            ca_idx = -1
        if ca_idx >= 0:
            prev_ln = lines[ca_idx - 1] if ca_idx > 0 else ""
            is_prev_soc = bool(prev_ln) and (
                prev_ln.startswith("X <a ") or prev_ln.startswith('<a href="')
            ) and "</blockquote>" not in prev_ln
            if is_prev_soc:
                lines[ca_idx - 1] = soc_line
            else:
                lines.insert(ca_idx, soc_line)
            out = "\n".join(lines)

    if ai_text:
        clean_ai = re.sub(r"\s+", " ", ai_text.replace("**", "")).strip()
        brain_marker = f"{_ui_emoji('brain')} <i>"
        if clean_ai and brain_marker not in out:
            out = f"{out}\n\n{brain_marker}{html.escape(clean_ai)}</i>"

    return out


def _resolve_token_chain_and_raw(ca_input: str) -> tuple[str, str, str]:
    """Определяет (chain_id, raw_address_preserving_case, lower_key) по адресу контракта/минта."""
    raw = str(ca_input or "").strip()
    ca_key = raw.lower()
    rec = _FOMO_RADAR.tracked_alerts.get(ca_key) if _FOMO_RADAR is not None else None
    if ca_key.startswith("0x"):
        rec_chain = str((rec or {}).get("chain") or "base").strip().lower()
        return (rec_chain if rec_chain and rec_chain != "elysium" else "base"), ca_key, ca_key
    raw_saved = str((rec or {}).get("raw_address") or "").strip()
    if raw_saved and not raw_saved.startswith("0x"):
        raw = raw_saved
    return "solana", raw, ca_key






_APEX_MIRROR_SEEN: dict[str, float] = {}
_INSIDER_CONFIRM_WAIT_SEC: float = 90.0
_PENDING_INSIDER_INCUBATOR: dict[str, dict[str, Any]] = {}
_EARLY_HOLD_CONFIRM_SEC: float = 40.0
_PENDING_EARLY_INCUBATOR: dict[str, float] = {}
_CIRCUIT_BREAKER = SetupCircuitBreaker()


async def _incubate_early_token(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats | None,
    *,
    chain: str,
    ca: str,
    sym_raw: str,
    entry_mcap: float,
    entry_liq: float,
    min_liq: float,
    watch_handles: list[str] | None = None,
    watch_wallets: list[str] | None = None,
    min_mc_ratio: float = 0.95,
    min_buys_ratio: float = 0.54,
    skip_dead_vol: bool = False,
) -> tuple[bool, dict[str, Any] | None, list[dict[str, Any]]]:
    """
    Universal 60s Hold-Confirmation incubator for early/microcap entries (<$150K MC or <120m old).
    Aborts silently if lead exits, MC drops >12%, LP drops >15% (or below min_liq), or m5 buys <50%.
    Returns (passed, fresh_best_pair_or_None, fresh_pairs).
    """
    wait_s = float(_EARLY_HOLD_CONFIRM_SEC or 0.0)
    if wait_s <= 0.0:
        return (True, None, [])
    t_key = str(ca or "").strip().lower()
    if not t_key or t_key in _PENDING_EARLY_INCUBATOR:
        return (False, None, [])
    _PENDING_EARLY_INCUBATOR[t_key] = time.time()
    try:
        await asyncio.sleep(wait_s)
    finally:
        _PENDING_EARLY_INCUBATOR.pop(t_key, None)

    if (stats is not None and stats.paused) or not cfg.enable_fomo_radar or fomo_radar.is_token_muted(ca):
        return (False, None, [])
    if fomo_radar.is_security_blocked(chain, ca):
        return (False, None, [])
    ex_map = (getattr(fomo_radar, "token_exited_pre_alert", None) or {}).get(t_key) or {}
    for wh in (watch_handles or []):
        wl = str(wh or "").strip().lower().lstrip("@")
        if wl and wl in ex_map:
            logger.info("🛡 60s Hold aborted (lead exit %s): %s $%s", wl, chain, sym_raw)
            return (False, None, [])
    for ww in (watch_wallets or []):
        wl = str(ww or "").strip().lower()
        if wl and wl in ex_map:
            logger.info("🛡 60s Hold aborted (wallet exit): %s $%s", chain, sym_raw)
            return (False, None, [])

    fresh_td = await fetch_dex_token_cached(client, ca, ttl_sec=0.0, timeout=8.0, max_retries=1, chain=chain)
    fresh_pairs = (fresh_td or {}).get("pairs") if isinstance(fresh_td, dict) else None
    if not isinstance(fresh_pairs, list) or not fresh_pairs:
        return (False, None, [])
    fresh_bp = select_best_pair(fresh_pairs, chain, ca)
    if not fresh_bp:
        return (False, None, [])
    cur_liq = float((fresh_bp.get("liquidity") or {}).get("usd") or 0.0)
    cur_mc = float(fresh_bp.get("marketCap") or fresh_bp.get("fdv") or 0.0)
    tx_m5 = (fresh_bp.get("txns") or {}).get("m5") or {}
    m5_b = int(tx_m5.get("buys") or 0)
    m5_s = int(tx_m5.get("sells") or 0)
    if cur_mc < entry_mcap * float(min_mc_ratio):
        logger.info("🛡 60s Hold aborted (MC drop %s -> %s): %s $%s", format_usd(entry_mcap), format_usd(cur_mc), chain, sym_raw)
        return (False, None, [])
    if cur_liq < max(min_liq, entry_liq * 0.85):
        logger.info("🛡 60s Hold aborted (LP drop %s -> %s): %s $%s", format_usd(entry_liq), format_usd(cur_liq), chain, sym_raw)
        return (False, None, [])
    if (m5_b + m5_s) >= 6 and (m5_b / max(1, m5_b + m5_s)) < float(min_buys_ratio):
        logger.info("🛡 60s Hold aborted (weak m5 %d/%d): %s $%s", m5_b, m5_s, chain, sym_raw)
        return (False, None, [])
    vol_obj_i = fresh_bp.get("volume")
    if not skip_dead_vol and isinstance(vol_obj_i, dict) and vol_obj_i and cur_mc < 250_000.0:
        v5_i = float(vol_obj_i.get("m5") or 0.0)
        v1_i = float(vol_obj_i.get("h1") or 0.0)
        dead_v5 = max(1_500.0, cur_liq * 0.05) if str(chain or "").lower() in _L2_ALPHA_CHAINS else max(3_000.0, cur_liq * 0.08)
        dead_v1 = max(10_000.0, cur_liq * 0.35) if str(chain or "").lower() in _L2_ALPHA_CHAINS else max(25_000.0, cur_liq * 0.60)
        if v5_i < dead_v5 and v1_i < dead_v1:
            logger.info("🛡 60s Hold aborted (dead vol 5m=$%.0f / 1h=$%.0f): %s $%s", v5_i, v1_i, chain, sym_raw)
            return (False, None, [])
    return (True, fresh_bp, fresh_pairs)




def passes_apex_midcap_conviction_gate(
    *,
    mcap_val: float,
    liq_usd: float,
    age_min: float | None,
    wallet_count: int = 1,
    proven_count: int = 0,
    total_buy_usd: float = 0.0,
    single_buy_usd: float = 0.0,
    size_mult: float = 1.0,
    sec_ok: bool = True,
    has_rug_flag: bool = False,
    top10_pct: float = 0.0,
    creator_pct: float = 0.0,
    bundle_pct: float = 0.0,
    is_copycat: bool = False,
) -> bool:
    """
    Items #8 & #9: Non-bypassable APEX gate — MIDCAPS + HIGH CONVICTION ONLY (zero microcap gambles!).
    - Hard floors: MC >= $300K, Liq >= $50K, Liq/MC >= 8%, Age >= 30m.
    - Hard fail-closed security: sec_ok, no rug/copycat, top10 <= 25%, creator <= 5%, bundle < 15%.
    - Hard conviction: 3+ wallets (1+ proven, >=$5K) OR 2+ proven (>=$8K) OR heavy midcap ($500K/$80K/2h+).
    """
    mc = float(mcap_val or 0.0)
    liq = float(liq_usd or 0.0)
    if mc < 300_000.0 or liq < 50_000.0 or (liq / max(mc, 1.0)) < 0.08:
        return False
    if age_min is None or float(age_min) < 30.0:
        return False
    if not sec_ok or has_rug_flag or is_copycat:
        return False
    if (top10_pct > 25.0) or (creator_pct > 5.0) or (bundle_pct >= 15.0):
        return False
    if wallet_count >= 3 and proven_count >= 1 and total_buy_usd >= 5_000.0:
        return True
    if proven_count >= 2 and total_buy_usd >= 8_000.0:
        return True
    if mc >= 500_000.0 and liq >= 80_000.0 and float(age_min) >= 120.0:
        if wallet_count >= 2 and total_buy_usd >= 15_000.0:
            return True
        if proven_count >= 1 and single_buy_usd >= 10_000.0 and size_mult >= 2.5:
            return True
    return False


def _passes_apex_volume_gate(
    best_pair: dict[str, Any] | None,
    liq_usd: float,
    *,
    whale_count: int = 1,
    is_proven_insider: bool = False,
    is_pre_pump: bool = False,
    alpha_score: int = 0,
    mcap_val: float = 0.0,
    age_min: float | None = None,
) -> bool:
    """APEX volume + midcap check (kept compatible with callers)."""
    _ = (is_proven_insider, is_pre_pump, alpha_score)
    if not isinstance(best_pair, dict) or liq_usd < 50_000.0:
        return False
    mc = float(mcap_val or best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
    if mc < 300_000.0:
        return False
    if age_min is not None and float(age_min) < 30.0:
        return False
    vol_obj = best_pair.get("volume") or {}
    vol_m5 = float(vol_obj.get("m5") or 0.0)
    vol_h1 = float(vol_obj.get("h1") or 0.0)
    tx_m5 = (best_pair.get("txns") or {}).get("m5") or {}
    m5_buys = int(tx_m5.get("buys") or 0)
    m5_sells = int(tx_m5.get("sells") or 0)
    m5_tot = m5_buys + m5_sells
    m5_buy_pct = (m5_buys / m5_tot) * 100.0 if m5_tot > 0 else 50.0
    if not ((vol_m5 >= max(5_000.0, liq_usd * 0.08) and m5_buys >= 6) or (vol_h1 >= max(30_000.0, liq_usd * 0.50) and m5_buys >= 5)):
        return False
    if m5_tot >= 10 and m5_buy_pct < 50.0:
        return False
    return whale_count >= 1




async def _maybe_send_backstage_insider_add(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: Any,
    rec: dict[str, Any],
    *,
    chain: str,
    ca: str,
    wallet: str,
    label: str,
    usd_val: float,
    cur_mcap: float,
    is_hop: bool = False,
    hop_parent: str = "",
    is_proven: bool = False,
) -> bool:
    """Silent 1-line CT degen reply when a proven insider / lead / funding hop adds to an alerted coin."""
    if not isinstance(rec, dict) or not rec.get("targets"):
        return False
    now_ts = time.time()
    alerted_ts = float(rec.get("alerted_at_ts") or now_ts)
    if (now_ts - alerted_ts) > 3 * 3600.0:
        return False
    min_usd = 350.0 if chain == "solana" else 500.0
    if usd_val < min_usd:
        return False
    w_low = str(wallet or "").strip().lower()
    lbl_low = str(label or "").strip().lower().lstrip("@")
    lead_low = str(rec.get("lead") or "").strip().lower().lstrip("@")
    init_buyers = rec.get("initial_buyers") or set()
    is_lead_or_init = bool((lead_low and lbl_low == lead_low) or (lbl_low and lbl_low in init_buyers))
    if not (is_hop or is_proven or is_lead_or_init):
        return False
    if int(rec.get("backstage_add_count") or 0) >= 2:
        return False
    last_add_ts = float(rec.get("backstage_add_last_ts") or 0.0)
    if last_add_ts > 0.0 and (now_ts - last_add_ts) < 1200.0:
        return False
    seen_wallets = rec.setdefault("backstage_add_wallets", set())
    dedup_id = w_low or lbl_low
    if not dedup_id or dedup_id in seen_wallets:
        return False
    # Ignore initial entry echoes right after the card is posted
    if (now_ts - alerted_ts) < 45.0 and not is_hop:
        return False
    seen_wallets.add(dedup_id)
    rec["backstage_add_last_ts"] = now_ts
    rec["backstage_add_count"] = int(rec.get("backstage_add_count") or 0) + 1
    sym_raw = str(rec.get("symbol") or "TOKEN")
    sym_esc = html.escape(sym_raw)
    gmgn_a = html.escape(format_gmgn_token_url(chain, ca), quote=True)
    sym_a = f'<a href="{gmgn_a}"><b>${sym_esc}</b></a>'
    entry_mc = float(rec.get("entry_mcap") or 0.0)
    delta_s, _ = _format_mc_delta(cur_mcap, entry_mc)
    mult_s = f" (<b>{delta_s}</b>)" if delta_s else ""
    if wallet and (label.startswith(("Shadow ", "🕵", "Insider_", "Alt_", "Hop ", "Dev "))):
        lbl_disp = label.replace("🕵️", "").replace("🏆", "").strip() or label
        actor_html = f'<a href="{html.escape(explorer_address_url(chain, wallet), quote=True)}"><b>{html.escape(lbl_disp)}</b></a>'
    else:
        actor_html = _buyer_links(label, chain=chain, wallet=wallet, bold=True)
    mc_bit = f" · <code>MC {format_usd(cur_mcap)}</code>{mult_s}" if cur_mcap > 0.0 else ""
    if is_hop:
        txt = f"🔀 <b>FRESH WALLET IN</b> · {sym_a} · <code>+{format_usd(usd_val)}</code> · {actor_html}{mc_bit}"
    else:
        txt = f"🟢 <b>ADDED</b> · {sym_a} · <code>+{format_usd(usd_val)}</code> · {actor_html}{mc_bit}"
    fomo_radar.save_state()
    for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
        await send_telegram_message(
            client,
            cfg,
            txt,
            chat_id=t_chat,
            reply_to_message_id=t_reply_id,
            message_thread_id=t_thread_id,
            disable_notification=True,
        )
    logger.info("🟢 %s (%s): $%s +%s by %s", "FRESH WALLET IN" if is_hop else "ADDED", chain, sym_raw, format_usd(usd_val), label)
    return True


def _normalize_ticker_key(symbol: str) -> str:
    raw = str(symbol or "").strip().lstrip("$").lower()
    cleaned = re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", raw)
    if len(cleaned) < 2 or cleaned in {"token", "new", "coin", "meme"}:
        return ""
    return cleaned


def _is_recent_copycat_ticker(
    fomo_radar: Any,
    chain: str,
    ca: str,
    symbol: str,
    window_sec: float = 4 * 3600.0,
) -> tuple[bool, str]:
    tk = _normalize_ticker_key(symbol)
    if not tk:
        return (False, "")
    ch_l = str(chain or "").strip().lower()
    ca_l = str(ca or "").strip().lower()
    now_ts = time.time()
    tracked = getattr(fomo_radar, "tracked_alerts", None) or {}
    for rec_ca, rec in tracked.items():
        if not isinstance(rec, dict):
            continue
        r_ca = str(rec_ca or rec.get("raw_address") or "").strip().lower()
        if not r_ca or r_ca == ca_l:
            continue
        if str(rec.get("chain") or "").strip().lower() != ch_l:
            continue
        if _normalize_ticker_key(str(rec.get("symbol") or "")) != tk:
            continue
        ts_v = float(rec.get("alerted_at_ts") or 0.0)
        if ts_v > 0.0 and (now_ts - ts_v) <= window_sec:
            return (True, r_ca)
    for l_rec in _LEARNING_LEDGER.values():
        if not isinstance(l_rec, dict):
            continue
        r_ca = str(l_rec.get("ca") or "").strip().lower()
        if not r_ca or r_ca == ca_l:
            continue
        if str(l_rec.get("chain") or "").strip().lower() != ch_l:
            continue
        if _normalize_ticker_key(str(l_rec.get("symbol") or "")) != tk:
            continue
        ts_v = float(l_rec.get("ts") or 0.0)
        if ts_v > 0.0 and (now_ts - ts_v) <= window_sec:
            return (True, r_ca)
    return (False, "")


def _merge_apex_seen(cloud_data: dict[str, Any]) -> None:
    if not isinstance(cloud_data, dict):
        return
    now_ts = time.time()
    for k, v in cloud_data.items():
        try:
            ts = float(v)
        except (TypeError, ValueError):
            continue
        if (now_ts - ts) <= 12 * 3600.0 and ts > float(_APEX_MIRROR_SEEN.get(str(k)) or 0.0):
            _APEX_MIRROR_SEEN[str(k)] = ts


def _make_on_winner_cb(client: httpx.AsyncClient, cfg: Config) -> Any:
    def _on_winner_cb(
        w_ch: str,
        w_dev: str,
        w_ca: str,
        w_sym: str,
        w_buyers: list[str],
        w_peak_mcap: float = 0.0,
        w_peak_mult: float = 0.0,
    ) -> None:
        if _CALLOUTS is None or not w_buyers:
            return
        vip_w_map: dict[str, str] = {}
        if _FOMO_DIR is not None:
            for vh in getattr(_CALLOUTS, "pinned_vips", None) or set():
                vp = (_FOMO_DIR.by_handle or {}).get(str(vh).lower())
                if isinstance(vp, dict):
                    sp = str(vp.get("solana") or "").strip().lower()
                    if sp:
                        vip_w_map[sp] = str(vp.get("handle") or vh)
        traced_in_cb: set[str] = set()

        def _schedule_trace(w_addr: str) -> None:
            w_s = str(w_addr or "").strip()
            if not w_s or w_s.lower() in traced_in_cb:
                return
            traced_in_cb.add(w_s.lower())
            _spawn_bg(
                _CALLOUTS.insider_hunter.maybe_trace_and_promote(
                    client,
                    wallet=w_s,
                    helius_api_key=cfg.helius_api_key,
                    alpha_hunter=_ALPHA_HUNTER,
                    vip_wallet_to_handle=vip_w_map,
                    on_owner_notify=None,
                )
            )

        if w_dev:
            new_dev_ins = _CALLOUTS.insider_hunter.record_dev_launch_buyers(
                chain=w_ch,
                creator_wallet=w_dev,
                ca=w_ca,
                symbol=w_sym,
                early_buyers=w_buyers,
                alpha_hunter=_ALPHA_HUNTER,
                on_trace_needed=lambda r: _schedule_trace(str(r.get("wallet") or "")),
            )
            for ins_r in new_dev_ins:
                _schedule_trace(str(ins_r.get("wallet") or ""))
        eff_mult = round(max(4.0, float(w_peak_mult or 0.0)), 2) if float(w_peak_mult or 0.0) > 0.0 else 4.0
        eff_entry = (
            round(max(10_000.0, float(w_peak_mcap) / max(eff_mult, 1.0)), 1)
            if float(w_peak_mcap or 0.0) > 0.0
            else 50_000.0
        )
        for wb in w_buyers[:12]:
            rec_w = _CALLOUTS.insider_hunter.observe_runner_win(
                chain=w_ch,
                ca=w_ca,
                symbol=w_sym,
                wallet=wb,
                entry_mcap=eff_entry,
                peak_mult=eff_mult,
                source="reverse_miner",
            )
            if rec_w is not None:
                real_w = _CALLOUTS.insider_hunter._real_runner_wins(rec_w)
                has_big_1w = any(float(w.get("mult") or 0.0) >= 5.0 for w in real_w)
                if len(real_w) >= 2 or has_big_1w:
                    _schedule_trace(wb)

    return _on_winner_cb


async def _mirror_apex_signal(
    client: httpx.AsyncClient,
    cfg: Config,
    *,
    source: str,
    dedup_key: str,
    title: str,
    body_lines: list[str],
    markup: dict[str, Any] | None = None,
    edge: str = "",
    ca: str = "",
    chain: str = "",
    entry_mcap: float = 0.0,
    dossier_handle: str = "",
    liq_usd: float = 0.0,
    age_min: float | None = None,
    bypass_token_gate: bool = False,
    photo_bytes: bytes | None = None,
) -> bool:
    """Mirrors top setups into 🔥 APEX · BEST ONLY (non-bypassable midcap floor for token alerts)."""
    if _GROUP_UI is None or not _GROUP_UI.group_chat_id:
        return False
    combo_tid = _GROUP_UI.topics.get("combo")
    if not combo_tid:
        return False
    ca_clean_chk = str(ca or "").strip()
    if ca_clean_chk and _is_valid_token_address(ca_clean_chk) and not bypass_token_gate:
        if float(entry_mcap or 0.0) < 300_000.0:
            logger.debug("🛡 APEX blocked (MC %s < $300K floor): %s", format_usd(entry_mcap), ca_clean_chk[:10])
            return False
        if liq_usd > 0.0 and liq_usd < 50_000.0:
            logger.debug("🛡 APEX blocked (Liq %s < $50K floor): %s", format_usd(liq_usd), ca_clean_chk[:10])
            return False
        if age_min is not None and float(age_min) < 30.0:
            logger.debug("🛡 APEX blocked (Age %.0fm < 30m floor): %s", age_min, ca_clean_chk[:10])
            return False
    now_ts = time.time()
    dk_raw = str(dedup_key or "").strip()
    if ca_clean_chk and _is_valid_token_address(ca_clean_chk):
        dk = f"ca:{ca_clean_chk.lower()}"
    else:
        dk_stripped = dk_raw[3:] if dk_raw.lower().startswith("co:") else dk_raw
        is_ca_key = bool(
            (dk_stripped.lower().startswith("0x") and len(dk_stripped) == 42)
            or (_VALID_SOL_MINT_RE.match(dk_stripped) and len(dk_stripped) >= 32)
        )
        dk = f"ca:{dk_stripped.lower()}" if is_ca_key else f"{source}:{dk_raw}".lower()
    last_ts = float(_APEX_MIRROR_SEEN.get(dk) or 0.0)
    if last_ts > 0.0 and (now_ts - last_ts) < 12 * 3600.0:
        return False
    _APEX_MIRROR_SEEN[dk] = now_ts
    global _DEDUP_PUSH_URGENT
    _DEDUP_PUSH_URGENT = True
    if len(_APEX_MIRROR_SEEN) > 400:
        for k_old in sorted(_APEX_MIRROR_SEEN, key=_APEX_MIRROR_SEEN.get)[:150]:
            _APEX_MIRROR_SEEN.pop(k_old, None)
    clean_body = [ln for ln in body_lines[:4] if str(ln or "").strip()]
    parts = [
        f"🔥 <b>APEX · {html.escape(source.upper())}</b>",
        f"<b>{title}</b>",
    ]
    if clean_body:
        parts.append("<blockquote>" + "\n".join(clean_body) + "</blockquote>")
    if edge and str(edge).strip():
        parts.append(f"💡 <b>Edge:</b> <i>{html.escape(str(edge).strip()[:180])}</i>")
    ca_clean = str(ca or "").strip()
    if ca_clean and _is_valid_token_address(ca_clean):
        parts.append(f"<code>{html.escape(ca_clean)}</code>")
    text = "\n".join(parts)
    msg_id: int | None = None
    is_photo_apex = False
    if photo_bytes:
        msg_id = await send_telegram_photo(
            client,
            cfg,
            photo_bytes,
            _trim_caption_html(text, limit=1000),
            reply_markup=markup,
            chat_id=_GROUP_UI.group_chat_id,
            message_thread_id=int(combo_tid),
            disable_notification=False,
            priority_sound=True,
        )
        is_photo_apex = bool(msg_id)
    if not msg_id:
        msg_id = await send_telegram_message(
            client,
            cfg,
            text,
            reply_markup=markup,
            chat_id=_GROUP_UI.group_chat_id,
            message_thread_id=int(combo_tid),
            disable_notification=False,
            priority_sound=True,
        )
    if msg_id:
        _bump_telemetry("alerts_sent", "apex")
        if ca_clean and _is_valid_token_address(ca_clean):
            eff_dh = str(dossier_handle or "").strip().lower().lstrip("@")
            _cache_alert_html(
                _GROUP_UI.group_chat_id,
                int(msg_id),
                text,
                markup,
                is_photo=is_photo_apex,
                rendered_text=text,
                active_tab="overview",
                meta={
                    "ca": ca_clean,
                    "chain": str(chain or "").lower(),
                    "entry_mcap": float(entry_mcap or 0.0),
                    "dossier_handle": eff_dh,
                },
            )
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                _spawn_bg(
                    _CLOUD_BRIDGE.push_sync(
                        client,
                        cards=[
                            {
                                "card_key": f"{_GROUP_UI.group_chat_id}:{int(msg_id)}",
                                "ca": ca_clean.lower(),
                                "chat_id": str(_GROUP_UI.group_chat_id),
                                "msg_id": int(msg_id),
                                "thread_id": int(combo_tid),
                                "is_photo": is_photo_apex,
                                "entry_mcap": float(entry_mcap or 0.0),
                                "overview_html": text,
                                "markup": markup if isinstance(markup, dict) else None,
                                "active_tab": "overview",
                            }
                        ],
                    )
                )
    return bool(msg_id)










async def _render_live_chart_for_pair(
    client: httpx.AsyncClient,
    best_pair: dict[str, Any],
    age_min: float | None,
    entry_mcap: float = 0.0,
    tier: str = "A",
    buys_pct: int | None = None,
    fallback_pool: str = "",
    network: str = "solana",
    allow_fallback: bool = False,
    whale_entry_ts: float = 0.0,
    whale_entry_mcap: float = 0.0,
) -> bytes | None:
    """Быстро тянет свечи OHLCV с GeckoTerminal и рендерит тёмный Obsidian PNG-график (или Splash Card, если свечей < 4)."""
    eff_net = str(best_pair.get("chainId") or network or "").strip().lower()
    pool_addr = str(best_pair.get("pairAddress") or fallback_pool or "").strip()
    cur_mcap = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
    cur_price = float(best_pair.get("priceUsd") or 0.0)
    if cur_mcap <= 0:
        return None
    sym = str((best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
    liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
    vol_h1 = float((best_pair.get("volume") or {}).get("h1") or 0.0)
    pc_m5_raw = (best_pair.get("priceChange") or {}).get("m5")
    pc_h1_raw = (best_pair.get("priceChange") or {}).get("h1")
    try:
        pc_m5_f = float(pc_m5_raw) if pc_m5_raw is not None else None
    except Exception:
        pc_m5_f = None
    try:
        pc_h1_f = float(pc_h1_raw) if pc_h1_raw is not None else None
    except Exception:
        pc_h1_f = None
    buys_cnt, sells_cnt, calc_buys_pct = extract_buys_sells(best_pair, age_min)
    eff_buys_pct = buys_pct if buys_pct is not None else calc_buys_pct

    if pool_addr and cur_price > 0:
        candles, tf_lbl = await fetch_elysium_ohlcv(
            client,
            pool_addr,
            float(age_min or 0.0),
            network=eff_net,
            allow_fallback=allow_fallback,
            cur_mcap=cur_mcap,
            base_token_address=str((best_pair.get("baseToken") or {}).get("address") or ""),
        )
        if candles:
            try:
                png_bytes = await asyncio.to_thread(
                    render_token_chart_png,
                    symbol=sym,
                    tf_label=tf_lbl,
                    candles=candles,
                    cur_mcap=cur_mcap,
                    cur_price=cur_price,
                    entry_mcap=entry_mcap,
                    tier=tier,
                    pc_h1=pc_h1_f,
                    buys_pct=eff_buys_pct,
                    network=eff_net,
                    liq_usd=liq_usd,
                    vol_h1=vol_h1,
                    age_min=age_min,
                    whale_entry_ts=whale_entry_ts,
                    whale_entry_mcap=whale_entry_mcap,
                )
                if png_bytes:
                    return png_bytes
            except Exception as exc:
                logger.debug("Ошибка рендера PNG-графика %s: %s", sym, exc)

    return None


















async def handle_callback_query(
    client: httpx.AsyncClient,
    cfg: Config,
    cb: dict[str, Any],
    edge_answered: bool = False,
) -> None:
    """Обрабатывает живые кнопки под алертами (MC, Обзор/Холдеры/Поток, Мут, Кит) и вкладки дайджеста."""
    cb_id = str(cb.get("id") or "")
    data = str(cb.get("data") or "")
    msg = cb.get("message") or {}
    chat_id = str((msg.get("chat") or {}).get("id") or "")
    msg_id = int(msg.get("message_id") or 0)
    from_uid = str((cb.get("from") or {}).get("id") or "")
    msg_is_photo = bool(msg.get("photo")) or (bool(msg_id) and _is_cached_alert_photo(chat_id, msg_id))

    async def _reply_cb(text: str = "") -> None:
        if not edge_answered:
            await answer_callback_query(client, cfg, cb_id, text)

    is_owner = bool(from_uid and from_uid == cfg.telegram_chat_id)
    is_group = bool(_GROUP_UI and _GROUP_UI.group_chat_id and chat_id == _GROUP_UI.group_chat_id)
    if not (is_owner or is_group):
        await answer_callback_query(client, cfg, cb_id)
        return

    lock = _get_msg_lock(chat_id, msg_id) if msg_id else asyncio.Lock()
    async with lock:
        if data.startswith("pp:"):
            if not is_owner:
                await _reply_cb("Owner only")
                return
            if data == "pp:toggle":
                now_paused = _PAPER_TRADER.toggle_pause()
                await _persist_dedup_state_now(client, _FOMO_RADAR_REF)
                if msg_id:
                    cur_txt = str(msg.get("text") or "")
                    cur_tab = "trades" if "RECENT PAPER TRADES" in cur_txt else ("arena" if "SHADOW ARENA" in cur_txt else "overview")
                    tab_html = (
                        _PAPER_TRADER.format_trades_html()
                        if cur_tab == "trades"
                        else (_PAPER_TRADER.format_arena_html() if cur_tab == "arena" else _PAPER_TRADER.format_dashboard_html())
                    )
                    await edit_telegram_message(
                        client, cfg, chat_id, msg_id,
                        tab_html,
                        reply_markup=_PAPER_TRADER.build_dashboard_keyboard(active_tab=cur_tab),
                    )
                await _reply_cb("⏸ Paper Auto-Trader paused" if now_paused else "▶️ Paper Auto-Trader resumed")
                return
            if data == "pp:reset_yes":
                _PAPER_TRADER.reset_all(50.0)
                await _persist_dedup_state_now(client, _FOMO_RADAR_REF)
                if msg_id:
                    await edit_telegram_message(
                        client, cfg, chat_id, msg_id,
                        _PAPER_TRADER.format_dashboard_html(),
                        reply_markup=_PAPER_TRADER.build_dashboard_keyboard(),
                    )
                await _reply_cb("🔄 Paper Trader reset to $50 × 3")
                return
            if data.startswith("pp:close:"):
                pos_id = data[9:].strip()
                pos_obj = _PAPER_TRADER.open_positions.get(pos_id) or _PAPER_TRADER.manual_positions.get(pos_id)
                if not isinstance(pos_obj, dict):
                    await _reply_cb("Position already closed")
                    return
                mark_val: float | None = None
                pmkt = str(pos_obj.get("market") or "")
                if pmkt == "memes":
                    pca = str(pos_obj.get("ca") or "")
                    pch = str(pos_obj.get("chain") or "solana")
                    cached_p = get_cached_live_pair(pch, pca, max_age_sec=30.0)
                    if not isinstance(cached_p, dict):
                        td_c = await fetch_dex_token_cached(client, pca, ttl_sec=10.0, timeout=6.0, max_retries=0, chain=pch)
                        raw_ps_c = (td_c or {}).get("pairs") if isinstance(td_c, dict) else None
                        if isinstance(raw_ps_c, list) and raw_ps_c:
                            cached_p = select_best_pair(raw_ps_c, pch, pca)
                    if isinstance(cached_p, dict):
                        mark_val = float(cached_p.get("marketCap") or cached_p.get("fdv") or 0.0) or None
                elif pmkt == "hyperliquid":
                    cn_h = str(pos_obj.get("coin") or "").upper()
                    hl_m = getattr(_MACRO_RADARS, "_hl_mark_prices", None) or {}
                    mk_h = float(hl_m.get(cn_h) or 0.0)
                    if mk_h > 0.0:
                        mark_val = mk_h
                elif pmkt == "polymarket":
                    tok_pm = str(pos_obj.get("token_id") or "").strip()
                    if tok_pm and client is not None:
                        try:
                            mid_r = await client.get(
                                "https://clob.polymarket.com/midpoint",
                                params={"token_id": tok_pm},
                                timeout=4.0,
                            )
                            if mid_r.status_code == 200:
                                mid_d = mid_r.json() if hasattr(mid_r, "json") else {}
                                mk_pm = float((mid_d or {}).get("mid") or 0.0)
                                if 0.0 < mk_pm < 1.0:
                                    mark_val = mk_pm
                        except Exception:
                            pass
                ev_c = _PAPER_TRADER.manual_close_position(pos_id, mark_val=mark_val)
                if ev_c is not None:
                    await _persist_dedup_state_now(client, _FOMO_RADAR_REF)
                    if msg_id:
                        await edit_telegram_message(
                            client, cfg, chat_id, msg_id,
                            ev_c["text"],
                            reply_markup=ev_c.get("reply_markup"),
                        )
                    await _reply_cb("✂️ Paper position closed")
                else:
                    await _reply_cb("Could not close")
                return
            if data.startswith("pp:mbuy:"):
                rest_mb = data[8:].strip()
                ch_short, _, ca_mb = rest_mb.partition(":")
                ch_mb = {"sol": "solana", "base": "base", "bsc": "bsc", "xlayer": "xlayer", "ink": "ink"}.get(ch_short.strip().lower(), "")
                ca_mb = ca_mb.strip()
                if not ch_mb or not ca_mb:
                    if edge_answered:
                        await _paper_send_owner_dm(client, cfg, "⚠️ <b>Paper Buy skipped:</b> unsupported chain.", disable_notification=True)
                    else:
                        await _reply_cb("Unsupported chain")
                    return
                bp_mb = get_cached_live_pair(ch_mb, ca_mb, max_age_sec=30.0)
                if not isinstance(bp_mb, dict):
                    td_mb = await fetch_dex_token_cached(client, ca_mb, ttl_sec=10.0, timeout=7.0, max_retries=0, chain=ch_mb)
                    rps_mb = (td_mb or {}).get("pairs") if isinstance(td_mb, dict) else None
                    if isinstance(rps_mb, list) and rps_mb:
                        bp_mb = select_best_pair(rps_mb, ch_mb, ca_mb)
                if not isinstance(bp_mb, dict):
                    if edge_answered:
                        await _paper_send_owner_dm(client, cfg, f"⚠️ <b>Paper Buy skipped:</b> no active DEX pair found for <code>{html.escape(ca_mb)}</code>.", disable_notification=True)
                    else:
                        await _reply_cb("No active DEX pair found")
                    return
                mc_mb = float(bp_mb.get("marketCap") or bp_mb.get("fdv") or 0.0)
                liq_mb = float((bp_mb.get("liquidity") or {}).get("usd") or 0.0)
                sym_mb = str((bp_mb.get("baseToken") or {}).get("symbol") or "TOKEN").strip().lstrip("$")
                jq_mb = None
                if ch_mb == "solana":
                    sol_usd_mb = float((getattr(_MACRO_RADARS, "_hl_mark_prices", None) or {}).get("SOL") or 150.0)
                    jq_mb = await fetch_solana_roundtrip_quote_impact(
                        client, mint=ca_mb, stake_usd=6.0, sol_usd=sol_usd_mb, timeout=2.5
                    )
                pos_mb, txt_mb, kb_mb = _PAPER_TRADER.open_manual_meme_position(
                    chain=ch_mb, ca=ca_mb, symbol=sym_mb, entry_mcap=mc_mb, liq_usd=liq_mb, jup_quote=jq_mb,
                )
                if pos_mb is None or not txt_mb:
                    if edge_answered:
                        await _paper_send_owner_dm(client, cfg, f"⚠️ <b>Paper Buy skipped:</b> <b>${html.escape(sym_mb)}</b> (already open, low liq, or cap reached).", disable_notification=True)
                    else:
                        await _reply_cb("Skipped (already open / low liq / cash)")
                    return
                await _persist_dedup_state_now(client, _FOMO_RADAR_REF)
                await _paper_send_owner_dm(client, cfg, txt_mb, reply_markup=kb_mb, disable_notification=True)
                await _reply_cb(f"🤖 Manual Paper Buy: ${sym_mb}"[:120])
                return

        if data.startswith("lt:") and _CALLOUTS is not None:
            raw_tab = data[3:].strip().lower()
            tab_alias = {"flippers": "fade", "pump": "top"}
            norm_tab = tab_alias.get(raw_tab, raw_tab)
            if norm_tab in ("top", "vip", "fade", "refresh"):
                target_tab = "top" if norm_tab == "refresh" else norm_tab
                ok_b = await _CALLOUTS.refresh_live_traders_board(
                    client=client,
                    cfg=cfg,
                    group_ui=_GROUP_UI,
                    fomo_dir=_FOMO_DIR,
                    trader_stats=_TRADER_STATS,
                    alpha_hunter=_ALPHA_HUNTER,
                    cloud_bridge=_CLOUD_BRIDGE,
                    send_photo_fn=send_telegram_photo,
                    tab=target_tab,
                )
                label_map = {"top": "Top Traders", "vip": "Pinned VIP", "fade": "Fade / Toxic"}
                await answer_callback_query(client, cfg, cb_id, label_map.get(target_tab, "Updated") if ok_b else "No data")
                return

        if data.startswith("hlpnl:"):
            rest = data[6:]
            addr_h, _, coin_h = rest.partition(":")
            addr_h = addr_h.strip().lower()
            coin_h = coin_h.strip().upper()
            if not re.match(r"^0x[a-f0-9]{40}$", addr_h) or not coin_h:
                await answer_callback_query(client, cfg, cb_id, "Invalid HL target")
                return
            try:
                st_r, mids_r = await asyncio.gather(
                    client.post("https://api.hyperliquid.xyz/info", json={"type": "clearinghouseState", "user": addr_h}, timeout=5.0),
                    client.post("https://api.hyperliquid.xyz/info", json={"type": "allMids"}, timeout=5.0),
                )
                if st_r.status_code != 200:
                    await answer_callback_query(client, cfg, cb_id, "⏳ HL API busy — retry in a moment")
                    return
                st_d = st_r.json() or {}
                mids_d = mids_r.json() if mids_r.status_code == 200 and isinstance(mids_r.json(), dict) else {}
                mark_px = float(mids_d.get(coin_h) or 0.0)
                cur_mk = msg.get("reply_markup") or {}
                kb_rows = cur_mk.get("inline_keyboard") or []
                row0 = list(kb_rows[0]) if kb_rows else [
                    {"text": f"HL · {coin_h}", "url": f"https://app.hyperliquid.xyz/trade/{coin_h}"},
                ]
                pnl_in_row0 = any(str((b or {}).get("callback_data") or "").startswith("hlpnl:") for b in row0)
                pos_found = None
                for ap in (st_d.get("assetPositions") or []):
                    pos = ap.get("position") if isinstance(ap, dict) else None
                    if isinstance(pos, dict) and str(pos.get("coin") or "").upper() == coin_h and float(pos.get("szi") or 0.0) != 0.0:
                        pos_found = pos
                        break
                def _fp(p: float) -> str:
                    return f"${p:,.0f}" if p >= 1000 else (f"${p:.2f}" if p >= 1 else f"${p:.4f}")
                if pos_found is None:
                    btn_upd = {"text": "🏁 Closed · 🔄", "callback_data": data}
                    toast = f"Whale closed ${coin_h} (Mark {_fp(mark_px)})" if mark_px > 0 else f"Whale closed ${coin_h} position"
                else:
                    ntl = abs(float(pos_found.get("positionValue") or 0.0))
                    upnl = float(pos_found.get("unrealizedPnl") or 0.0)
                    lev_v = max(1.0, float(((pos_found.get("leverage") or {}).get("value")) or 1.0))
                    roe = (upnl / max(ntl / lev_v, 1.0)) * 100.0
                    u_sign = "+" if upnl >= 0 else "-"
                    btn_upd = {
                        "text": f"{'🟢' if upnl >= 0 else '🔴'} {u_sign}{format_usd(abs(upnl))} ({roe:+.0f}%) · 🔄",
                        "callback_data": data,
                        "style": "success" if upnl >= 0 else "danger",
                    }
                    t_parts = ([f"Mark {_fp(mark_px)}"] if mark_px > 0 else []) + [
                        f"Pos {format_usd(ntl)}",
                        f"uPnL {u_sign}{format_usd(abs(upnl))} ({roe:+.0f}% ROE)",
                    ]
                    toast = " · ".join(t_parts)
                if pnl_in_row0:
                    new_row0 = [
                        btn_upd if str((b or {}).get("callback_data") or "").startswith("hlpnl:") else dict(b)
                        for b in row0
                    ]
                    new_mk = {"inline_keyboard": [new_row0]}
                else:
                    new_mk = {"inline_keyboard": [row0, [btn_upd]]}
                if msg_id:
                    await client.post(
                        f"https://api.telegram.org/bot{cfg.telegram_bot_token}/editMessageReplyMarkup",
                        json={"chat_id": chat_id, "message_id": msg_id, "reply_markup": new_mk},
                        timeout=6.0,
                    )
                await answer_callback_query(client, cfg, cb_id, toast)
            except Exception:
                await answer_callback_query(client, cfg, cb_id, "⏳ HL API busy — retry in a moment")
            return

        if data.startswith("dos:") and _CALLOUTS is not None:
            h_low = data[4:].strip().lower().lstrip("@")
            dos_html = _CALLOUTS.build_dossier_html(h_low, trader_stats=_TRADER_STATS)
            orig_html = _get_cached_alert_html(chat_id, msg_id)
            cur_mk = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
            msg_meta_d = _ALERT_META_CACHE.get((str(chat_id), int(msg_id))) or {}
            ca_d = str(msg_meta_d.get("ca") or "")
            if orig_html and msg_id:
                updated_h = re.sub(r"<blockquote>[\s\S]*?</blockquote>", lambda _m: dos_html, orig_html, count=1)
                new_mk_d = _patch_keyboard_action_row(cur_mk, ca_d, tab="dossier", dossier_handle=h_low) if (cur_mk and ca_d) else cur_mk
                if msg_is_photo:
                    await edit_telegram_caption(client, cfg, chat_id, msg_id, updated_h, reply_markup=new_mk_d, update_canonical=False, active_tab="dossier")
                else:
                    await edit_telegram_message(client, cfg, chat_id, msg_id, updated_h, reply_markup=new_mk_d, update_canonical=False, active_tab="dossier")
            await answer_callback_query(client, cfg, cb_id, f"Dossier @{h_low}")
            return

        if data.startswith("pvip:") and _CALLOUTS is not None:
            if not is_owner:
                await answer_callback_query(client, cfg, cb_id, "Owner only")
                return
            h_low = data[5:].strip().lower().lstrip("@")
            now_p = _CALLOUTS.toggle_pinned_vip(h_low)
            await answer_callback_query(client, cfg, cb_id, f"📌 @{h_low} VIP" if now_p else f"Unpinned @{h_low}")
            return

        if data.startswith("pcsv:"):
            await answer_callback_query(client, cfg, cb_id, "CSV export retired — view graph in Obsidian")
            return

        if data.startswith("dig:"):
            tab = data[4:].strip().lower()
            if tab not in ("coins", "traders", "macro"):
                await answer_callback_query(client, cfg, cb_id, "Tab removed")
                return
            tab_toast = {
                "coins": "Top coins (peak from alert)",
                "traders": "Top traders by winrate",
                "macro": "Hyperliquid & Polymarket",
            }.get(tab, "Digest updated")
            # Проверяем, не нажата ли уже активная вкладка (убирает лишние 400 message is not modified)
            cur_mk = msg.get("reply_markup") if isinstance(msg.get("reply_markup"), dict) else None
            already_active = False
            if cur_mk:
                for row in cur_mk.get("inline_keyboard") or []:
                    for btn in row:
                        if btn.get("callback_data") == data and btn.get("style") == "primary":
                            already_active = True
                            break
            if already_active:
                await answer_callback_query(client, cfg, cb_id, tab_toast)
                return

            digest_data: dict[str, Any] = {}
            if _FOMO_RADAR is not None:
                snap_by_id = (
                    _FOMO_RADAR.get_digest_snapshot(msg_id)
                    if (msg_id and hasattr(_FOMO_RADAR, "get_digest_snapshot"))
                    else None
                )
                pinned_id = int(getattr(_GROUP_UI, "last_digest_pin_msg_id", 0) or 0)
                if isinstance(snap_by_id, dict) and snap_by_id:
                    digest_data = dict(snap_by_id)
                elif (not msg_id or (pinned_id and msg_id == pinned_id)) and _FOMO_RADAR.last_digest_snapshot:
                    digest_data = dict(_FOMO_RADAR.last_digest_snapshot)
            if not digest_data:
                if msg_id:
                    await answer_callback_query(client, cfg, cb_id, "Digest expired — see latest pinned report")
                    return
                if _TRADER_STATS is not None:
                    alerted_set = (
                        {k for k, v in _FOMO_RADAR.alerted_milestones.items() if v}
                        if _FOMO_RADAR is not None
                        else None
                    )
                    digest_data = _TRADER_STATS.get_daily_digest_data(24.0, alerted_addrs=alerted_set)
            new_cap = format_digest_tab_caption(tab, digest_data, _ALPHA_HUNTER)
            new_mk = build_digest_keyboard(tab)
            if msg_id:
                await edit_alert_smart(
                    client,
                    cfg,
                    chat_id,
                    msg_id,
                    new_cap,
                    reply_markup=new_mk,
                    force_is_photo=msg_is_photo,
                    update_canonical=False,
                )
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled and digest_data:
                date_str_d = str(digest_data.get("date_str") or "")
                digest_tabs = {
                    "coins": format_digest_tab_caption("coins", digest_data, _ALPHA_HUNTER),
                    "traders": format_digest_tab_caption("traders", digest_data, _ALPHA_HUNTER),
                    "macro": format_digest_tab_caption("macro", digest_data, _ALPHA_HUNTER),
                }
                kv_d: dict[str, Any] = {
                    "digest_latest": {"date_str": date_str_d, "msg_ids": [int(msg_id)] if msg_id else [], "tabs": digest_tabs}
                }
                if msg_id:
                    kv_d[f"digest_msg:{int(msg_id)}"] = {"date_str": date_str_d, "tabs": digest_tabs}
                _spawn_bg(_CLOUD_BRIDGE.push_sync(client, kv=kv_d))
            await answer_callback_query(client, cfg, cb_id, tab_toast)
            return

        if data.startswith("mt:"):
            if not is_owner:
                await answer_callback_query(client, cfg, cb_id, "Owner only")
                return
            target_handle = data[3:].strip().lower().lstrip("@")
            if not target_handle or _GROUP_UI is None:
                await answer_callback_query(client, cfg, cb_id, "Failed to update mute")
                return
            now_muted = _GROUP_UI.toggle_mute_trader(target_handle)
            _spawn_bg(_GROUP_UI.sync_to_github(client))
            markup = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
            if isinstance(markup, dict) and msg_id:
                kb = markup.get("inline_keyboard") or []
                new_kb: list[list[dict[str, Any]]] = []
                for row in kb:
                    new_row: list[dict[str, Any]] = []
                    for btn in row:
                        b_copy = dict(btn)
                        if b_copy.get("callback_data") == data:
                            b_copy["text"] = "Muted" if now_muted else "Whale"
                            b_copy.pop("icon_custom_emoji_id", None)
                        new_row.append(b_copy)
                    new_kb.append(new_row)
                await edit_telegram_reply_markup(
                    client, cfg, chat_id, msg_id, {"inline_keyboard": new_kb}
                )
            if now_muted:
                toast = f"🔇 @{target_handle} muted from solo feed (stays in COMBO)"
            else:
                still_auto_muted = (
                    _TRADER_STATS.get_tier(target_handle, VIP_FOMO_TRADERS, MUTED_SOLO_TRADERS) == "muted"
                    if _TRADER_STATS is not None
                    else (target_handle in MUTED_SOLO_TRADERS)
                )
                toast = (
                    f"ℹ️ Manual mute removed, but @{target_handle} is auto-muted by stats"
                    if still_auto_muted
                    else f"🔔 @{target_handle} unmuted for solo feed"
                )
            await answer_callback_query(client, cfg, cb_id, toast)
            return

        if data.startswith("mute:"):
            if not is_owner:
                await answer_callback_query(client, cfg, cb_id, "Owner only")
                return
            ca = data[5:].strip()
            if not ca or _FOMO_RADAR is None:
                await answer_callback_query(client, cfg, cb_id, "Radar inactive")
                return
            now_muted = _FOMO_RADAR.toggle_mute_token(ca)
            markup = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
            if isinstance(markup, dict) and msg_id:
                kb = markup.get("inline_keyboard") or []
                new_kb = []
                for row in kb:
                    new_row = []
                    for btn in row:
                        b_copy = dict(btn)
                        if b_copy.get("callback_data") == data:
                            b_copy["text"] = "Muted" if now_muted else "Mute"
                            b_copy.pop("icon_custom_emoji_id", None)
                        new_row.append(b_copy)
                    new_kb.append(new_row)
                await edit_telegram_reply_markup(
                    client, cfg, chat_id, msg_id, {"inline_keyboard": new_kb}
                )
            toast = (
                "🔕 Token muted for 24h (no COMBO / Exit / DCA / x-replies)"
                if now_muted
                else "🔔 Token unmuted — alerts active"
            )
            await answer_callback_query(client, cfg, cb_id, toast)
            return

        if data.startswith("hld:"):
            chain_id, raw_ca, ca_key = _resolve_token_chain_and_raw(data[4:].strip())
            if not ca_key or not msg_id or not _is_valid_token_address(raw_ca):
                await answer_callback_query(client, cfg, cb_id)
                return
            cached_html = _get_cached_alert_html(chat_id, msg_id)
            if not cached_html or "<blockquote>" not in cached_html:
                await answer_callback_query(client, cfg, cb_id, "Card expired (>60 alerts)")
                return
            if chain_id in ("base", "ethereum", "bsc", "xlayer", "ink"):
                await answer_callback_query(client, cfg, cb_id, "Loading holders…")
                if chain_id == "ink":
                    from scam_firewall import check_evm_rpc_contract_safety, fetch_geckoterminal_token_info

                    rpc_h, gt_h = await asyncio.gather(
                        check_evm_rpc_contract_safety(client, "ink", ca_key),
                        fetch_geckoterminal_token_info(client, "ink", ca_key),
                    )
                    ink_flags: list[str] = []
                    if rpc_h.get("has_selfdestruct"):
                        ink_flags.append("Selfdestruct")
                    if rpc_h.get("owner_active"):
                        if rpc_h.get("is_proxy"):
                            ink_flags.append("Proxy")
                        if rpc_h.get("has_mint"):
                            ink_flags.append("Mint")
                        if rpc_h.get("has_blacklist"):
                            ink_flags.append("Blacklist")
                        if rpc_h.get("has_pause"):
                            ink_flags.append("Pause")
                    exp_u_i = html.escape(f"https://explorer.inkonchain.com/token/{ca_key}", quote=True)
                    dex_u_i = html.escape(f"https://dexscreener.com/ink/{ca_key}", quote=True)
                    i_lines = ["<b>HOLDERS · INK</b>"]
                    if ink_flags:
                        i_lines.append("⚠️ <b>Risks:</b> <code>" + html.escape(" · ".join(ink_flags[:4])) + "</code>")
                    own_lbl = "Active" if rpc_h.get("owner_active") else ("Renounced" if rpc_h.get("ok") else "?")
                    i_parts = [f"<b>Owner</b> <code>{own_lbl}</code>"]
                    if float(gt_h.get("top10_pct") or 0.0) > 0.0:
                        i_parts.append(f"<b>Top-10</b> <code>{float(gt_h['top10_pct']):.1f}%</code>")
                    if int(gt_h.get("holder_count") or 0) > 0:
                        i_parts.append(f"<b>Holders</b> <code>{format_compact_num(int(gt_h['holder_count']))}</code>")
                    if float(gt_h.get("gt_score") or 0.0) > 0.0:
                        i_parts.append(f"<b>GT</b> <code>{float(gt_h['gt_score']):.0f}</code>")
                    i_lines.append(" · ".join(i_parts[:3]))
                    if len(i_parts) > 3:
                        i_lines.append(" · ".join(i_parts[3:]))
                    i_lines.append(f'<a href="{exp_u_i}">Inkscan</a> · <a href="{dex_u_i}">DEX</a>')
                    hld_bq = "<blockquote>" + "\n".join(i_lines) + "</blockquote>"
                else:
                    sec_data_mc = await check_evm_multichain_security(client, chain_id, ca_key)
                    if not isinstance(sec_data_mc, dict):
                        sec_data_mc = None
                    if chain_id == "xlayer":
                        from scam_firewall import fetch_geckoterminal_token_info

                        gt_x = await fetch_geckoterminal_token_info(client, "xlayer", ca_key)
                        if isinstance(sec_data_mc, dict) and gt_x.get("ok"):
                            if int(sec_data_mc.get("holder_count") or 0) <= 0 and int(gt_x.get("holder_count") or 0) > 0:
                                sec_data_mc["holder_count"] = int(gt_x["holder_count"])
                            if float(sec_data_mc.get("top10_pct") or 0.0) <= 0.0 and float(gt_x.get("top10_pct") or 0.0) > 0.0:
                                sec_data_mc["top10_pct"] = float(gt_x["top10_pct"])
                    hld_bq = _build_multichain_holders_blockquote(chain_id, ca_key, sec_data=sec_data_mc, fomo_h_data=None)
                if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                    _spawn_bg(_CLOUD_BRIDGE.push_sync(client, snapshots=[{"ca": ca_key, "holders_html": hld_bq}]))
                updated_html = _replace_metrics_blockquote(cached_html, hld_bq)
                cur_mk = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
                dos_h_mc = str((_ALERT_META_CACHE.get((str(chat_id), int(msg_id))) or {}).get("dossier_handle") or "")
                new_mk = _patch_keyboard_action_row(cur_mk, raw_ca, tab="holders", dossier_handle=dos_h_mc)
                await edit_alert_smart(
                    client,
                    cfg,
                    chat_id,
                    msg_id,
                    updated_html,
                    reply_markup=new_mk,
                    force_is_photo=msg_is_photo,
                    update_canonical=False,
                    active_tab="holders",
                )
                return
            cached_snap = _SNAP_CACHE.get(ca_key)
            used_cached_snap = bool(cached_snap and (time.monotonic() - cached_snap[0] < 180.0))
            answered = False
            snap: dict[str, Any] | None = None
            fomo_h_data = None
            if used_cached_snap and cached_snap is not None:
                snap = cached_snap[1]
            else:
                await answer_callback_query(client, cfg, cb_id, "Loading holders…")
                answered = True

                async def _fetch_oc() -> dict[str, Any] | None:
                    tdata = await request_json_safe(
                        client, "GET", DEX_TOKENS_URL.format(address=raw_ca), timeout=8.0, max_retries=1
                    )
                    pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
                    if chain_id == "solana":
                        p_addrs = {
                            str(p.get("pairAddress") or "").strip()
                            for p in (pairs or [])
                            if isinstance(p, dict) and p.get("pairAddress")
                        }
                        s_res = await fetch_solana_deep_snapshot(
                            client,
                            raw_ca,
                            p_addrs,
                            cfg.helius_api_key,
                            _FOMO_DIR,
                            sol_shadow_wallets=(_ALPHA_HUNTER.sol_shadow_wallets if _ALPHA_HUNTER is not None else None),
                        )
                        if s_res and s_res.get("ok"):
                            bp_h = select_best_pair(pairs or [], "solana", raw_ca) if isinstance(pairs, list) else None
                            cr_h = (bp_h or {}).get("pairCreatedAt")
                            s_res["bundle"] = await detect_solana_bundles(
                                client, raw_ca, s_res, cfg.helius_api_key, cr_h
                            )
                        return s_res

                    # Elysium retired in v10
                    return {"ok": False}

                snap, fomo_h_data = await asyncio.gather(_fetch_oc(), fomo_h_task)
                if snap and snap.get("ok"):
                    _SNAP_CACHE[ca_key] = (time.monotonic(), snap)
                    _prune_lru(_SNAP_CACHE, max_size=300, drop=80)

            if not snap or not snap.get("ok"):
                if not answered:
                    await answer_callback_query(client, cfg, cb_id, "Failed to load holders")
                return

            dev_p = float(snap.get("creator_pct") or 0.0)
            t10_p = float(snap.get("people_top10_pct") or 0.0)
            f_cnt = int((fomo_h_data or {}).get("total_holders") or len(snap.get("fomo_holders") or []))
            if not answered:
                await answer_callback_query(
                    client, cfg, cb_id, f"Dev {dev_p:.1f}% · Top-10 {t10_p:.1f}% · FOMO: {f_cnt}"
                )

            hld_bq = build_holders_blockquote(snap, raw_ca, fomo_holders_data=fomo_h_data, chain=chain_id)
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                _spawn_bg(_CLOUD_BRIDGE.push_sync(client, snapshots=[{"ca": ca_key, "holders_html": hld_bq}]))
            updated_html = _replace_metrics_blockquote(cached_html, hld_bq)
            cur_mk = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)
            dos_h_sol = str((_ALERT_META_CACHE.get((str(chat_id), int(msg_id))) or {}).get("dossier_handle") or "")
            new_mk = _patch_keyboard_action_row(cur_mk, raw_ca, tab="holders", dossier_handle=dos_h_sol)
            await edit_alert_smart(
                client,
                cfg,
                chat_id,
                msg_id,
                updated_html,
                reply_markup=new_mk,
                force_is_photo=msg_is_photo,
                update_canonical=False,
                active_tab="holders",
            )
            return

        if data.startswith("flw:"):
            await answer_callback_query(client, cfg, cb_id, "Flow tab removed — use Overview / Holders")
            return

        if data.startswith("ref:"):
            chain_id, raw_ca, ca_key = _resolve_token_chain_and_raw(data[4:].strip())
            if not ca_key or not _is_valid_token_address(raw_ca):
                await answer_callback_query(client, cfg, cb_id)
                return
            if chain_id == "xlayer":
                xl_ps_ref = await fetch_geckoterminal_token_pairs(client, "xlayer", [raw_ca], ttl_sec=4.0, timeout=6.0)
                tdata = {"pairs": xl_ps_ref}
                jup_map = {}
            elif chain_id == "solana":
                ds_coro = request_json_safe(
                    client, "GET", DEX_TOKENS_URL.format(address=raw_ca), timeout=6.0, max_retries=1
                )
                tdata, jup_map = await asyncio.gather(
                    ds_coro,
                    fetch_jupiter_v3_prices(client, [raw_ca], timeout=1.8),
                )
            else:
                tdata = await fetch_dex_token_cached(client, raw_ca, ttl_sec=4.0, timeout=6.0, max_retries=1, chain=chain_id)
                jup_map = {}
            pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
            if not isinstance(pairs, list) or not pairs:
                await answer_callback_query(client, cfg, cb_id, "No fresh market data")
                return
            best_pair = select_best_pair(pairs, chain_id, raw_ca)
            if not best_pair:
                await answer_callback_query(client, cfg, cb_id, f"No valid pair on {chain_id.title()}")
                return
            if chain_id == "solana" and jup_map:
                best_pair = apply_jupiter_price_overlay(best_pair, jup_map.get(raw_ca.lower()))
            put_cached_live_pair(chain_id, raw_ca, best_pair)
            sym = str((best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
            cur_mcap = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
            liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
            created_ms = best_pair.get("pairCreatedAt")
            age_min: float | None = (
                max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
                if created_ms
                else None
            )
            _, _, buys_pct = extract_buys_sells(best_pair, age_min)

            rec = _FOMO_RADAR.tracked_alerts.get(ca_key) if _FOMO_RADAR is not None else None
            msg_meta = _ALERT_META_CACHE.get((str(chat_id), int(msg_id))) or {}
            entry_mcap = float(msg_meta.get("entry_mcap") or (rec or {}).get("entry_mcap") or 0.0)
            sec_text = str((rec or {}).get("sec_text") or "")
            saved_pool = str((rec or {}).get("pool_address") or "")

            delta_s, _ = _format_mc_delta(cur_mcap, entry_mcap)
            delta_toast = f" ({delta_s})" if delta_s else ""

            toast = f"${sym} · MC {format_usd(cur_mcap)}{delta_toast} · Liq {format_usd(liq_usd)}"
            await answer_callback_query(client, cfg, cb_id, toast)

            new_mc_btn = build_live_mc_button(raw_ca, cur_mcap, entry_mcap)
            cur_mk = msg.get("reply_markup") or _get_cached_alert_markup(chat_id, msg_id)

            cached_html = _get_cached_alert_html(chat_id, msg_id)
            dos_h_meta = str(msg_meta.get("dossier_handle") or "")
            if cached_html and "<blockquote>" in cached_html and msg_id:
                new_mk = _patch_keyboard_action_row(cur_mk, raw_ca, new_mc_btn=new_mc_btn, tab="overview", dossier_handle=dos_h_meta)
                updated_html = patch_metrics_blockquote_live(
                    cached_html, cur_mcap, liq_usd, entry_mcap=entry_mcap, age_min=age_min, sec_text=sec_text
                )
                fresh_png: bytes | None = None
                if msg_is_photo:
                    fresh_png = await _render_live_chart_for_pair(
                        client,
                        best_pair,
                        age_min,
                        entry_mcap=entry_mcap,
                        tier="",
                        buys_pct=buys_pct,
                        fallback_pool=saved_pool,
                        network=chain_id,
                        whale_entry_ts=float((rec or {}).get("whale_entry_ts") or 0.0),
                        whale_entry_mcap=float((rec or {}).get("whale_entry_mcap") or 0.0),
                    )
                await edit_alert_smart(
                    client,
                    cfg,
                    chat_id,
                    msg_id,
                    updated_html,
                    reply_markup=new_mk,
                    photo_bytes=fresh_png,
                    force_is_photo=msg_is_photo,
                    update_canonical=True,
                    active_tab="overview",
                )
            elif msg_id:
                only_mc_mk = _patch_keyboard_action_row(cur_mk, raw_ca, new_mc_btn=new_mc_btn)
                if only_mc_mk:
                    await edit_telegram_reply_markup(client, cfg, chat_id, msg_id, only_mc_mk)
            return

    await answer_callback_query(client, cfg, cb_id)


async def broadcast_alert(
    client: httpx.AsyncClient,
    cfg: Config,
    topic_slot: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    disable_notification: bool = False,
    photo_bytes: bytes | None = None,
    meta: dict[str, Any] | None = None,
    reply_to_message_id: int | None = None,
) -> list[tuple[str, int, int | None]]:
    """
    Отправляет алерт (как фото+подпись с PNG-графиком или текст) в нужную ветку закрытой группы
    (combo / vip / feed) и (если включено send_to_dm) в личку владельца.
    """
    targets: list[tuple[str, int, int | None]] = []
    has_group = bool(_GROUP_UI and _GROUP_UI.group_chat_id)
    send_dm = True if (not has_group or _GROUP_UI is None) else _GROUP_UI.send_to_dm

    async def _send_one_target(t_chat: str, t_thread: int | None) -> tuple[str, int, int | None] | None:
        used_photo = False
        mid_out: int | None = None
        if photo_bytes:
            mid_out = await send_telegram_photo(
                client,
                cfg,
                photo_bytes,
                text,
                reply_markup=reply_markup,
                chat_id=t_chat,
                message_thread_id=t_thread,
                disable_notification=disable_notification,
            )
            used_photo = bool(mid_out)
        if not mid_out:
            mid_out = await send_telegram_message(
                client,
                cfg,
                text,
                reply_markup=reply_markup,
                chat_id=t_chat,
                reply_to_message_id=reply_to_message_id,
                message_thread_id=t_thread,
                disable_notification=disable_notification,
            )
        if mid_out:
            rendered = _trim_caption_html(text) if used_photo else text
            _cache_alert_html(
                t_chat,
                mid_out,
                text,
                reply_markup,
                is_photo=used_photo,
                rendered_text=rendered,
                active_tab="overview",
                meta=meta,
            )
            return (t_chat, mid_out, t_thread)
        return None

    send_jobs: list[Any] = []
    if send_dm:
        send_jobs.append(_send_one_target(cfg.telegram_chat_id, None))
    if has_group and _GROUP_UI is not None:
        # Never silently leak alerts into APEX (topics["combo"]) when a target topic is missing!
        thread_id = _GROUP_UI.topics.get(topic_slot)
        if not thread_id:
            logger.warning("Пропуск group-алерта для %s: топик не создан (APEX fallback отключён)", topic_slot)
        else:
            send_jobs.append(_send_one_target(_GROUP_UI.group_chat_id, thread_id))
    if send_jobs:
        res_targets = await asyncio.gather(*send_jobs, return_exceptions=True)
        for rt in res_targets:
            if isinstance(rt, tuple) and len(rt) == 3:
                targets.append(rt)

    # Мгновенно пушим свежую карточку в Cloudflare D1, чтобы Edge-кнопки работали <150мс с первой секунды
    if targets and _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled and isinstance(meta, dict) and meta.get("ca"):
        ca_m = str(meta["ca"]).lower()
        em_m = float(meta.get("entry_mcap") or 0.0)
        card_rows = [
            {
                "card_key": f"{tc}:{int(tm)}",
                "ca": ca_m,
                "chat_id": str(tc),
                "msg_id": int(tm),
                "thread_id": th,
                "is_photo": _is_cached_alert_photo(tc, tm),
                "entry_mcap": em_m,
                "overview_html": _get_cached_alert_html(tc, tm) or text,
                "markup": reply_markup,
                "active_tab": "overview",
            }
            for tc, tm, th in targets
        ]
        _spawn_bg(_CLOUD_BRIDGE.push_sync(client, cards=card_rows))

    if targets:
        _bump_telemetry("alerts_sent", str(topic_slot or "other"))

    return targets






async def post_and_pin_digest(
    client: httpx.AsyncClient,
    cfg: Config,
    digest_data: dict[str, Any],
) -> list[tuple[str, int, int | None]]:
    """Тихо отправляет утренний PNG-дайджест с интерактивными вкладками в FOMO COMBO и автозакрепляет его."""
    now_utc = datetime.now(timezone.utc)
    date_str = now_utc.strftime("%d.%m.%Y")
    snap = dict(digest_data)
    snap["date_str"] = date_str
    # Daily Brutal Edge Advisor: pull 7d D1 learning summary every morning (not Sunday-only)
    if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
        learn_7d = await _CLOUD_BRIDGE.fetch_learning_summary(client, days=7)
        if learn_7d:
            snap["learning_7d"] = learn_7d
    if _MACRO_RADARS is not None:
        if hasattr(_MACRO_RADARS, "get_pm_summary"):
            snap["pm_summary"] = _MACRO_RADARS.get_pm_summary(days=7)
        if hasattr(_MACRO_RADARS, "get_hl_summary"):
            snap["hl_summary"] = _MACRO_RADARS.get_hl_summary(days=7)
        hl_mids_d: dict[str, float] = dict(getattr(_MACRO_RADARS, "_hl_mark_prices", None) or {})
        hl_oi_d = getattr(_MACRO_RADARS, "hl_oi_snapshots", None) or {}
        for c_k, c_v in hl_oi_d.items():
            if isinstance(c_v, dict) and c_k not in hl_mids_d and float(c_v.get("mark_px") or 0.0) > 0.0:
                hl_mids_d[str(c_k).upper()] = float(c_v["mark_px"])
        fetched_mids_d, top_carries_d, live_macro_d = await asyncio.gather(
            fetch_hl_mids_fast(client),
            fetch_top_funding_carries(client, hl_oi_snapshots=hl_oi_d, limit=3),
            fetch_live_macro_snapshot(client),
        )
        hl_mids_d.update(fetched_mids_d)
        top_carry_d = top_carries_d[0] if top_carries_d else None
        if hasattr(_MACRO_RADARS, "get_open_pm_bets_deduped"):
            open_pm = _MACRO_RADARS.get_open_pm_bets_deduped(limit=4)
        else:
            raw_open_pm = sorted(
                [b for b in (getattr(_MACRO_RADARS, "pm_tracked_bets", None) or {}).values() if isinstance(b, dict) and not b.get("resolved")],
                key=lambda x: float(x.get("entry_ts") or x.get("ts") or 0.0),
                reverse=True,
            )
            open_pm = []
            seen_pm_mkts: set[str] = set()
            for b in raw_open_pm:
                mk_k = str(b.get("cond_id") or b.get("title") or "").strip().lower()
                if mk_k and mk_k in seen_pm_mkts:
                    continue
                if mk_k:
                    seen_pm_mkts.add(mk_k)
                open_pm.append(b)
                if len(open_pm) >= 4:
                    break
        snap["macro_snap"] = {
            "hl_coin_bias": getattr(_MACRO_RADARS, "hl_coin_bias", None) or {},
            "hl_liq_magnets": compute_hl_liq_magnets(getattr(_MACRO_RADARS, "hl_whale_positions", None), hl_mids_d, max_items=3),
            "top_carry": top_carry_d,
            "top_carries": top_carries_d,
            "live_macro": live_macro_d,
            "pm_open_bets": open_pm,
        }
    # Item #13: merge trader_stats + learning_ledger + active_callouts into Digest top_runners (matching Pulse)
    try:
        merged_toks, _ = select_bot_top_signals(
            trader_stats=_TRADER_STATS,
            learning_ledger=_LEARNING_LEDGER,
            active_callouts=(_CALLOUTS.active_callouts if _CALLOUTS is not None else None),
            max_tokens=15,
        )
        runners_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        for r_ex in (snap.get("top_runners") or []):
            if not isinstance(r_ex, dict):
                continue
            r_ch = str(r_ex.get("chain_id") or r_ex.get("chain") or "").strip().lower()
            r_ca = str(r_ex.get("raw_address") or r_ex.get("token_address") or "").strip().lower()
            if r_ch in ("elysium", "ely", "") or not r_ca:
                continue
            runners_by_key[(r_ch, r_ca)] = dict(r_ex)
        for m_tok in merged_toks:
            m_ch_raw = str(m_tok.get("chain_raw") or m_tok.get("chain") or "").strip().lower()
            m_ch = {"sol": "solana", "bnb": "bsc", "eth": "ethereum"}.get(m_ch_raw, m_ch_raw)
            m_ca = str(m_tok.get("ca") or "").strip()
            if not m_ca or m_ch in ("elysium", "ely", ""):
                continue
            mk = (m_ch, m_ca.lower())
            prev_r = runners_by_key.get(mk)
            m_mult = float(m_tok.get("peak_mult") or 0.0)
            if prev_r is None or m_mult > float(prev_r.get("peak_mult") or 0.0):
                runners_by_key[mk] = {
                    "chain_id": m_ch,
                    "raw_address": m_ca,
                    "token_address": m_ca.lower(),
                    "symbol": str(m_tok.get("symbol") or "TOKEN"),
                    "peak_mult": m_mult,
                    "entry_mcap": float(m_tok.get("entry_mcap") or (prev_r or {}).get("entry_mcap") or 0.0),
                    "peak_mcap": float(m_tok.get("peak_mcap") or (prev_r or {}).get("peak_mcap") or 0.0),
                    "last_mcap": float(m_tok.get("cur_mcap") or (prev_r or {}).get("last_mcap") or 0.0),
                    "is_rug": bool((prev_r or {}).get("is_rug")),
                }
        snap["top_runners"] = sorted(
            runners_by_key.values(),
            key=lambda x: float(x.get("peak_mult") or 0.0),
            reverse=True,
        )[:15]
    except Exception as exc:
        logger.debug("Digest top_runners merge error: %s", exc)

    if _GROUP_UI is not None and _GROUP_UI.group_chat_id and not _GROUP_UI.topics.get("digest"):
        new_dtid = await _GROUP_UI.ensure_topic(client, cfg.telegram_bot_token, "digest", "PULSE & DIGEST")
        if new_dtid:
            try:
                await _GROUP_UI.sync_to_github(client)
            except Exception:
                pass

    png_bytes: bytes | None = None
    try:
        png_bytes = await asyncio.to_thread(
            render_digest_card_png,
            date_str=date_str,
            digest=snap,
            fomo_flow_24h=float(snap.get("fomo_flow_24h") or 0.0),
            active_whales_24h=int(snap.get("active_whales_24h") or 0),
            shadow_count=len(_ALPHA_HUNTER.shadow_wallets) if _ALPHA_HUNTER else 0,
            devs_count=len(_ALPHA_HUNTER.winner_devs) if _ALPHA_HUNTER else 0,
        )
    except Exception as exc:
        logger.warning("Ошибка рендера PNG-инфографики дайджеста: %s", exc)

    caption = format_digest_tab_caption("coins", snap, _ALPHA_HUNTER)
    markup = build_digest_keyboard("coins")

    sent = await broadcast_alert(
        client,
        cfg,
        "digest",
        caption,
        reply_markup=markup,
        disable_notification=True,
        photo_bytes=png_bytes,
    )
    if sent:
        global _DEDUP_PUSH_URGENT
        today_utc = now_utc.strftime("%Y-%m-%d")
        _DIGEST_SENT_DAYS_MEM.add(today_utc)
        if _TRADER_STATS is not None and hasattr(_TRADER_STATS, "mark_digest_sent"):
            try:
                _TRADER_STATS.mark_digest_sent()
            except Exception as exc:
                logger.warning("Ошибка mark_digest_sent: %s", _redact_secrets(exc))
        _DEDUP_PUSH_URGENT = True
    if sent and _FOMO_RADAR is not None:
        try:
            _FOMO_RADAR.last_digest_snapshot = snap
            for _, t_msg_id, _ in sent:
                if hasattr(_FOMO_RADAR, "set_digest_snapshot"):
                    _FOMO_RADAR.set_digest_snapshot(t_msg_id, snap)
            _FOMO_RADAR.save_state()
        except Exception as exc:
            logger.warning("Ошибка сохранения digest_snapshot: %s", _redact_secrets(exc))
    if sent and _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
        try:
            digest_tabs = {
                "coins": format_digest_tab_caption("coins", snap, _ALPHA_HUNTER),
                "traders": format_digest_tab_caption("traders", snap, _ALPHA_HUNTER),
                "macro": format_digest_tab_caption("macro", snap, _ALPHA_HUNTER),
            }
            msg_ids = [int(m) for _, m, _ in sent if m]
            kv_updates: dict[str, Any] = {
                "digest_latest": {"date_str": date_str, "msg_ids": msg_ids, "tabs": digest_tabs}
            }
            for mid in msg_ids:
                kv_updates[f"digest_msg:{mid}"] = {"date_str": date_str, "tabs": digest_tabs}
            _spawn_bg(_CLOUD_BRIDGE.push_sync(client, kv=kv_updates))
        except Exception as exc:
            logger.warning("Ошибка синхронизации digest_latest в Edge: %s", _redact_secrets(exc))
    if sent and _GROUP_UI is not None and _GROUP_UI.group_chat_id:
        try:
            for t_chat, t_msg_id, _ in sent:
                if t_chat == _GROUP_UI.group_chat_id:
                    old_pin = int(_GROUP_UI.last_digest_pin_msg_id or 0)
                    if old_pin and old_pin != t_msg_id:
                        await unpin_telegram_message(client, cfg, t_chat, old_pin)
                    if await pin_telegram_message(client, cfg, t_chat, t_msg_id):
                        _GROUP_UI.last_digest_pin_msg_id = t_msg_id
                        _GROUP_UI.save()
                        await _GROUP_UI.sync_to_github(client)
                    break
        except Exception as exc:
            logger.warning("Ошибка закрепления дайджеста: %s", _redact_secrets(exc))
    return sent








def _is_muted_handle(handle: str) -> bool:
    """True для авто-замученных (fade) и вручную замученных трейдеров; Shadow-кошельки никогда не в муте."""
    h = str(handle or "").strip()
    if not h or h.lower().startswith(("shadow ", "insider_", "alt_", "🕵", "hop ")):
        return False
    if _GROUP_UI is not None and _GROUP_UI.is_trader_muted(h):
        return True
    if _TRADER_STATS is not None:
        return _TRADER_STATS.get_tier(h, set(), set(), chain_id="solana") == "muted"
    return False








def _combo_milestone_for(
    buyers_map: dict[str, float],
    mcap_val: float,
    age_min: float | None,
    sent_milestones: set[int],
    liq_usd: float = 5000.0,
    last_combo_ts: float = 0.0,
) -> int | None:
    """
    Единый фильтр COMBO (Weighted + Early $8K + Mature-aware v12):
    - Минимум 1 не-замученный кит (две exit-liquidity обезьяны НЕ триггерят COMBO 2);
    - Свежие монеты (<$300K и <=24ч): 2 / 5 / 10 китов, сумма >= $500, MC >= $8K, Liq >= $4K;
    - Тяжёлые/старые (>= $300K или >24ч): 3 / 5 / 10 китов, сумма >= $3,000;
    - 15-минутный cooldown между последовательными COMBO (<10 китов), чтобы не дублировать 4→5 за секунды.
    """
    if float(mcap_val or 0.0) < 8_000.0 or float(liq_usd or 0.0) < 4_000.0:
        return None
    active_buyers = {h: float(v or 0.0) for h, v in buyers_map.items() if float(v or 0.0) > 0.0}
    combo_count = len(active_buyers)
    if combo_count < 3:
        return None
    # Защита от мусорных COMBO: хотя бы 1 кит не должен быть в авто/ручном муте
    if not any(not _is_muted_handle(h) for h in active_buyers.keys()):
        return None
    total_usd = sum(active_buyers.values())
    if _is_mature_token(mcap_val, age_min):
        if combo_count < 3 or total_usd < 3_000.0:
            return None
        ms = next((m for m in (10, 5, 3) if combo_count >= m), None)
    else:
        if total_usd < 500.0:
            return None
        ms = next((m for m in (10, 5, 3) if combo_count >= m), None)
    if ms is None or ms in sent_milestones:
        return None
    if ms < 10 and last_combo_ts > 0.0 and (time.time() - last_combo_ts) < 900.0:
        return None
    return ms


def _compute_conviction(
    handle: str,
    chain_id: str,
    usd_val: float,
    fomo_profile: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Оценивает убеждённость входа: размер сделки к среднему чеку трейдера и к балансу."""
    avg_usd = 0.0
    calls_n = 0
    if _TRADER_STATS is not None and handle:
        avg_usd, calls_n = _TRADER_STATS.get_avg_buy_usd(handle, chain_id=chain_id)
    ratio = (usd_val / avg_usd) if (calls_n >= 3 and avg_usd > 0.0) else 0.0
    bal = float((fomo_profile or {}).get("balance_usd") or 0.0)
    is_high = bool(ratio >= 2.5 and usd_val >= 400.0)
    is_dust = bool(
        (calls_n >= 4 and avg_usd >= 300.0 and 0.0 < ratio < 0.35)
        or (bal >= 250_000.0 and usd_val < 500.0)
    )
    return {
        "ratio": round(ratio, 1),
        "calls_n": calls_n,
        "avg_usd": avg_usd,
        "is_high": is_high,
        "is_dust": is_dust,
    }










async def _maybe_send_second_wave_reply(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    token_address: str,
    symbol: str,
    handle: str,
    buy_usd: float,
    mcap_val: float,
    liq_usd: float,
    age_min: float | None,
    min_mcap: float = 15_000.0,
    min_liq: float = 8_000.0,
    max_drawdown: float = 95.0,
    chain: str = "elysium",
) -> bool:
    """
    Автоматический реплай «ВТОРАЯ ВОЛНА» (без команд):
    если алертованная монета откатилась на -35%+ от пика (спустя >=20м)
    и 2+ НОВЫХ не-замученных кита откупают дип (>= $500; >= $2,500 на тяжёлых) за 45м — шлём громкий реплай.
    """
    t_key = token_address.lower()
    rec = fomo_radar.tracked_alerts.get(t_key)
    if rec is None or not rec.get("targets") or fomo_radar.is_token_muted(token_address):
        return False

    # Всегда актуализируем пик при живой ликвидности
    if liq_usd >= 3000.0 and mcap_val > float(rec.get("peak_mcap") or 0.0):
        rec["peak_mcap"] = mcap_val

    eff_chain = str(rec.get("chain") or chain or "elysium").lower()
    is_muted_sw = _is_sol_muted_handle(handle) if eff_chain == "solana" else _is_muted_handle(handle)
    if is_muted_sw or buy_usd < 150.0 or liq_usd < min_liq or mcap_val < min_mcap:
        return False

    now_ts = time.time()
    alerted_ts = float(rec.get("alerted_at_ts") or now_ts)
    if (now_ts - alerted_ts) < 1200.0:
        return False
    last_sw = float(rec.get("second_wave_alerted_at") or 0.0)
    if (now_ts - last_sw) < 14_400.0:
        return False

    peak_mc = max(float(rec.get("peak_mcap") or 0.0), float(rec.get("entry_mcap") or 0.0))
    if peak_mc <= 0.0:
        return False
    drawdown_pct = (1.0 - (mcap_val / peak_mc)) * 100.0
    if drawdown_pct < 35.0 or drawdown_pct > max_drawdown:
        return False

    init_buyers = rec.get("initial_buyers") or set()
    if handle.lower() in init_buyers:
        return False

    # Копим новых дип-покупателей в скользящем 45-минутном окне
    sw_raw = [
        x
        for x in (rec.get("second_wave_buyers") or [])
        if isinstance(x, list) and len(x) >= 3 and (now_ts - float(x[0])) <= 2700.0
    ]
    sw_raw.append([now_ts, handle, round(float(buy_usd), 1)])
    rec["second_wave_buyers"] = sw_raw[-20:]

    wave_by_h: dict[str, tuple[str, float]] = {}
    for _, h_item, u_item in sw_raw:
        hk = str(h_item).lower()
        prev_h, prev_u = wave_by_h.get(hk, (str(h_item), 0.0))
        wave_by_h[hk] = (prev_h, prev_u + float(u_item))

    min_wave_usd = 2500.0 if _is_mature_token(mcap_val, age_min) else 500.0
    wave_sum = sum(v[1] for v in wave_by_h.values())
    if len(wave_by_h) < 2 or wave_sum < min_wave_usd:
        fomo_radar.save_state()
        return False

    targets = _reply_targets_for(fomo_radar, token_address, rec.get("targets"))
    if not targets:
        return False

    rec["second_wave_alerted_at"] = now_ts
    rec["second_wave_buyers"] = []
    # Переносим участников второй волны в initial_buyers, чтобы не дублировать их в следующей волне
    init_set = rec.setdefault("initial_buyers", set())
    for hk in wave_by_h.keys():
        init_set.add(hk)
    fomo_radar.save_state()

    ranked_w = sorted(wave_by_h.values(), key=lambda x: x[1], reverse=True)
    w_chain = str((rec or {}).get("chain") or "")
    w_parts = [
        f"{_buyer_links(h, chain=w_chain, bold=False)} {format_usd(u)}"
        for h, u in ranked_w[:5]
    ]
    sym_esc = html.escape(symbol)
    gmgn_sw_u = html.escape(format_gmgn_token_url(w_chain or "solana", token_address), quote=True)
    w_joined = " · ".join(w_parts)
    sw_text = (
        f'{_ui_emoji("combo")} <b>SECOND WAVE</b> · <a href="{gmgn_sw_u}"><b>${sym_esc}</b></a> · '
        f'<code>-{drawdown_pct:.0f}% dip · {_ru_whales(len(wave_by_h))} · +{format_usd(wave_sum)}</code>\n'
        f'↳ {w_joined} · MC <code>{format_usd(mcap_val)}</code> <i>(pk {format_usd(peak_mc)})</i>'
    )
    for t_chat, t_reply_id, t_thread_id in targets:
        await send_telegram_message(
            client,
            cfg,
            sw_text,
            chat_id=t_chat,
            reply_to_message_id=t_reply_id,
            message_thread_id=t_thread_id,
            disable_notification=False,
        )
    logger.info(
        "🔄 Громкая ВТОРАЯ ВОЛНА: $%s (-%.0f%% от пика, %d новых китов, +$%.0f)",
        symbol,
        drawdown_pct,
        len(wave_by_h),
        wave_sum,
    )
    return True


async def _send_scale_in_reply(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    token_address: str,
    symbol: str,
    buyers_items: dict[str, float],
    mcap_val: float,
    liq_usd: float,
    targets_raw: Any,
    *,
    milestone_code: int,
    chain: str = "elysium",
) -> bool:
    """Sends a compact SCALE-IN reply onto an existing card instead of posting a duplicate photo card."""
    targets = _reply_targets_for(fomo_radar, token_address, targets_raw)
    if not targets:
        return False
    ranked_b = sorted(buyers_items.items(), key=lambda x: x[1], reverse=True)
    total_u = sum(float(v or 0.0) for v in buyers_items.values())
    b_parts: list[str] = []
    for h, u in ranked_b[:4]:
        b_parts.append(f"{_buyer_links(h, chain=chain, bold=False)} {format_usd(u)}")
    extra = f" <i>+{len(ranked_b) - 4} more</i>" if len(ranked_b) > 4 else ""
    sym_esc = html.escape(symbol)
    gmgn_sc_u = html.escape(format_gmgn_token_url(chain, token_address), quote=True)
    b_joined = " · ".join(b_parts)
    reply_txt = (
        f'{_ui_emoji("combo")} <b>SCALE-IN</b> · <a href="{gmgn_sc_u}"><b>${sym_esc}</b></a> · '
        f'<code>{_ru_whales(len(buyers_items))} · {format_usd(total_u)}</code>\n'
        f'↳ {b_joined}{extra} · MC <code>{format_usd(mcap_val)}</code>'
    )
    for t_chat, t_reply_id, t_thread_id in targets:
        await send_telegram_message(
            client,
            cfg,
            reply_txt,
            chat_id=t_chat,
            reply_to_message_id=t_reply_id,
            message_thread_id=t_thread_id,
            disable_notification=(int(milestone_code) < 10),
        )
    return True








def _reply_targets_for(
    fomo_radar: ElysiumFomoRadar | None,
    token_address: str,
    fallback_targets: list[tuple[str, int, int | None]] | None = None,
) -> list[tuple[str, int, int | None]]:
    """Возвращает строго 1 приоритетную цель для реплая на каждый chat_id (combo > vip > feed, самый свежий msg_id)."""
    topics_map = _GROUP_UI.topics if _GROUP_UI is not None else None
    if fomo_radar is not None and hasattr(fomo_radar, "get_primary_reply_targets"):
        primary = fomo_radar.get_primary_reply_targets(token_address, topics_map)
        if primary:
            return primary
    if not fallback_targets:
        return []
    seen_c: dict[str, tuple[str, int, int | None]] = {}
    for t in fallback_targets:
        if isinstance(t, (list, tuple)) and len(t) >= 2:
            c_id = str(t[0])
            m_id = int(t[1])
            th_id = int(t[2]) if len(t) >= 3 and t[2] is not None else None
            prev = seen_c.get(c_id)
            if prev is None or m_id > prev[1]:
                seen_c[c_id] = (c_id, m_id, th_id)
    return list(seen_c.values())






_LAST_DEX_PAID_POLL_MONO: float = 0.0


async def process_dexscreener_paid_boosts(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
) -> None:
    """
    Тихое подтверждение DEX PAID / DEX BOOST ($0, 2 GET раз в 45с):
    - для Solana обновляет sol_dex_paid_cache для GOD CONFLUENCE и миграций;
    - шлёт тихий реплай СТРОГО на уже алертованные монеты в tracked_alerts (0 спама!).
    """
    global _LAST_DEX_PAID_POLL_MONO
    if stats.paused or not cfg.enable_fomo_radar:
        return
    now_m = time.monotonic()
    if (now_m - _LAST_DEX_PAID_POLL_MONO) < 45.0:
        return
    _LAST_DEX_PAID_POLL_MONO = now_m

    prof_data, boost_data = await asyncio.gather(
        request_json_safe(client, "GET", "https://api.dexscreener.com/token-profiles/latest/v1", timeout=8.0, max_retries=0),
        request_json_safe(client, "GET", "https://api.dexscreener.com/token-boosts/latest/v1", timeout=8.0, max_retries=0),
        return_exceptions=True,
    )
    events: list[tuple[str, str, str, int, str]] = []  # (ca_key, raw_ca, kind, amount, chain)
    if isinstance(prof_data, list):
        for item in prof_data:
            if not isinstance(item, dict):
                continue
            ch_id = str(item.get("chainId") or "").lower()
            raw_addr = str(item.get("tokenAddress") or "").strip()
            if ch_id in ("base", "ethereum", "bsc", "ink") and raw_addr.lower().startswith("0x") and len(raw_addr) == 42:
                events.append((raw_addr.lower(), raw_addr.lower(), "paid", 0, ch_id))
            elif ch_id == "solana" and 32 <= len(raw_addr) <= 44 and not raw_addr.startswith("0x"):
                events.append((raw_addr.lower(), raw_addr, "paid", 0, "solana"))
    if isinstance(boost_data, list):
        for item in boost_data:
            if not isinstance(item, dict):
                continue
            ch_id = str(item.get("chainId") or "").lower()
            raw_addr = str(item.get("tokenAddress") or "").strip()
            amt = int(item.get("amount") or item.get("totalAmount") or 0)
            if ch_id in ("base", "ethereum", "bsc", "ink") and raw_addr.lower().startswith("0x") and len(raw_addr) == 42:
                events.append((raw_addr.lower(), raw_addr.lower(), "boost", amt, ch_id))
            elif ch_id == "solana" and 32 <= len(raw_addr) <= 44 and not raw_addr.startswith("0x"):
                events.append((raw_addr.lower(), raw_addr, "boost", amt, "solana"))

    if not events:
        return

    now_ts = time.time()
    dirty = False
    for ca_key, raw_ca, kind, amt, ev_chain in events:
        if kind == "paid" and ev_chain in ("solana", "base", "ethereum", "bsc", "ink"):
            cache_k = f"{ev_chain}:{ca_key}"
            if cache_k not in fomo_radar.sol_dex_paid_cache:
                dirty = True
            fomo_radar.sol_dex_paid_cache[cache_k] = now_ts
            if ev_chain == "solana":
                fomo_radar.sol_dex_paid_cache[ca_key] = now_ts
        _PRE_CHART.record_event(
            ev_chain,
            ca_key,
            "dex_paid",
            "DEX Paid" if kind == "paid" else "Boost",
            ts=now_ts,
        )
        if kind == "paid" and _CALLOUTS is not None:
            pre_buyers_dp: list[tuple[str, str]] = []
            b_map_dp = _CALLOUTS.recent_buys.get((ev_chain, ca_key)) or {}
            for h_k, b_rec in b_map_dp.items():
                if not isinstance(b_rec, dict):
                    continue
                dt_b = now_ts - float(b_rec.get("ts") or 0.0)
                if 120.0 <= dt_b <= 3600.0:
                    pre_buyers_dp.append((str(b_rec.get("handle") or h_k), str(b_rec.get("wallet") or "")))
            if hasattr(_CALLOUTS.insider_hunter, "get_pre_dexpaid_candidates"):
                pre_buyers_dp.extend(
                    _CALLOUTS.insider_hunter.get_pre_dexpaid_candidates(ev_chain, raw_ca, now_ts=now_ts)
                )
            if pre_buyers_dp:
                _CALLOUTS.insider_hunter.record_dexpaid_event(
                    chain=ev_chain,
                    ca=raw_ca,
                    symbol=str((fomo_radar.tracked_alerts.get(ca_key) or {}).get("symbol") or "TOKEN"),
                    pre_buyers=pre_buyers_dp,
                    alpha_hunter=_ALPHA_HUNTER,
                )
        rec = fomo_radar.tracked_alerts.get(ca_key)
        if not rec or fomo_radar.is_token_muted(ca_key):
            continue
        seen_key = f"{kind}:{ca_key}"
        if seen_key in fomo_radar.dex_paid_seen:
            continue
        targets = _reply_targets_for(fomo_radar, ca_key, rec.get("targets") or [])
        if not targets:
            continue
        fomo_radar.dex_paid_seen[seen_key] = now_ts
        dirty = True

        rec_chain = str(rec.get("chain") or ev_chain or "elysium").lower()
        link_addr = str(rec.get("raw_address") or raw_ca)
        sym = html.escape(str(rec.get("symbol") or "TOKEN"))
        gmgn_dp_u = html.escape(format_gmgn_token_url(rec_chain, link_addr), quote=True)
        if kind == "boost":
            amt_s = f" (+{amt})" if amt > 0 else ""
            text = f'{_ui_emoji("combo")} <b>DEX BOOST{amt_s}</b> · <a href="{gmgn_dp_u}"><b>${sym}</b></a> · Boost live'
        else:
            text = f'{_ui_emoji("gem")} <b>DEX PAID</b> · <a href="{gmgn_dp_u}"><b>${sym}</b></a> · Profile &amp; socials verified'
        for t_chat, t_reply_id, t_thread_id in targets:
            await send_telegram_message(
                client,
                cfg,
                text,
                chat_id=t_chat,
                reply_to_message_id=t_reply_id,
                message_thread_id=t_thread_id,
                disable_notification=True,
            )
        logger.info("💎 Тихий реплай %s (%s): $%s", kind.upper(), rec_chain, rec.get("symbol"))
    if dirty:
        fomo_radar.save_state()


async def _hydrate_alert_cache_from_edge(
    client: httpx.AsyncClient | None,
    chat_id: str,
    msg_id: int,
) -> tuple[str | None, dict[str, Any] | None, bool, float]:
    """Hydrates missing local alert cache from Cloudflare D1 alert_cards (with 300s negative cache)."""
    cid_s = str(chat_id)
    mid_i = int(msg_id)
    cached_h = _get_cached_alert_html(cid_s, mid_i)
    cached_mk = _get_cached_alert_markup(cid_s, mid_i)
    is_ph = _is_cached_alert_photo(cid_s, mid_i)
    meta_cur = _ALERT_META_CACHE.get((cid_s, mid_i)) or {}
    entry_mc = float(meta_cur.get("entry_mcap") or 0.0)
    if cached_h and isinstance(cached_mk, dict):
        return cached_h, cached_mk, is_ph, entry_mc
    if (
        _CLOUD_BRIDGE is None
        or not _CLOUD_BRIDGE.is_enabled
        or not hasattr(_CLOUD_BRIDGE, "fetch_card")
    ):
        return cached_h, cached_mk, is_ph, entry_mc
    miss_key = (cid_s, mid_i)
    now_m = time.monotonic()
    last_miss = float(_MISSING_CARD_CACHE.get(miss_key) or 0.0)
    if last_miss > 0.0 and (now_m - last_miss) < 300.0:
        return cached_h, cached_mk, is_ph, entry_mc
    card = await _CLOUD_BRIDGE.fetch_card(client, f"{cid_s}:{mid_i}")
    if not isinstance(card, dict) or not card.get("overview_html"):
        if len(_MISSING_CARD_CACHE) > 400:
            for old_mk in list(_MISSING_CARD_CACHE.keys())[:150]:
                _MISSING_CARD_CACHE.pop(old_mk, None)
        _MISSING_CARD_CACHE[miss_key] = now_m
        return cached_h, cached_mk, is_ph, entry_mc
    _MISSING_CARD_CACHE.pop(miss_key, None)
    ov_h = str(card.get("overview_html") or "")
    mk_raw = card.get("markup_json")
    mk_obj: dict[str, Any] | None = None
    if isinstance(mk_raw, dict):
        mk_obj = mk_raw
    elif isinstance(mk_raw, str) and mk_raw:
        try:
            parsed_mk = json.loads(mk_raw)
            if isinstance(parsed_mk, dict):
                mk_obj = parsed_mk
        except Exception:
            mk_obj = None
    c_photo = bool(card.get("is_photo", is_ph))
    c_entry = float(card.get("entry_mcap") or entry_mc or 0.0)
    c_tab = str(card.get("active_tab") or "overview")
    _cache_alert_html(
        cid_s,
        mid_i,
        ov_h,
        mk_obj if mk_obj is not None else cached_mk,
        is_photo=c_photo,
        active_tab=c_tab,
        meta={"entry_mcap": c_entry, "ca": str(card.get("ca") or "")},
    )
    return ov_h, (mk_obj if mk_obj is not None else cached_mk), c_photo, c_entry


async def _evaluate_and_send_volume_breakout(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
    cand: dict[str, Any],
    initial_pair: dict[str, Any] | None = None,
) -> bool:
    """
    Validates a high-volume organic breakout candidate through 60s Hold Confirmation + full
    fail-closed firewall before posting a clean v8 card to SOLANA or EVM MULTICHAIN.
    """
    ch = str(cand.get("chain") or "").strip().lower()
    if ch == "x-layer":
        ch = "xlayer"
    ca = str(cand.get("ca") or "").strip()
    ca_l = ca.lower()
    sym_raw = str(cand.get("symbol") or "TOKEN").strip().lstrip("$")
    if not ch or not ca or ch not in ("solana", *_EVM_ALL_CHAINS):
        return False
    is_l2_vb = ch in _L2_ALPHA_CHAINS
    if stats.paused or not cfg.enable_fomo_radar or fomo_radar.is_token_muted(ca):
        return False
    if ca_l in _INFLIGHT_VOL_BREAKOUTS:
        return False
    _INFLIGHT_VOL_BREAKOUTS.add(ca_l)
    try:
        if fomo_radar.is_security_blocked(ch, ca):
            return False
        if (fomo_radar.tracked_alerts.get(ca_l) or {}).get("targets"):
            return False
        is_cc, _ = _is_recent_copycat_ticker(fomo_radar, ch, ca, sym_raw)
        if is_cc:
            return False
        branch = _topic_slot_for_chain(ch)
        if branch == "xlayer_ink" and _GROUP_UI is not None and _GROUP_UI.group_chat_id and not _GROUP_UI.topics.get("xlayer_ink"):
            l2_tid = await _GROUP_UI.ensure_topic(client, cfg.telegram_bot_token, "xlayer_ink", _topic_title_for_slot("xlayer_ink"))
            if l2_tid:
                _spawn_bg(_GROUP_UI.sync_to_github(client))
        now_ts = time.time()
        cb_res = _CIRCUIT_BREAKER.evaluate_setup(branch, "volume_breakout", ch, _LEARNING_LEDGER, now_ts=now_ts)
        if cb_res.get("shadow_only"):
            logger.info("⚡ CircuitBreaker shadow-only %s/volume_breakout: $%s", branch, sym_raw)
            _record_learning_alert(
                chain=ch, ca=ca, symbol=sym_raw, source=branch, setup="volume_breakout",
                entry_mcap=float(cand.get("mcap") or 0.0), liq_usd=float(cand.get("liq") or 0.0),
                whales=1, lead="vol_radar", shadow_only=True,
            )
            return False

        # Resolve fresh DexScreener/GeckoTerminal pair if not supplied
        best_pair = initial_pair
        pairs: list[dict[str, Any]] = [initial_pair] if isinstance(initial_pair, dict) else []
        if not isinstance(best_pair, dict):
            tdata = await fetch_dex_token_cached(client, ca, ttl_sec=10.0, timeout=7.0, max_retries=1, chain=ch)
            raw_ps = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
            if isinstance(raw_ps, list) and raw_ps:
                pairs = raw_ps
                best_pair = select_best_pair(pairs, ch, ca)
        if not isinstance(best_pair, dict):
            return False

        sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or sym_raw).strip().lstrip("$")
        if is_ignored_token(ca, sym_raw):
            return False
        mcap_val = float(best_pair.get("marketCap") or best_pair.get("fdv") or cand.get("mcap") or 0.0)
        liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or cand.get("liq") or 0.0)
        age_min = _extract_pair_age_min(best_pair, pairs)
        vb_min_mc = 35_000.0 if is_l2_vb else 50_000.0
        vb_min_liq = 15_000.0 if is_l2_vb else 25_000.0
        if mcap_val < vb_min_mc or liq_usd < vb_min_liq:
            return False
        # Survivor age floor: skip sub-15m launch rugs
        if age_min is not None and age_min < 15.0:
            return False

        # Hold Confirmation before spending heavy firewall calls / posting
        hold_60s_vb = False
        if _EARLY_HOLD_CONFIRM_SEC > 0.0:
            ok_h, fresh_bp, fresh_pairs = await _incubate_early_token(
                client, cfg, fomo_radar, stats,
                chain=ch, ca=ca, sym_raw=sym_raw,
                entry_mcap=mcap_val, entry_liq=liq_usd, min_liq=vb_min_liq,
                min_mc_ratio=0.94,
                min_buys_ratio=0.52,
            )
            if not ok_h:
                return False
            hold_60s_vb = True
            if fresh_bp is not None:
                best_pair = fresh_bp
                pairs = fresh_pairs
                mcap_val = float(best_pair.get("marketCap") or best_pair.get("fdv") or mcap_val)
                liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or liq_usd)
                age_min = _extract_pair_age_min(best_pair, pairs)
            min_m5_vb = 0.5
            if isinstance(best_pair.get("priceChange"), dict) and float((best_pair.get("priceChange") or {}).get("m5") or 0.0) < min_m5_vb:
                logger.info("🛡 Volume Breakout aborted (post-hold m5 faded): %s $%s", ch, sym_raw)
                return False

        # Rolling 1h anti-spam cap: separate bucket per topic (breakouts capped at 2/h so high-WR setups lead)
        now_w = time.time()
        if is_l2_vb:
            sent_bucket, sent_cap = _L2_VOL_RADAR_SENT_TS, 2
        elif ch == "solana":
            sent_bucket, sent_cap = _VOL_RADAR_SENT_TS, 2
        else:
            sent_bucket, sent_cap = _EVM_VOL_RADAR_SENT_TS, 2
        sent_bucket[:] = [t for t in sent_bucket if (now_w - t) < 3600.0]
        if len(sent_bucket) >= sent_cap:
            return False

        # Full fail-closed security firewall FIRST (saves GT OHLCV calls), THEN chart + Twitter in parallel
        _, _, buys_pct_vb = extract_buys_sells(best_pair, age_min)
        sec_text_vb = ""
        creator_vb = ""
        sec_ok_vb = False
        top10_vb = 0.0
        dev_pct_vb = 0.0
        bundle_pct_vb = 0.0
        links_vb = dict(extract_links({}, best_pair))
        tw_url_vb = links_vb.get("twitter", "")
        tw_ok_vb = True
        if ch == "solana":
            p_addrs = {str(p.get("pairAddress") or "").strip() for p in pairs if isinstance(p, dict) and p.get("pairAddress")}
            snap_vb = await fetch_solana_deep_snapshot(
                client, ca, p_addrs, cfg.helius_api_key, _FOMO_DIR,
                sol_shadow_wallets=(_ALPHA_HUNTER.sol_shadow_wallets if _ALPHA_HUNTER is not None else None),
            )
            if not snap_vb.get("ok"):
                return False
            bundle_vb = await detect_solana_bundles(client, ca, snap_vb, cfg.helius_api_key, best_pair.get("pairCreatedAt"), early_stop_pct=16.0)
            snap_vb["bundle"] = bundle_vb
            ok_fw, fw_r = evaluate_solana_firewall(
                snap_vb, bundle_vb, best_pair, mcap_val, liq_usd,
                alpha_hunter=_ALPHA_HUNTER, helius_api_key=cfg.helius_api_key,
                max_top10_pct=26.0, max_top1_pct=8.0, max_bundle_pct=16.0,
            )
            if not ok_fw:
                if _should_cache_security_block(fw_r):
                    fomo_radar.mark_security_blocked(ch, ca, fw_r, now_ts=now_w)
                    _VOL_RADAR_SEEN[f"{ch}:{ca_l}"] = now_w
                logger.info("🛡 Volume Breakout Solana firewall blocked $%s: %s", sym_raw, fw_r)
                return False
            if tw_url_vb:
                chart_png, tw_ok_vb = await asyncio.gather(
                    _render_live_chart_for_pair(client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct_vb, network="solana"),
                    verify_twitter_url(client, tw_url_vb),
                )
            else:
                chart_png = await _render_live_chart_for_pair(client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct_vb, network="solana")
            sec_ok_vb = True
            sec_text_vb = format_sec_compact(snap_vb)
            creator_vb = str(snap_vb.get("creator") or "")
            top10_vb = float(snap_vb.get("people_top10_pct") or 0.0)
            dev_pct_vb = float(snap_vb.get("creator_pct") or 0.0)
            bundle_pct_vb = float(bundle_vb.get("pct") or 0.0)
        else:
            ok_fw, fw_r, mc_sec_vb = await evaluate_evm_firewall(
                client, ch, ca, best_pair, age_min,
                alpha_hunter=_ALPHA_HUNTER, mcap_val=mcap_val, liq_usd=liq_usd,
            )
            if not ok_fw:
                if _should_cache_security_block(fw_r):
                    fomo_radar.mark_security_blocked(ch, ca, fw_r, now_ts=now_w)
                    _VOL_RADAR_SEEN[f"{ch}:{ca_l}"] = now_w
                logger.info("🛡 Volume Breakout EVM firewall blocked (%s) $%s: %s", ch, sym_raw, fw_r)
                return False
            if tw_url_vb:
                chart_png, tw_ok_vb = await asyncio.gather(
                    _render_live_chart_for_pair(client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct_vb, network=ch),
                    verify_twitter_url(client, tw_url_vb),
                )
            else:
                chart_png = await _render_live_chart_for_pair(client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct_vb, network=ch)
            sec_ok_vb = bool(mc_sec_vb.get("ok"))
            sec_text_vb = str(mc_sec_vb.get("sec_text") or "")
            creator_vb = str(mc_sec_vb.get("creator_address") or "")
            top10_vb = float(mc_sec_vb.get("top10_pct") or 0.0)
            dev_pct_vb = float(mc_sec_vb.get("dev_pct") or 0.0)

        t_lock = _get_token_lock(ca_l)
        async with t_lock:
            if (fomo_radar.tracked_alerts.get(ca_l) or {}).get("targets"):
                return False
            pc_vb = _PRE_CHART.evaluate(
                ch, ca_l,
                best_pair=best_pair, liq_usd=liq_usd,
                top10_pct=top10_vb, bundle_pct=bundle_pct_vb,
                is_fade_lead=False, now_ts=now_w,
            )
            eff_setup_vb = "pre_pump" if pc_vb.get("ready") else "volume_breakout"
            ch_lbl = "SOL" if ch == "solana" else ("ETH" if ch == "ethereum" else ch.upper())
            accel_v = float(cand.get("accel") or 1.4)
            v5_v = float(cand.get("vol_5m") or 0.0)
            v1_v = float(cand.get("vol_1h") or 0.0)
            bp_v = float(cand.get("buy_pct") or 0.0)
            org_v = float(cand.get("organic_score") or 0.0)
            tags = cap_header_tags(ch_lbl, [f"⚡ {accel_v:.1f}× VOL", (f"ORG {org_v:.0f}" if org_v > 0 else "")], max_extra=2)
            extra_vb_tags = tags[1:]
            extra_vb_s = f" <i>({' · '.join(extra_vb_tags)})</i>" if extra_vb_tags else ""
            sym_esc = html.escape(sym_raw)
            sub_bits = [f"<code>5m {format_usd(v5_v)}</code>", f"<code>1h {format_usd(v1_v)}</code>", f"<code>{bp_v:.0f}% B</code>"]
            if org_v > 0:
                sub_bits.append(f"<code>Org {org_v:.0f}</code>")
            sub_line_vb = " · ".join(sub_bits)
            vb_title = (
                f"⚡ <b>PRE-PUMP · ${sym_esc}</b> · <code>{ch_lbl}</code>{extra_vb_s}"
                if eff_setup_vb == "pre_pump"
                else f"🚀 <b>VOLUME BREAKOUT · ${sym_esc}</b> · <code>{ch_lbl}</code>{extra_vb_s}"
            )
            lines = [
                vb_title,
                f"↳ {sub_line_vb}",
            ]
            vb_conv_ev = evaluate_conviction_entry_badge(
                setup=eff_setup_vb,
                mcap_val=mcap_val,
                liq_usd=liq_usd,
                best_pair=best_pair,
                hold_60s_confirmed=hold_60s_vb,
                top10_pct=top10_vb,
                bundle_pct=bundle_pct_vb,
                dev_pct=dev_pct_vb,
            )
            vb_conv_line = format_conviction_entry_line(vb_conv_ev)
            if vb_conv_line:
                lines.append(vb_conv_line)
            lines.append(
                build_metrics_blockquote(mcap_val, liq_usd, age_min=age_min, entry_mcap=mcap_val, sec_text=sec_text_vb)
            )
            if tw_url_vb and not tw_ok_vb:
                links_vb.pop("twitter", None)
            soc_vb = format_socials_inline(links_vb)
            if soc_vb:
                lines.append(soc_vb)
            lines.append(f"<code>{html.escape(ca)}</code>")

            exp_label, exp_tpl = ("Solscan", "https://solscan.io/token/{ca}") if ch == "solana" else _MULTICHAIN_EXPLORERS[ch]
            dex_url = str(
                best_pair.get("url")
                or (f"https://www.geckoterminal.com/x-layer/tokens/{ca}" if ch == "xlayer" else f"https://dexscreener.com/{ch}/{ca}")
            )
            markup = build_pro_keyboard(
                cfg=cfg, token_address=ca, dex_url=dex_url, tx_url=exp_tpl.format(ca=ca),
                cur_mcap=mcap_val, entry_mcap=mcap_val, topic_slot=branch,
                handle="", tx_label=exp_label, chain=ch,
            )
            targets = await broadcast_alert(
                client, cfg, branch, "\n".join(lines), markup,
                photo_bytes=chart_png, disable_notification=False,
                meta={"entry_mcap": mcap_val, "ca": ca_l, "chain": ch},
            )
            if not targets:
                return False
            sent_bucket.append(now_w)
            _VOL_RADAR_SEEN[f"{ch}:{ca_l}"] = now_w
            stats.alerts_sent += 1
            fomo_radar.mark_token_activity(ca, is_mature=_is_mature_token(mcap_val, age_min))
            fomo_radar.register_alert_for_exit_tracking(
                token_address=ca, symbol=sym_raw, entry_mcap=mcap_val, targets=targets,
                buyer_wallet="", handle="vol_radar", pool_address=str(best_pair.get("pairAddress") or ""),
                chain=ch, creator_wallet=creator_vb, alpha_score=(78 if eff_setup_vb == "pre_pump" else 70),
                setup=eff_setup_vb, source=branch, lead="vol_radar",
                buyers_wallets_map={}, is_solo_entry=False,
                entry_liq=liq_usd,
            )
            rec_vb = fomo_radar.tracked_alerts.get(ca_l)
            if isinstance(rec_vb, dict) and sec_text_vb:
                rec_vb["sec_text"] = sec_text_vb
            fomo_radar.save_state()
            _record_learning_alert(
                chain=ch, ca=ca, symbol=sym_raw, source=branch, setup=eff_setup_vb,
                entry_mcap=mcap_val, liq_usd=liq_usd, alpha_score=(78 if eff_setup_vb == "pre_pump" else 70), whales=1,
                lead="vol_radar", msg_id=int(targets[0][1]), thread_id=targets[0][2],
            )
            _spawn_bg(_paper_try_open_meme(
                client, cfg, chain=ch, ca=ca, symbol=sym_raw, setup=eff_setup_vb,
                entry_mcap=mcap_val, liq_usd=liq_usd,
                conviction_tier=str((vb_conv_ev or {}).get("tier") or "buy_05x"),
                lead="vol_radar", whales=1,
                signal_url=_build_group_signal_url(targets[0][0], int(targets[0][1]), targets[0][2]),
            ))
            logger.info("🚀 %s (%s): $%s (MC %s, Liq %s, 5m %s, %.1fx)", eff_setup_vb.upper(), ch, sym_raw, format_usd(mcap_val), format_usd(liq_usd), format_usd(v5_v), accel_v)
            return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Volume breakout eval error (%s %s): %s", ch, ca[:10], _redact_secrets(exc))
        return False
    finally:
        _INFLIGHT_VOL_BREAKOUTS.discard(ca_l)


async def _evaluate_and_send_smart_dip_reclaim(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
    cand: dict[str, Any],
    initial_pair: dict[str, Any] | None = None,
) -> bool:
    """Autonomous SMART DIP RECLAIM ($150K-$3M, Liq>=$35K, age>=30m, -25..-45% dip + >=65% 5m flow)."""
    ch = str(cand.get("chain") or "").strip().lower()
    if ch == "x-layer":
        ch = "xlayer"
    ca = str(cand.get("ca") or "").strip()
    ca_l = ca.lower()
    sym_raw = str(cand.get("symbol") or "TOKEN").strip().lstrip("$")
    if not ch or not ca or ch not in ("solana", *_EVM_ALL_CHAINS):
        return False
    is_l2_sd = ch in _L2_ALPHA_CHAINS
    if stats.paused or not cfg.enable_fomo_radar or fomo_radar.is_token_muted(ca):
        return False
    sd_key = f"{ch}:{ca_l}"
    if sd_key in getattr(fomo_radar, "smart_dip_alerted_set", set()) or ca_l in _INFLIGHT_SMART_DIPS:
        return False
    _INFLIGHT_SMART_DIPS.add(ca_l)
    try:
        if fomo_radar.is_security_blocked(ch, ca) or (fomo_radar.tracked_alerts.get(ca_l) or {}).get("targets"):
            return False
        is_cc, _ = _is_recent_copycat_ticker(fomo_radar, ch, ca, sym_raw)
        if is_cc:
            return False
        branch = _topic_slot_for_chain(ch)
        if branch == "xlayer_ink" and _GROUP_UI is not None and _GROUP_UI.group_chat_id and not _GROUP_UI.topics.get("xlayer_ink"):
            l2_tid = await _GROUP_UI.ensure_topic(client, cfg.telegram_bot_token, "xlayer_ink", _topic_title_for_slot("xlayer_ink"))
            if l2_tid:
                _spawn_bg(_GROUP_UI.sync_to_github(client))
        best_pair = initial_pair
        pairs: list[dict[str, Any]] = [initial_pair] if isinstance(initial_pair, dict) else []
        if not isinstance(best_pair, dict):
            tdata = await fetch_dex_token_cached(client, ca, ttl_sec=10.0, timeout=7.0, max_retries=1, chain=ch)
            raw_ps = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
            if isinstance(raw_ps, list) and raw_ps:
                pairs = raw_ps
                best_pair = select_best_pair(pairs, ch, ca)
        if not isinstance(best_pair, dict):
            return False
        sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or sym_raw).strip().lstrip("$")
        if is_ignored_token(ca, sym_raw):
            return False
        mcap_val = float(best_pair.get("marketCap") or best_pair.get("fdv") or cand.get("mcap") or 0.0)
        liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or cand.get("liq") or 0.0)
        age_min = _extract_pair_age_min(best_pair, pairs)
        sd_min_mc = 60_000.0 if is_l2_sd else 100_000.0
        sd_max_mc = 5_000_000.0
        sd_min_liq = 15_000.0 if is_l2_sd else 25_000.0
        if not (sd_min_mc <= mcap_val <= sd_max_mc) or liq_usd < sd_min_liq or (age_min is not None and age_min < 30.0):
            return False

        hold_60s_sd = False
        if _EARLY_HOLD_CONFIRM_SEC > 0.0:
            ok_h, fresh_bp, fresh_pairs = await _incubate_early_token(
                client, cfg, fomo_radar, stats,
                chain=ch, ca=ca, sym_raw=sym_raw,
                entry_mcap=mcap_val, entry_liq=liq_usd, min_liq=sd_min_liq,
                min_mc_ratio=0.94, min_buys_ratio=0.52,
            )
            if not ok_h:
                return False
            hold_60s_sd = True
            if fresh_bp is not None:
                best_pair = fresh_bp
                pairs = fresh_pairs
                mcap_val = float(best_pair.get("marketCap") or best_pair.get("fdv") or mcap_val)
                liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or liq_usd)
                age_min = _extract_pair_age_min(best_pair, pairs)

        now_w = time.time()
        sd_bucket = _L2_SMART_DIP_SENT_TS if is_l2_sd else (_SMART_DIP_SENT_TS if ch == "solana" else _EVM_SMART_DIP_SENT_TS)
        sd_bucket[:] = [t for t in sd_bucket if (now_w - t) < 3600.0]
        if len(sd_bucket) >= 3:
            return False

        pool_addr = str(best_pair.get("pairAddress") or "").strip()
        cur_price = float(best_pair.get("priceUsd") or 0.0)
        candles_sd: list[list[float]] = []
        if pool_addr and cur_price > 0.0:
            candles_sd, _ = await fetch_elysium_ohlcv(
                client, pool_addr, float(age_min or 0.0), network=ch, allow_fallback=True,
                cur_mcap=mcap_val, base_token_address=ca,
            )
        sd_ev = evaluate_smart_dip_reclaim(
            best_pair, mcap_val, liq_usd, age_min,
            candles=candles_sd or None, cur_price=cur_price,
            min_dd=20.0,
            max_dd=55.0,
            chain=ch,
        )
        if sd_ev is None:
            return False

        _, _, buys_pct_sd = extract_buys_sells(best_pair, age_min)
        sec_text_sd = ""
        creator_sd = ""
        top10_sd = 0.0
        dev_pct_sd = 0.0
        bundle_pct_sd = 0.0
        links_sd = dict(extract_links({}, best_pair))
        tw_url_sd = links_sd.get("twitter", "")
        tw_ok_sd = True
        if ch == "solana":
            p_addrs = {str(p.get("pairAddress") or "").strip() for p in pairs if isinstance(p, dict) and p.get("pairAddress")}
            snap_sd = await fetch_solana_deep_snapshot(
                client, ca, p_addrs, cfg.helius_api_key, _FOMO_DIR,
                sol_shadow_wallets=(_ALPHA_HUNTER.sol_shadow_wallets if _ALPHA_HUNTER is not None else None),
            )
            if not snap_sd.get("ok"):
                return False
            bundle_sd = await detect_solana_bundles(client, ca, snap_sd, cfg.helius_api_key, best_pair.get("pairCreatedAt"), early_stop_pct=16.0)
            snap_sd["bundle"] = bundle_sd
            ok_fw, fw_r = evaluate_solana_firewall(
                snap_sd, bundle_sd, best_pair, mcap_val, liq_usd,
                alpha_hunter=_ALPHA_HUNTER, helius_api_key=cfg.helius_api_key,
                max_top10_pct=26.0, max_top1_pct=8.0, max_bundle_pct=16.0,
            )
            if not ok_fw:
                if _should_cache_security_block(fw_r):
                    fomo_radar.mark_security_blocked(ch, ca, fw_r, now_ts=now_w)
                    _VOL_RADAR_SEEN[f"{ch}:{ca_l}"] = now_w
                return False
            chart_png = await _render_live_chart_for_pair(client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct_sd, network="solana")
            sec_text_sd = format_sec_compact(snap_sd)
            creator_sd = str(snap_sd.get("creator") or "")
            top10_sd = float(snap_sd.get("people_top10_pct") or 0.0)
            dev_pct_sd = float(snap_sd.get("creator_pct") or 0.0)
            bundle_pct_sd = float(bundle_sd.get("pct") or 0.0)
        else:
            ok_fw, fw_r, mc_sec_sd = await evaluate_evm_firewall(
                client, ch, ca, best_pair, age_min, alpha_hunter=_ALPHA_HUNTER, mcap_val=mcap_val, liq_usd=liq_usd
            )
            if not ok_fw:
                if _should_cache_security_block(fw_r):
                    fomo_radar.mark_security_blocked(ch, ca, fw_r, now_ts=now_w)
                    _VOL_RADAR_SEEN[f"{ch}:{ca_l}"] = now_w
                return False
            chart_png = await _render_live_chart_for_pair(client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct_sd, network=ch)
            sec_text_sd = str(mc_sec_sd.get("sec_text") or "")
            creator_sd = str(mc_sec_sd.get("creator_address") or "")
            top10_sd = float(mc_sec_sd.get("top10_pct") or 0.0)
            dev_pct_sd = float(mc_sec_sd.get("dev_pct") or 0.0)
        if tw_url_sd:
            tw_ok_sd = await verify_twitter_url(client, tw_url_sd)

        async with _get_token_lock(ca_l):
            if (fomo_radar.tracked_alerts.get(ca_l) or {}).get("targets"):
                return False
            ch_lbl = "SOL" if ch == "solana" else ("ETH" if ch == "ethereum" else ch.upper())
            sym_esc = html.escape(sym_raw)
            sd_conv_ev = evaluate_conviction_entry_badge(
                setup="smart_dip_reclaim",
                mcap_val=mcap_val,
                liq_usd=liq_usd,
                best_pair=best_pair,
                hold_60s_confirmed=hold_60s_sd,
                top10_pct=top10_sd,
                bundle_pct=bundle_pct_sd,
                dev_pct=dev_pct_sd,
            )
            sd_conv_line = format_conviction_entry_line(sd_conv_ev)
            lines = [
                f"🟢 <b>SMART DIP RECLAIM · ${sym_esc}</b> · <code>{ch_lbl}</code> <i>(-{sd_ev['drawdown_pct']:.0f}% dip · {sd_ev['buys_pct']:.0f}% B)</i>",
                f"↳ <code>5m {format_usd(sd_ev['vol_m5'])}</code> · <code>5m {sd_ev['pc_m5']:+.0f}%</code>",
            ]
            if sd_conv_line:
                lines.append(sd_conv_line)
            lines.append(build_metrics_blockquote(mcap_val, liq_usd, age_min=age_min, entry_mcap=mcap_val, sec_text=sec_text_sd))
            if tw_url_sd and not tw_ok_sd:
                links_sd.pop("twitter", None)
            soc_sd = format_socials_inline(links_sd)
            if soc_sd:
                lines.append(soc_sd)
            lines.append(f"<code>{html.escape(ca)}</code>")
            exp_label, exp_tpl = ("Solscan", "https://solscan.io/token/{ca}") if ch == "solana" else _MULTICHAIN_EXPLORERS[ch]
            dex_url = str(
                best_pair.get("url")
                or (f"https://www.geckoterminal.com/x-layer/tokens/{ca}" if ch == "xlayer" else f"https://dexscreener.com/{ch}/{ca}")
            )
            markup = build_pro_keyboard(
                cfg=cfg, token_address=ca, dex_url=dex_url, tx_url=exp_tpl.format(ca=ca),
                cur_mcap=mcap_val, entry_mcap=mcap_val, topic_slot=branch,
                handle="", tx_label=exp_label, chain=ch,
            )
            targets = await broadcast_alert(
                client, cfg, branch, "\n".join(lines), markup,
                photo_bytes=chart_png, disable_notification=False,
                meta={"entry_mcap": mcap_val, "ca": ca_l, "chain": ch},
            )
            if not targets:
                return False
            sd_bucket.append(now_w)
            _VOL_RADAR_SEEN[f"{ch}:{ca_l}"] = now_w
            if hasattr(fomo_radar, "smart_dip_alerted_set"):
                fomo_radar.smart_dip_alerted_set.add(sd_key)
            stats.alerts_sent += 1
            fomo_radar.mark_token_activity(ca, is_mature=True)
            fomo_radar.register_alert_for_exit_tracking(
                token_address=ca, symbol=sym_raw, entry_mcap=mcap_val, targets=targets,
                buyer_wallet="", handle="dip_radar", pool_address=pool_addr,
                chain=ch, creator_wallet=creator_sd, alpha_score=74,
                setup="smart_dip_reclaim", source=branch, lead="dip_radar",
                buyers_wallets_map={}, is_solo_entry=False, entry_liq=liq_usd,
            )
            rec_sd = fomo_radar.tracked_alerts.get(ca_l)
            if isinstance(rec_sd, dict) and sec_text_sd:
                rec_sd["sec_text"] = sec_text_sd
            fomo_radar.save_state()
            _record_learning_alert(
                chain=ch, ca=ca, symbol=sym_raw, source=branch, setup="smart_dip_reclaim",
                entry_mcap=mcap_val, liq_usd=liq_usd, alpha_score=74, whales=1,
                lead="dip_radar", msg_id=int(targets[0][1]), thread_id=targets[0][2],
            )
            _spawn_bg(_paper_try_open_meme(
                client, cfg, chain=ch, ca=ca, symbol=sym_raw, setup="smart_dip_reclaim",
                entry_mcap=mcap_val, liq_usd=liq_usd,
                conviction_tier=str((sd_conv_ev or {}).get("tier") or "buy_05x"),
                lead="dip_radar", whales=1,
                signal_url=_build_group_signal_url(targets[0][0], int(targets[0][1]), targets[0][2]),
            ))
            logger.info("🟢 SMART DIP RECLAIM (%s): $%s (-%.0f%% dip, MC %s, Liq %s)", ch, sym_raw, sd_ev["drawdown_pct"], format_usd(mcap_val), format_usd(liq_usd))
            return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Smart dip reclaim error (%s %s): %s", ch, ca[:10], _redact_secrets(exc))
        return False
    finally:
        _INFLIGHT_SMART_DIPS.discard(ca_l)


async def process_volume_breakout_radar(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
) -> None:
    """
    60s autonomous high-volume organic runner scanner ($0):
    - Solana: Jupiter Tokens API v2 (toporganicscore/5m + toptrending/5m).
    - EVM: staggered 1 chain/tick (bsc -> base -> ethereum) GeckoTerminal trending_pools (5m).
    """
    global _LAST_VOL_RADAR_MONO, _VOL_RADAR_SOL_IDX, _VOL_RADAR_EVM_IDX, _VOL_RADAR_L2_IDX
    if stats.paused or not cfg.enable_fomo_radar:
        return
    now_m = time.monotonic()
    if _LAST_VOL_RADAR_MONO > 0.0 and (now_m - _LAST_VOL_RADAR_MONO) < 60.0:
        return
    _LAST_VOL_RADAR_MONO = now_m

    now_w = time.time()
    for sk in [k for k, ts in _VOL_RADAR_SEEN.items() if (now_w - ts) > 6 * 3600.0]:
        _VOL_RADAR_SEEN.pop(sk, None)
    _VOL_RADAR_SENT_TS[:] = [t for t in _VOL_RADAR_SENT_TS if (now_w - t) < 3600.0]
    _EVM_VOL_RADAR_SENT_TS[:] = [t for t in _EVM_VOL_RADAR_SENT_TS if (now_w - t) < 3600.0]
    _L2_VOL_RADAR_SENT_TS[:] = [t for t in _L2_VOL_RADAR_SENT_TS if (now_w - t) < 3600.0]
    _SMART_DIP_SENT_TS[:] = [t for t in _SMART_DIP_SENT_TS if (now_w - t) < 3600.0]
    _EVM_SMART_DIP_SENT_TS[:] = [t for t in _EVM_SMART_DIP_SENT_TS if (now_w - t) < 3600.0]
    _L2_SMART_DIP_SENT_TS[:] = [t for t in _L2_SMART_DIP_SENT_TS if (now_w - t) < 3600.0]
    sol_vol_open = len(_VOL_RADAR_SENT_TS) < 2
    evm_vol_open = len(_EVM_VOL_RADAR_SENT_TS) < 2
    l2_vol_open = len(_L2_VOL_RADAR_SENT_TS) < 2
    sol_dip_open = len(_SMART_DIP_SENT_TS) < 3
    evm_dip_open = len(_EVM_SMART_DIP_SENT_TS) < 3
    l2_dip_open = len(_L2_SMART_DIP_SENT_TS) < 3
    if not (sol_vol_open or evm_vol_open or l2_vol_open or sol_dip_open or evm_dip_open or l2_dip_open):
        return

    from web_intel import gt_rate_limit_wait

    sol_cands: list[tuple[float, dict[str, Any], dict[str, Any] | None]] = []
    evm_cands: list[tuple[float, dict[str, Any], dict[str, Any] | None]] = []
    sol_dip_cands: list[tuple[float, dict[str, Any], dict[str, Any] | None]] = []
    evm_dip_cands: list[tuple[float, dict[str, Any], dict[str, Any] | None]] = []
    l2_cands_all: list[tuple[float, dict[str, Any], dict[str, Any] | None]] = []
    l2_dip_cands_all: list[tuple[float, dict[str, Any], dict[str, Any] | None]] = []

    # 1. Solana leg via Jupiter v2 organic/trending (alternates 1h organic feed on odd ticks for dip reclaim & pre_chart)
    if (sol_vol_open or sol_dip_open) and "solana" in cfg.chains:
        sol_slot = _VOL_RADAR_SOL_IDX
        _VOL_RADAR_SOL_IDX += 1
        jup_org_url = (
            "https://lite-api.jup.ag/tokens/v2/toporganicscore/1h?limit=50"
            if (sol_slot % 2 == 1)
            else "https://lite-api.jup.ag/tokens/v2/toporganicscore/5m?limit=50"
        )
        r_org, r_tr = await asyncio.gather(
            request_json_safe(client, "GET", jup_org_url, timeout=5.0, max_retries=0),
            request_json_safe(client, "GET", "https://lite-api.jup.ag/tokens/v2/toptrending/5m?limit=50", timeout=5.0, max_retries=0),
            return_exceptions=True,
        )
        seen_sol_id: set[str] = set()
        for arr in (r_org, r_tr):
            if not isinstance(arr, list):
                continue
            for tok in arr:
                if not isinstance(tok, dict):
                    continue
                tid = str(tok.get("id") or "").strip()
                if not tid or tid in seen_sol_id:
                    continue
                seen_sol_id.add(tid)
                t_org_s = float(tok.get("organicScore") or 0.0)
                t_liq_s = float(tok.get("liquidity") or 0.0)
                t_s5 = tok.get("stats5m") if isinstance(tok.get("stats5m"), dict) else {}
                t_v5 = float(t_s5.get("buyVolume") or 0.0) + float(t_s5.get("sellVolume") or 0.0)
                if t_org_s >= 50.0 and t_liq_s >= 20_000.0:
                    if t_v5 >= max(5_000.0, t_liq_s * 0.12):
                        _PRE_CHART.record_event("solana", tid.lower(), "vol_ignition", "Vol Ignition", ts=now_w)
                    elif int(t_s5.get("numOrganicBuyers") or 0) >= 8:
                        _PRE_CHART.record_event("solana", tid.lower(), "holder_surge", "Breadth", ts=now_w)
                c_sol = evaluate_jupiter_volume_candidate(tok)
                if not c_sol:
                    if sol_dip_open:
                        sd_sol = evaluate_jupiter_dip_reclaim_candidate(tok)
                        if sd_sol:
                            sk_sd = f"solana:{tid.lower()}"
                            if sk_sd not in _VOL_RADAR_SEEN and sk_sd not in getattr(fomo_radar, "smart_dip_alerted_set", set()) and tid.lower() not in fomo_radar.tracked_alerts and not fomo_radar.is_security_blocked("solana", tid):
                                sol_dip_cands.append((sd_sol["organic_score"] * sd_sol["buy_pct"], sd_sol, None))
                    continue
                if not sol_vol_open:
                    continue
                sk = f"solana:{tid.lower()}"
                if sk in _VOL_RADAR_SEEN or tid.lower() in fomo_radar.tracked_alerts or fomo_radar.is_security_blocked("solana", tid):
                    continue
                score = c_sol["organic_score"] * (c_sol["vol_5m"] / max(c_sol["liq"], 1.0)) * c_sol["accel"]
                sol_cands.append((score, c_sol, None))

    # 2. Core EVM leg (1 chain per 60s tick, alternating 5m/1h trending_pools)
    evm_active = [c for c in ("bsc", "base", "ethereum") if c in cfg.chains]
    if (evm_vol_open or evm_dip_open) and evm_active:
        evm_slot = _VOL_RADAR_EVM_IDX
        _VOL_RADAR_EVM_IDX += 1
        evm_ch = evm_active[evm_slot % len(evm_active)]
        evm_dur = "5m" if ((evm_slot // max(1, len(evm_active))) % 2 == 0) else "1h"
        gt_net = "eth" if evm_ch == "ethereum" else evm_ch
        await gt_rate_limit_wait(1.6)
        gt_data = await request_json_safe(
            client,
            "GET",
            f"https://api.geckoterminal.com/api/v2/networks/{gt_net}/trending_pools?page=1&duration={evm_dur}",
            timeout=5.0,
            max_retries=0,
        )
        raw_pools = (gt_data or {}).get("data") if isinstance(gt_data, dict) else None
        evm_addrs: list[str] = []
        if isinstance(raw_pools, list):
            for item in raw_pools:
                if not isinstance(item, dict):
                    continue
                attrs = item.get("attributes") or {}
                fdv = float(attrs.get("fdv_usd") or 0.0)
                liq_gt = float(attrs.get("reserve_in_usd") or 0.0)
                if not (35_000.0 <= fdv <= 5_500_000.0) or liq_gt < 15_000.0:
                    continue
                rel_id = str((((item.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id") or "")
                addr = rel_id.split("_", 1)[1].strip().lower() if "_" in rel_id else ""
                if addr.startswith("0x") and len(addr) == 42 and addr not in evm_addrs:
                    sk = f"{evm_ch}:{addr}"
                    if sk not in _VOL_RADAR_SEEN and addr not in fomo_radar.tracked_alerts and not fomo_radar.is_security_blocked(evm_ch, addr):
                        evm_addrs.append(addr)
                if len(evm_addrs) >= 8:
                    break
        if evm_addrs:
            ds_res = await asyncio.gather(
                *(fetch_dex_token_cached(client, a, ttl_sec=10.0, timeout=6.0, max_retries=0, chain=evm_ch) for a in evm_addrs),
                return_exceptions=True,
            )
            for addr, td in zip(evm_addrs, ds_res):
                ps = (td or {}).get("pairs") if isinstance(td, dict) else None
                if not isinstance(ps, list) or not ps:
                    continue
                bp = select_best_pair(ps, evm_ch, addr)
                if not bp:
                    continue
                liq_e_pre = float((bp.get("liquidity") or {}).get("usd") or 0.0)
                if liq_e_pre >= 15_000.0 and detect_pre_chart_vol_ignition(bp, liq_e_pre):
                    _PRE_CHART.record_event(evm_ch, addr, "vol_ignition", "Vol Ignition", ts=now_w)
                c_evm = evaluate_evm_volume_candidate(evm_ch, addr, bp)
                if not c_evm:
                    sk_sd = f"{evm_ch}:{addr}"
                    if evm_dip_open and sk_sd not in getattr(fomo_radar, "smart_dip_alerted_set", set()):
                        mc_e = float(bp.get("marketCap") or bp.get("fdv") or 0.0)
                        liq_e = float((bp.get("liquidity") or {}).get("usd") or 0.0)
                        age_e = _extract_pair_age_min(bp, ps)
                        sd_e = evaluate_smart_dip_reclaim(bp, mc_e, liq_e, age_e, chain=evm_ch)
                        if sd_e is not None:
                            evm_dip_cands.append((sd_e["buys_pct"] * sd_e["vol_m5"], {"chain": evm_ch, "ca": addr, "symbol": str((bp.get("baseToken") or {}).get("symbol") or "TOKEN"), "mcap": mc_e, "liq": liq_e}, bp))
                    continue
                if evm_vol_open:
                    score = 65.0 * (c_evm["vol_5m"] / max(c_evm["liq"], 1.0)) * c_evm["accel"]
                    evm_cands.append((score, c_evm, bp))

    # 3. Dedicated L2 leg (X Layer · Ink): 1 GT call/60s, 5m on 2 of every 3 cycles
    l2_active = [c for c in ("xlayer", "ink") if c in cfg.chains]
    if (l2_vol_open or l2_dip_open) and l2_active:
        l2_slot = _VOL_RADAR_L2_IDX
        _VOL_RADAR_L2_IDX += 1
        l2_ch = l2_active[l2_slot % len(l2_active)]
        l2_dur = "5m" if ((l2_slot // max(1, len(l2_active))) % 3 != 2) else "1h"
        gt_l2 = GECKO_NETWORK_SLUGS.get(l2_ch, l2_ch)
        await gt_rate_limit_wait(1.6)
        gt_l2_data = await request_json_safe(
            client,
            "GET",
            f"https://api.geckoterminal.com/api/v2/networks/{gt_l2}/trending_pools?page=1&duration={l2_dur}",
            timeout=5.0,
            max_retries=0,
        )
        raw_l2_pools = (gt_l2_data or {}).get("data") if isinstance(gt_l2_data, dict) else None
        if isinstance(raw_l2_pools, list):
            if l2_ch == "xlayer":
                # Zero DexScreener calls: synthesize DexScreener-compatible pairs directly from GT
                for item in raw_l2_pools:
                    bp_xl = geckoterminal_pool_to_dex_pair(item, "xlayer")
                    if not bp_xl:
                        continue
                    addr_xl = str((bp_xl.get("baseToken") or {}).get("address") or "").strip().lower()
                    sym_xl = str((bp_xl.get("baseToken") or {}).get("symbol") or "").strip()
                    if not (addr_xl.startswith("0x") and len(addr_xl) == 42) or is_ignored_token(addr_xl, sym_xl):
                        continue
                    sk_xl = f"xlayer:{addr_xl}"
                    if sk_xl in _VOL_RADAR_SEEN or addr_xl in fomo_radar.tracked_alerts or fomo_radar.is_security_blocked("xlayer", addr_xl):
                        continue
                    liq_xl_pre = float((bp_xl.get("liquidity") or {}).get("usd") or 0.0)
                    if liq_xl_pre >= 15_000.0 and detect_pre_chart_vol_ignition(bp_xl, liq_xl_pre):
                        _PRE_CHART.record_event("xlayer", addr_xl, "vol_ignition", "Vol Ignition", ts=now_w)
                    c_xl = evaluate_evm_volume_candidate("xlayer", addr_xl, bp_xl)
                    if c_xl and l2_vol_open:
                        sc_xl = 65.0 * (c_xl["vol_5m"] / max(c_xl["liq"], 1.0)) * c_xl["accel"]
                        l2_cands_all.append((sc_xl, c_xl, bp_xl))
                    elif l2_dip_open and sk_xl not in getattr(fomo_radar, "smart_dip_alerted_set", set()):
                        mc_xl = float(bp_xl.get("marketCap") or bp_xl.get("fdv") or 0.0)
                        liq_xl = float((bp_xl.get("liquidity") or {}).get("usd") or 0.0)
                        age_xl = _extract_pair_age_min(bp_xl, [bp_xl])
                        if 60_000.0 <= mc_xl <= 5_000_000.0 and liq_xl >= 15_000.0:
                            sd_xl = evaluate_smart_dip_reclaim(bp_xl, mc_xl, liq_xl, age_xl, chain="xlayer")
                            if sd_xl is not None:
                                l2_dip_cands_all.append((sd_xl["buys_pct"] * sd_xl["vol_m5"], {"chain": "xlayer", "ca": addr_xl, "symbol": sym_xl or "TOKEN", "mcap": mc_xl, "liq": liq_xl}, bp_xl))
            else:
                ink_addrs: list[str] = []
                for item in raw_l2_pools:
                    if not isinstance(item, dict):
                        continue
                    attrs = item.get("attributes") or {}
                    fdv = float(attrs.get("market_cap_usd") or attrs.get("fdv_usd") or 0.0)
                    liq_gt = float(attrs.get("reserve_in_usd") or 0.0)
                    if not (35_000.0 <= fdv <= 8_000_000.0) or liq_gt < 15_000.0:
                        continue
                    rel_id = str((((item.get("relationships") or {}).get("base_token") or {}).get("data") or {}).get("id") or "")
                    addr = rel_id.split("_", 1)[1].strip().lower() if "_" in rel_id else ""
                    if addr.startswith("0x") and len(addr) == 42 and addr not in ink_addrs:
                        sk = f"ink:{addr}"
                        if sk not in _VOL_RADAR_SEEN and addr not in fomo_radar.tracked_alerts and not fomo_radar.is_security_blocked("ink", addr):
                            ink_addrs.append(addr)
                    if len(ink_addrs) >= 8:
                        break
                if ink_addrs:
                    ds_ink_res = await asyncio.gather(
                        *(fetch_dex_token_cached(client, a, ttl_sec=10.0, timeout=6.0, max_retries=0, chain="ink") for a in ink_addrs),
                        return_exceptions=True,
                    )
                    for addr, td in zip(ink_addrs, ds_ink_res):
                        ps = (td or {}).get("pairs") if isinstance(td, dict) else None
                        if not isinstance(ps, list) or not ps:
                            continue
                        bp = select_best_pair(ps, "ink", addr)
                        if not bp:
                            continue
                        liq_ink_pre = float((bp.get("liquidity") or {}).get("usd") or 0.0)
                        if liq_ink_pre >= 15_000.0 and detect_pre_chart_vol_ignition(bp, liq_ink_pre):
                            _PRE_CHART.record_event("ink", addr, "vol_ignition", "Vol Ignition", ts=now_w)
                        c_ink = evaluate_evm_volume_candidate("ink", addr, bp)
                        if c_ink and l2_vol_open:
                            sc_ink = 65.0 * (c_ink["vol_5m"] / max(c_ink["liq"], 1.0)) * c_ink["accel"]
                            l2_cands_all.append((sc_ink, c_ink, bp))
                        elif l2_dip_open and f"ink:{addr}" not in getattr(fomo_radar, "smart_dip_alerted_set", set()):
                            mc_i = float(bp.get("marketCap") or bp.get("fdv") or 0.0)
                            liq_i = float((bp.get("liquidity") or {}).get("usd") or 0.0)
                            age_i = _extract_pair_age_min(bp, ps)
                            if 60_000.0 <= mc_i <= 5_000_000.0 and liq_i >= 15_000.0:
                                sd_i = evaluate_smart_dip_reclaim(bp, mc_i, liq_i, age_i, chain="ink")
                                if sd_i is not None:
                                    l2_dip_cands_all.append((sd_i["buys_pct"] * sd_i["vol_m5"], {"chain": "ink", "ca": addr, "symbol": str((bp.get("baseToken") or {}).get("symbol") or "TOKEN"), "mcap": mc_i, "liq": liq_i}, bp))

    # Short 12m retry TTL on dispatch (full 6h TTL stamped only on alert sent or hard firewall block)
    retry_stamp = now_w - (6 * 3600.0 - 720.0)
    for bucket_c in (sol_cands, evm_cands, l2_cands_all):
        if not bucket_c:
            continue
        for _sc_v, cand_v, _bp_v in bucket_c:
            _PRE_CHART.record_event(cand_v["chain"], cand_v["ca"].lower(), "vol_ignition", "Vol Ignition", ts=now_w)
        bucket_c.sort(key=lambda x: x[0], reverse=True)
        for _sc, cand, bp_opt in bucket_c[:2]:
            sk = f"{cand['chain']}:{cand['ca'].lower()}"
            _VOL_RADAR_SEEN[sk] = retry_stamp
            _spawn_bg(_evaluate_and_send_volume_breakout(client, cfg, fomo_radar, stats, cand, initial_pair=bp_opt))

    for dip_bucket_c, dip_open in ((sol_dip_cands, sol_dip_open), (evm_dip_cands, evm_dip_open), (l2_dip_cands_all, l2_dip_open)):
        if dip_bucket_c and dip_open:
            dip_bucket_c.sort(key=lambda x: x[0], reverse=True)
            _sc_d, cand_d, bp_d = dip_bucket_c[0]
            _VOL_RADAR_SEEN[f"{cand_d['chain']}:{cand_d['ca'].lower()}"] = retry_stamp
            _spawn_bg(_evaluate_and_send_smart_dip_reclaim(client, cfg, fomo_radar, stats, cand_d, initial_pair=bp_d))


async def _handle_edge_refresh_card(
    client: httpx.AsyncClient,
    cfg: Config,
    payload: dict[str, Any],
) -> None:
    """Фоново обновляет PNG-график и <blockquote> карточки после мгновенного Edge-клика ref:."""
    try:
        hint_chain = str(payload.get("chain") or "").strip().lower()
        if hint_chain == "x-layer":
            hint_chain = "xlayer"
        chain_id, raw_ca, ca_key = _resolve_token_chain_and_raw(str(payload.get("ca") or ""))
        if hint_chain and hint_chain in ("solana", *_EVM_ALL_CHAINS):
            chain_id = hint_chain
        chat_id = str(payload.get("chat_id") or "")
        msg_id = int(payload.get("msg_id") or 0)
        if not ca_key or not chat_id or not msg_id or not _is_valid_token_address(raw_ca):
            return
        if chain_id == "xlayer":
            xl_ps = await fetch_geckoterminal_token_pairs(client, "xlayer", [raw_ca], ttl_sec=5.0, timeout=6.0)
            tdata = {"pairs": xl_ps}
            jup_map = {}
        elif chain_id == "solana":
            ds_coro = request_json_safe(client, "GET", DEX_TOKENS_URL.format(address=raw_ca), timeout=6.0, max_retries=1)
            tdata, jup_map = await asyncio.gather(
                ds_coro,
                fetch_jupiter_v3_prices(client, [raw_ca], timeout=1.8),
            )
        else:
            tdata = await fetch_dex_token_cached(client, raw_ca, ttl_sec=5.0, timeout=6.0, max_retries=1, chain=chain_id)
            jup_map = {}
        pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
        bp = select_best_pair(pairs, chain_id, raw_ca) if isinstance(pairs, list) and pairs else None
        if not bp:
            return
        if chain_id == "solana" and jup_map:
            bp = apply_jupiter_price_overlay(bp, jup_map.get(raw_ca.lower()))
        put_cached_live_pair(chain_id, raw_ca, bp)

        cur_mc = float(bp.get("marketCap") or bp.get("fdv") or 0.0)
        liq_usd = float((bp.get("liquidity") or {}).get("usd") or 0.0)
        created_ms = bp.get("pairCreatedAt")
        age_min = max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0) if created_ms else None
        _, _, buys_pct = extract_buys_sells(bp, age_min)

        rec = _FOMO_RADAR.tracked_alerts.get(ca_key) if _FOMO_RADAR is not None else None
        co_rec = (
            (_CALLOUTS.active_callouts or {}).get((chain_id, ca_key))
            if _CALLOUTS is not None and isinstance(getattr(_CALLOUTS, "active_callouts", None), dict)
            else None
        )
        sec_text = str((rec or {}).get("sec_text") or "")
        saved_pool = str((rec or {}).get("pool_address") or "")
        is_quote_card = bool((co_rec or {}).get("used_quote_card"))

        cached_h, cached_mk, c_is_photo, d1_entry_mc = await _hydrate_alert_cache_from_edge(client, chat_id, msg_id)
        entry_mc = float(
            payload.get("entry_mcap")
            or (rec or {}).get("entry_mcap")
            or (co_rec or {}).get("entry_mcap")
            or d1_entry_mc
            or 0.0
        )
        if not cached_h or "<blockquote>" not in cached_h:
            return

        fresh_png: bytes | None = None
        if c_is_photo and not is_quote_card:
            fresh_png = await _render_live_chart_for_pair(
                client, bp, age_min, entry_mcap=entry_mc, buys_pct=buys_pct, fallback_pool=saved_pool, network=chain_id,
                whale_entry_ts=float((rec or {}).get("whale_entry_ts") or 0.0),
                whale_entry_mcap=float((rec or {}).get("whale_entry_mcap") or 0.0),
            )
        async with _get_msg_lock(chat_id, msg_id):
            upd_h = patch_metrics_blockquote_live(
                cached_h, cur_mc, liq_usd, entry_mcap=entry_mc, age_min=age_min, sec_text=sec_text
            )
            new_mc_btn = build_live_mc_button(raw_ca, cur_mc, entry_mc)
            upd_mk = _patch_keyboard_action_row(cached_mk, raw_ca, new_mc_btn=new_mc_btn, tab="overview") if cached_mk else None
            await edit_alert_smart(
                client,
                cfg,
                chat_id,
                msg_id,
                upd_h,
                upd_mk,
                photo_bytes=fresh_png,
                force_is_photo=c_is_photo,
                update_canonical=True,
                active_tab="overview",
            )
            if isinstance(rec, dict):
                rec["last_btn_mcap"] = cur_mc
                rec["last_ui_edit_ts"] = time.time()
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                _spawn_bg(
                    _CLOUD_BRIDGE.push_sync(
                        client,
                        cards=[
                            {
                                "card_key": f"{chat_id}:{msg_id}",
                                "ca": ca_key,
                                "chat_id": chat_id,
                                "msg_id": msg_id,
                                "is_photo": c_is_photo,
                                "entry_mcap": entry_mc,
                                "overview_html": upd_h,
                                "markup": upd_mk or cached_mk,
                                "active_tab": "overview",
                            }
                        ],
                    )
                )
    except Exception as exc:
        logger.debug("Ошибка фонового обновления карточки с Edge: %s", _redact_secrets(exc))


async def _reprice_shadow_learning_ledger(
    client: httpx.AsyncClient,
    fomo_radar: ElysiumFomoRadar,
    *,
    min_interval_sec: float = 300.0,
) -> int:
    """Silently reprices up to 25 newest <72h shadow_only ledger entries so Circuit Breaker can auto-recover."""
    global _LAST_SHADOW_REPRICE_MONO
    now_m = time.monotonic()
    if _LAST_SHADOW_REPRICE_MONO > 0.0 and (now_m - _LAST_SHADOW_REPRICE_MONO) < min_interval_sec:
        return 0
    _LAST_SHADOW_REPRICE_MONO = now_m
    _reconcile_learning_ledger_outcomes(now_ts=time.time())

    now_ts = time.time()
    tracked_keys = getattr(fomo_radar, "tracked_alerts", None) or {}
    active_co_keys = {
        str(k_ca).strip().lower()
        for (_k_ch, k_ca) in (getattr(_CALLOUTS, "active_callouts", None) or {}).keys()
    } if _CALLOUTS is not None else set()
    shadow_rows: list[tuple[float, str, dict[str, Any]]] = []
    for rec in _LEARNING_LEDGER.values():
        if not isinstance(rec, dict):
            continue
        ca_raw = str(rec.get("ca") or "").strip()
        ca_l = ca_raw.lower()
        if not ca_l:
            continue
        em = float(rec.get("entry_mcap") or 0.0)
        ts_val = float(rec.get("ts") or 0.0)
        age_s = now_ts - ts_val
        if em <= 0.0 or age_s < 0.0 or age_s > 72 * 3600.0:
            continue
        is_shadow = bool(rec.get("shadow_only")) and (ca_l not in tracked_keys)
        is_dead_rug = (str(rec.get("outcome") or "") == "rug") and (0.0 < float(rec.get("liq_usd") or 0.0) < 1_000.0)
        is_orphan = (
            ca_l not in tracked_keys
            and ca_l not in active_co_keys
            and not is_dead_rug
            and (now_ts - float(rec.get("updated_ts") or 0.0)) >= 300.0
        )
        if not (is_shadow or is_orphan):
            continue
        shadow_rows.append((ts_val, ca_l, rec))
    if not shadow_rows:
        return 0

    shadow_rows.sort(key=lambda item: item[0], reverse=True)
    candidates = [(ca_l, rec) for _ts, ca_l, rec in shadow_rows[:25]]
    xl_cands = [(ca_l, rec) for ca_l, rec in candidates if str(rec.get("chain") or "").lower() in ("xlayer", "x-layer")]
    ds_cands = [(ca_l, rec) for ca_l, rec in candidates if str(rec.get("chain") or "").lower() not in ("xlayer", "x-layer")]
    chunks = [ds_cands[i : i + 5] for i in range(0, len(ds_cands), 5)]
    dex_sem = asyncio.Semaphore(4)

    async def _fetch_chunk_pairs(chunk: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        addrs_csv = ",".join(str(rec.get("ca") or ca_l) for ca_l, rec in chunk)
        async with dex_sem:
            tdata = await request_json_safe(
                client, "GET", DEX_TOKENS_URL.format(address=addrs_csv), timeout=10.0, max_retries=1
            )
        pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
        return pairs if isinstance(pairs, list) else []

    xl_pairs_all: list[dict[str, Any]] = []
    if xl_cands:
        xl_pairs_all = await fetch_geckoterminal_token_pairs(
            client, "xlayer", [str(rec.get("ca") or ca_l) for ca_l, rec in xl_cands], ttl_sec=15.0, timeout=10.0
        )
    chunk_results = await asyncio.gather(*(_fetch_chunk_pairs(ch) for ch in chunks), return_exceptions=True) if chunks else []
    if xl_cands:
        chunks.append(xl_cands)
        chunk_results = list(chunk_results) + [xl_pairs_all]

    updated = 0
    single_fallback_budget = 5
    for chunk, raw_pairs in zip(chunks, chunk_results):
        pairs = raw_pairs if isinstance(raw_pairs, list) else []
        for ca_l, rec in chunk:
            chain_id = str(rec.get("chain") or "elysium").strip().lower()
            raw_ca = str(rec.get("ca") or ca_l).strip()
            best_pair = select_best_pair(pairs, chain_id, raw_ca) if pairs else None
            if not best_pair and (len(chunk) > 1 or not pairs) and single_fallback_budget > 0:
                single_fallback_budget -= 1
                fb_data = await fetch_dex_token_cached(
                    client, raw_ca, ttl_sec=15.0, timeout=7.0, max_retries=0, chain=chain_id
                )
                fb_pairs = (fb_data or {}).get("pairs") if isinstance(fb_data, dict) else None
                if isinstance(fb_pairs, list) and fb_pairs:
                    best_pair = select_best_pair(fb_pairs, chain_id, raw_ca)
            if not best_pair or is_one_sided_dex_pair(best_pair):
                continue
            if str((best_pair.get("baseToken") or {}).get("address") or "").lower() != ca_l:
                continue
            liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
            cur_mcap = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
            if cur_mcap <= 0.0 or not is_sane_mcap_for_liq(cur_mcap, liq_usd):
                continue
            _update_learning_outcome(
                chain_id,
                raw_ca,
                cur_mcap,
                peak_mcap=cur_mcap,
                liq_usd=liq_usd,
                source=str(rec.get("source") or ""),
            )
            updated += 1
    return updated


async def process_fomo_radar_milestones(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
) -> None:
    """Тир-цикл ~15с: параллельный батч-опрос DexScreener + Jupiter v3 overlay, атомарный sync <blockquote> + кнопки MC."""
    global _LAST_MILESTONE_CHECK_MONO
    if stats.paused or not cfg.enable_fomo_radar:
        return

    now = time.monotonic()
    force_all = _LAST_MILESTONE_CHECK_MONO == 0.0
    if not force_all and (now - _LAST_MILESTONE_CHECK_MONO) < 15.0:
        return
    _LAST_MILESTONE_CHECK_MONO = now

    now_wall = time.time()
    all_candidates: list[tuple[str, dict[str, Any]]] = [
        (ca, rec)
        for ca, rec in fomo_radar.tracked_alerts.items()
        if not fomo_radar.is_token_muted(ca)
        and float(rec.get("entry_mcap") or 0.0) >= 10_000.0
        and bool(rec.get("targets"))
    ]
    if not all_candidates:
        await process_user_position_guards(client, cfg, {})
        await _reprice_shadow_learning_ledger(client, fomo_radar)
        return

    def _poll_interval_for_age(age_m: float) -> float:
        if age_m <= 15.0:
            return 15.0
        if age_m <= 60.0:
            return 30.0
        if age_m <= 360.0:
            return 90.0
        return 300.0

    due_candidates: list[tuple[str, dict[str, Any]]] = []
    cached_pairs: dict[str, dict[str, Any]] = {}
    to_fetch: list[tuple[str, dict[str, Any]]] = []
    for ca, rec in all_candidates:
        age_m = max(0.0, (now_wall - float(rec.get("alerted_at_ts") or now_wall)) / 60.0)
        last_poll_m = float(rec.get("_last_poll_mono") or 0.0)
        if not force_all and last_poll_m > 0.0 and (now - last_poll_m) < _poll_interval_for_age(age_m):
            continue
        due_candidates.append((ca, rec))
        ch_id = str(rec.get("chain") or "elysium").lower()
        raw_ca_c = str(rec.get("raw_address") or ca)
        hit_bp = None if force_all else get_cached_live_pair(ch_id, raw_ca_c, max_age_sec=10.0)
        if hit_bp is not None:
            cached_pairs[ca] = hit_bp
        else:
            to_fetch.append((ca, rec))

    if not due_candidates:
        await process_user_position_guards(client, cfg, {})
        await _reprice_shadow_learning_ledger(client, fomo_radar)
        return

    xl_to_fetch = [
        (ca, rec) for ca, rec in to_fetch
        if str(rec.get("chain") or "").lower() in ("xlayer", "x-layer")
    ]
    ds_to_fetch = [
        (ca, rec) for ca, rec in to_fetch
        if str(rec.get("chain") or "").lower() not in ("xlayer", "x-layer")
    ]
    chunks = [ds_to_fetch[i : i + 5] for i in range(0, len(ds_to_fetch), 5)]
    dex_sem = asyncio.Semaphore(6)
    sol_fetch_mints = [
        str(rec.get("raw_address") or ca)
        for ca, rec in ds_to_fetch
        if str(rec.get("chain") or "").lower() == "solana"
    ]

    async def _fetch_chunk_pairs(chunk: list[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
        addrs_csv = ",".join(str(rec.get("raw_address") or ca) for ca, rec in chunk)
        async with dex_sem:
            tdata = await request_json_safe(
                client, "GET", DEX_TOKENS_URL.format(address=addrs_csv), timeout=8.0, max_retries=1
            )
        pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
        return pairs if isinstance(pairs, list) else []

    if chunks:
        if sol_fetch_mints and client is not None:
            chunk_results, jup_prices = await asyncio.gather(
                asyncio.gather(*(_fetch_chunk_pairs(ch) for ch in chunks), return_exceptions=True),
                fetch_jupiter_v3_prices(client, sol_fetch_mints, timeout=2.2),
            )
        else:
            chunk_results = await asyncio.gather(*(_fetch_chunk_pairs(ch) for ch in chunks), return_exceptions=True)
            jup_prices = {}
    else:
        chunk_results = []
        jup_prices = {}

    if xl_to_fetch:
        xl_pairs_ms = await fetch_geckoterminal_token_pairs(
            client, "xlayer", [str(rec.get("raw_address") or ca) for ca, rec in xl_to_fetch], ttl_sec=15.0, timeout=8.0
        )
        chunks.append(xl_to_fetch)
        chunk_results = list(chunk_results) + [xl_pairs_ms]

    resolved_pairs: dict[str, dict[str, Any]] = dict(cached_pairs)
    single_fallback_budget = 12
    for chunk, raw_pairs in zip(chunks, chunk_results):
        pairs = raw_pairs if isinstance(raw_pairs, list) else []
        for ca, rec in chunk:
            chain_id = str(rec.get("chain") or "elysium").lower()
            raw_ca = str(rec.get("raw_address") or ca)
            best_pair = select_best_pair(pairs, chain_id, raw_ca) if pairs else None
            if not best_pair and (len(chunk) > 1 or not pairs) and single_fallback_budget > 0:
                single_fallback_budget -= 1
                fb_data = await fetch_dex_token_cached(
                    client, raw_ca, ttl_sec=15.0, timeout=7.0, max_retries=0, chain=chain_id
                )
                fb_pairs = (fb_data or {}).get("pairs") if isinstance(fb_data, dict) else None
                if isinstance(fb_pairs, list) and fb_pairs:
                    best_pair = select_best_pair(fb_pairs, chain_id, raw_ca)
            if not best_pair:
                continue
            if chain_id == "solana" and jup_prices:
                best_pair = apply_jupiter_price_overlay(best_pair, jup_prices.get(raw_ca.lower()))
            put_cached_live_pair(chain_id, raw_ca, best_pair)
            resolved_pairs[ca] = best_pair

    state_dirty = False
    ui_edit_jobs: list[tuple[bool, float, dict[str, Any]]] = []
    synced_cards: list[dict[str, Any]] = []
    now_ts_ms = time.time()
    now_done_m = time.monotonic()

    for ca, rec in due_candidates:
        rec["_last_poll_mono"] = now_done_m
        best_pair = resolved_pairs.get(ca)
        if not best_pair:
            continue
        chain_id = str(rec.get("chain") or "elysium").lower()
        raw_ca = str(rec.get("raw_address") or ca)
        if str((best_pair.get("baseToken") or {}).get("address") or "").lower() != ca:
            continue
        liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
        cur_mcap = float(best_pair.get("marketCap") or best_pair.get("fdv") or 0.0)
        entry_mcap = float(rec.get("entry_mcap") or 0.0)
        if cur_mcap <= 0 or entry_mcap <= 0 or not is_sane_mcap_for_liq(cur_mcap, liq_usd):
            continue

        # 2-tick spike confirmation + MC/Liq sanity guard (eliminates 1-tick DexScreener phantom spikes!)
        ok_peak, confirmed_mc = confirm_peak_mcap_tick(rec, cur_mcap, entry_mcap, liq_usd, min_liq=3_000.0)
        if ok_peak and confirmed_mc > float(rec.get("peak_mcap") or 0.0):
            rec["peak_mcap"] = confirmed_mc
            state_dirty = True
        if ok_peak or liq_usd < 3_000.0:
            eff_mc_l = confirmed_mc if ok_peak else cur_mcap
            _update_learning_outcome(
                chain_id,
                raw_ca,
                eff_mc_l,
                peak_mcap=float(rec.get("peak_mcap") or eff_mc_l),
                liq_usd=liq_usd,
                source=str(rec.get("source") or ""),
            )

        age_since_alert_min = max(0.0, (now_ts_ms - float(rec.get("alerted_at_ts") or now_ts_ms)) / 60.0)
        prev_min_mc = float(rec.get("min_mcap") or entry_mcap)
        if cur_mcap > 0.0 and (prev_min_mc <= 0.0 or cur_mcap < prev_min_mc):
            rec["min_mcap"] = cur_mcap
            state_dirty = True
        if liq_usd > 0.0 and not is_one_sided_dex_pair(best_pair):
            if float(rec.get("entry_liq") or 0.0) <= 0.0:
                rec["entry_liq"] = liq_usd
                state_dirty = True
            if liq_usd > float(rec.get("peak_liq") or 0.0):
                rec["peak_liq"] = liq_usd
                rec["peak_liq_mcap"] = cur_mcap
                state_dirty = True

        # Anti-casino 1-line live replies (LP DRAIN / WEAK 5M / REVIVAL)
        sym_ac = str(rec.get("symbol") or (best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
        lp_sig = evaluate_lp_drain_signal(rec, best_pair, cur_mcap, liq_usd, age_since_alert_min)
        if lp_sig is not None:
            rec["lp_drain_alerted"] = True
            if hasattr(fomo_radar, "lp_drain_alerted_set"):
                fomo_radar.lp_drain_alerted_set.add(ca)
            state_dirty = True
            lp_txt = format_lp_drain_reply(chain_id, raw_ca, sym_ac, cur_mcap, lp_sig)
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    lp_txt,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=age_since_alert_min > 240.0,
                )
            logger.info("🚨 LP DRAIN: $%s -%.0f%% (%s -> %s)", sym_ac, lp_sig["drop_pct"], format_usd(lp_sig["ref_liq"]), format_usd(lp_sig["cur_liq"]))
            _spawn_bg(_paper_handle_meme_event(client, cfg, ca=raw_ca, kind="lp_drain", cur_mcap=cur_mcap, liq_usd=liq_usd))

        w5_sig = evaluate_weak_5m_signal(rec, best_pair, cur_mcap, liq_usd, age_since_alert_min)
        if w5_sig is not None:
            rec["weak_5m_alerted"] = True
            if hasattr(fomo_radar, "weak_5m_alerted_set"):
                fomo_radar.weak_5m_alerted_set.add(ca)
            state_dirty = True
            w5_txt = format_weak_5m_reply(chain_id, raw_ca, sym_ac, w5_sig)
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    w5_txt,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=True,
                )
            logger.info("⚠️ WEAK 5M: $%s %+.0f%% (%s)", sym_ac, w5_sig["pct"], w5_sig["reason"])
            _spawn_bg(_paper_handle_meme_event(client, cfg, ca=raw_ca, kind="weak_5m", cur_mcap=cur_mcap, liq_usd=liq_usd))

        rv_sig = evaluate_revival_signal(rec, best_pair, cur_mcap, liq_usd, age_since_alert_min, now_ts=now_ts_ms)
        if rv_sig is not None:
            rec["revival_alerted"] = True
            if hasattr(fomo_radar, "revival_alerted_set"):
                fomo_radar.revival_alerted_set.add(ca)
            state_dirty = True
            rv_txt = format_revival_reply(chain_id, raw_ca, sym_ac, cur_mcap, rv_sig)
            rv_quiet = not (cur_mcap >= entry_mcap * 1.2 and liq_usd >= 30_000.0)
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    rv_txt,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=rv_quiet,
                )
            logger.info("♻️ REVIVAL: $%s +%.0f%% off low (MC %s)", sym_ac, rv_sig["bounce_pct"], format_usd(cur_mcap))

        fp_sig = evaluate_fading_peak_signal(rec, best_pair, cur_mcap, liq_usd, age_since_alert_min)
        if fp_sig is not None:
            rec["fading_peak_alerted"] = True
            if hasattr(fomo_radar, "fading_peak_alerted_set"):
                fomo_radar.fading_peak_alerted_set.add(ca)
            state_dirty = True
            fp_txt = format_fading_peak_reply(chain_id, raw_ca, sym_ac, cur_mcap, fp_sig)
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    fp_txt,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=True,
                )
            logger.info("⚠️ FADING PEAK: $%s -%.0f%% off ×%.1f (%.0f%% B)", sym_ac, fp_sig["drawdown_pct"], fp_sig["peak_mult"], fp_sig["buys_pct"])
            _spawn_bg(_paper_handle_meme_event(client, cfg, ca=raw_ca, kind="fading_peak", cur_mcap=cur_mcap, liq_usd=liq_usd))

        created_ms_cur = best_pair.get("pairCreatedAt")
        pair_age_min_cur: float | None = (
            max(0.0, (now_ts_ms * 1000.0 - float(created_ms_cur)) / 60_000.0)
            if created_ms_cur
            else None
        )
        sec_text_cur = str(rec.get("sec_text") or "")

        # Queue atomic live MC + <blockquote> update (age-adaptive deadband & cooldown)
        if age_since_alert_min <= 30.0:
            delta_thresh, min_edit_cd = 0.05, 15.0
        elif age_since_alert_min <= 360.0:
            delta_thresh, min_edit_cd = 0.08, 45.0
        else:
            delta_thresh, min_edit_cd = 0.12, 180.0
        last_btn_mc = float(rec.get("last_btn_mcap") or entry_mcap)
        last_ui_ts = float(rec.get("last_ui_edit_ts") or 0.0)
        rel_delta = (abs(cur_mcap - last_btn_mc) / last_btn_mc) if last_btn_mc > 0.0 else 1.0
        auto_marks = rec.setdefault("auto_refreshed_marks", set())
        due_marks = [m for m in (5, 15, 60) if age_since_alert_min >= float(m) and m not in auto_marks]

        if not due_marks and rel_delta >= delta_thresh and (now_ts_ms - last_ui_ts) >= min_edit_cd:
            ui_edit_jobs.append(
                (
                    age_since_alert_min <= 30.0,
                    rel_delta,
                    {
                        "rec": rec,
                        "raw_ca": raw_ca,
                        "ca": ca,
                        "chain_id": chain_id,
                        "cur_mcap": cur_mcap,
                        "entry_mcap": entry_mcap,
                        "liq_usd": liq_usd,
                        "age_min": pair_age_min_cur,
                        "sec_text": sec_text_cur,
                    },
                )
            )

        # 1. Периодический рендер PNG-графика + <blockquote> через 5м / 15м / 60м после сигнала
        if due_marks:
            top_mark = max(due_marks)
            for m in (5, 15, 60):
                if m <= top_mark:
                    auto_marks.add(m)
            state_dirty = True
            saved_pool = str(rec.get("pool_address") or "")
            _, _, buys_pct = extract_buys_sells(best_pair, pair_age_min_cur)
            any_overview = any(
                _get_active_tab(tc, tm) == "overview"
                for tc, tm, _ in rec["targets"]
            )
            fresh_png: bytes | None = None
            if any_overview:
                fresh_png = await _render_live_chart_for_pair(
                    client,
                    best_pair,
                    pair_age_min_cur,
                    entry_mcap=entry_mcap,
                    tier="",
                    buys_pct=buys_pct,
                    fallback_pool=saved_pool,
                    network=chain_id,
                    allow_fallback=True,
                    whale_entry_ts=float(rec.get("whale_entry_ts") or 0.0),
                    whale_entry_mcap=float(rec.get("whale_entry_mcap") or 0.0),
                )
            for t_chat, t_msg_id, t_thread in rec["targets"]:
                async with _get_msg_lock(t_chat, t_msg_id):
                    cached_h, cached_mk, c_is_photo, d1_entry_mc = await _hydrate_alert_cache_from_edge(
                        client, t_chat, t_msg_id
                    )
                    msg_meta = _ALERT_META_CACHE.get((str(t_chat), int(t_msg_id))) or {}
                    t_entry_mc = float(msg_meta.get("entry_mcap") or d1_entry_mc or entry_mcap)
                    new_mc_btn = build_live_mc_button(raw_ca, cur_mcap, t_entry_mc)
                    active_tab = _get_active_tab(t_chat, t_msg_id, cached_mk, cached_h)
                    if cached_h and "<blockquote>" in cached_h and cached_mk:
                        upd_h = patch_metrics_blockquote_live(
                            cached_h, cur_mcap, liq_usd, entry_mcap=t_entry_mc, age_min=pair_age_min_cur, sec_text=sec_text_cur
                        )
                        dh_auto = str(msg_meta.get("dossier_handle") or rec.get("lead") or "").strip().lower().lstrip("@")
                        upd_mk = _patch_keyboard_action_row(cached_mk, raw_ca, new_mc_btn=new_mc_btn, dossier_handle=dh_auto)
                        if active_tab == "overview":
                            await edit_alert_smart(
                                client,
                                cfg,
                                t_chat,
                                t_msg_id,
                                upd_h,
                                upd_mk,
                                photo_bytes=fresh_png,
                                update_canonical=True,
                                active_tab="overview",
                            )
                            rec["last_btn_mcap"] = cur_mcap
                            rec["last_ui_edit_ts"] = now_ts_ms
                            synced_cards.append(
                                {
                                    "card_key": f"{t_chat}:{int(t_msg_id)}",
                                    "ca": ca,
                                    "chat_id": str(t_chat),
                                    "msg_id": int(t_msg_id),
                                    "thread_id": t_thread,
                                    "is_photo": _is_cached_alert_photo(t_chat, t_msg_id) or c_is_photo,
                                    "entry_mcap": t_entry_mc,
                                    "overview_html": upd_h,
                                    "markup": upd_mk or cached_mk,
                                    "active_tab": "overview",
                                }
                            )
                        else:
                            _cache_alert_html(t_chat, t_msg_id, upd_h, upd_mk, active_tab=active_tab)
                            if upd_mk:
                                await edit_telegram_reply_markup(client, cfg, t_chat, t_msg_id, upd_mk)
                    elif cached_mk:
                        upd_mk = _patch_keyboard_action_row(cached_mk, raw_ca, new_mc_btn=new_mc_btn)
                        if upd_mk:
                            await edit_telegram_reply_markup(client, cfg, t_chat, t_msg_id, upd_mk)
                            rec["last_btn_mcap"] = cur_mcap
                            rec["last_ui_edit_ts"] = now_ts_ms

        # 2. Unbounded 1-line X milestone replies (2, 5, 10, 20, 50, 100, 200, 500, 1000...) — strictly 2-tick confirmed!
        if liq_usd < 3000.0 or not ok_peak or confirmed_mc <= 0.0:
            continue
        # v10: Never fire fake 2x+ milestone replies on dead or one-sided DLMM pools
        if is_one_sided_dex_pair(best_pair):
            continue
        vol_ms = best_pair.get("volume")
        if isinstance(vol_ms, dict):
            vh1_ms = float(vol_ms.get("h1") or 0.0)
            vh6_ms = float(vol_ms.get("h6") or 0.0)
            vm5_ms = float(vol_ms.get("m5") or 0.0)
            if vh1_ms < 500.0 and vh6_ms < 2_000.0 and vm5_ms < 200.0:
                continue
        mult = confirmed_mc / entry_mcap
        peak_mc_ms = max(float(rec.get("peak_mcap") or 0.0), confirmed_mc)
        is_crashing_from_ath = bool(peak_mc_ms > 0.0 and confirmed_mc < peak_mc_ms * 0.80)
        sent_set = fomo_radar.x_milestones_sent.setdefault(ca, set())
        top_m, ladder = crossed_x_milestones(mult, sent_set)
        if top_m is not None:
            sent_set.add(1)
            for m in ladder:
                if m <= top_m:
                    sent_set.add(m)
            state_dirty = True

            if not is_crashing_from_ath:
                sym_raw = str(rec.get("symbol") or (best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
                sym = html.escape(sym_raw)
                ico = "🔥" if top_m >= 5 else "🚀"
                g_url_ms = html.escape(format_gmgn_token_url(chain_id, raw_ca), quote=True)
                msg_text = (
                    f'{ico} <b>×{mult:.1f}</b> · <a href="{g_url_ms}"><b>${sym}</b></a> · '
                    f'<code>{format_usd(entry_mcap)} → {format_usd(confirmed_mc)}</code> · Liq <code>{format_usd(liq_usd)}</code>'
                )
                for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                    await send_telegram_message(
                        client,
                        cfg,
                        msg_text,
                        chat_id=t_chat,
                        reply_to_message_id=t_reply_id,
                        message_thread_id=t_thread_id,
                        disable_notification=True,
                    )
                if _ALPHA_HUNTER is not None and mult >= 3.0 and cur_mcap >= 500_000.0 and liq_usd >= 30_000.0:
                    cw_rec = str(rec.get("raw_creator_wallet") or rec.get("creator_wallet") or "").strip()
                    if cw_rec:
                        _ALPHA_HUNTER.record_winner_dev(
                            chain_id, cw_rec, raw_ca, sym_raw, cur_mcap, mult, cur_mcap=cur_mcap, liq_usd=liq_usd
                        )
                if chain_id in ("base", "bsc", "xlayer", "ink") and _ALPHA_HUNTER is not None and mult >= (3.0 if chain_id in _L2_ALPHA_CHAINS else 4.0) and cur_mcap >= (150_000.0 if chain_id in _L2_ALPHA_CHAINS else 250_000.0) and liq_usd >= (15_000.0 if chain_id in _L2_ALPHA_CHAINS else 20_000.0):
                    _spawn_bg(
                        _ALPHA_HUNTER.analyze_evm_winner_token(
                            client,
                            chain_id,
                            raw_ca,
                            sym_raw,
                            cur_mcap,
                            mult,
                            pool_address=str(rec.get("pool_address") or best_pair.get("pairAddress") or ""),
                            fomo_dir=_FOMO_DIR,
                            creator_wallet=str(rec.get("raw_creator_wallet") or rec.get("creator_wallet") or ""),
                            on_winner_analyzed=_make_on_winner_cb(client, cfg),
                            cur_mcap=cur_mcap,
                            cur_liq=liq_usd,
                        )
                    )
                elif chain_id == "solana" and _ALPHA_HUNTER is not None and cfg.helius_api_key and mult >= 4.0 and cur_mcap >= 250_000.0 and liq_usd >= 20_000.0:
                    _spawn_bg(
                        _ALPHA_HUNTER.analyze_solana_winner_token(
                            client,
                            raw_ca,
                            sym_raw,
                            cur_mcap,
                            mult,
                            cfg.helius_api_key,
                            _FOMO_DIR,
                            creator_wallet=str(rec.get("raw_creator_wallet") or rec.get("creator_wallet") or ""),
                            on_winner_analyzed=_make_on_winner_cb(client, cfg),
                            cur_mcap=cur_mcap,
                            cur_liq=liq_usd,
                        )
                    )
                if mult >= 2.5 and not rec.get("shadow_win_recorded") and _CALLOUTS is not None and hasattr(_CALLOUTS.insider_hunter, "record_shadow_win"):
                    led_rec_w = _LEARNING_LEDGER.get(f"{chain_id}:{ca}") or {}
                    lw_win = str(rec.get("lead_wallet") or led_rec_w.get("lead_wallet") or "").strip()
                    if lw_win:
                        rec["shadow_win_recorded"] = True
                        state_dirty = True
                        _CALLOUTS.insider_hunter.record_shadow_win(chain_id, lw_win, raw_ca, sym_raw, mult)
                        if (
                            str(rec.get("setup") or led_rec_w.get("setup") or "") in ("insider_onchain", "shadow_swing_combo")
                            and _ALPHA_HUNTER is not None
                            and hasattr(_ALPHA_HUNTER, "record_shadow_signal_outcome")
                            and not led_rec_w.get("shadow_win_counted")
                        ):
                            _ALPHA_HUNTER.record_shadow_signal_outcome(
                                lw_win, peak_mult=mult, cur_mult=0.0, is_rug=False
                            )
                            if isinstance(led_rec_w, dict) and led_rec_w:
                                led_rec_w["shadow_win_counted"] = True
                logger.info("🚀 Икс-реплай отправлен: $%s %.1fx (%s -> %s)", sym_raw, mult, format_usd(entry_mcap), format_usd(cur_mcap))

        # 3. Уведомление об откате от пика (здоровый дип 35%..65% от пика >= 2.0x, монета жива >= 0.85x от входа!)
        peak_mc_pb = float(rec.get("peak_mcap") or 0.0)
        peak_mult_pb = (peak_mc_pb / entry_mcap) if entry_mcap > 0 else 0.0
        drawdown_pb = ((peak_mc_pb - cur_mcap) / peak_mc_pb * 100.0) if peak_mc_pb > 0 else 0.0
        if (
            peak_mult_pb >= 2.0
            and 35.0 <= drawdown_pb <= 65.0
            and cur_mcap >= entry_mcap * 0.85
            and liq_usd >= 8_000.0
            and not rec.get("pullback_alerted")
            and ca not in getattr(fomo_radar, "pullback_alerted_set", set())
        ):
            rec["pullback_alerted"] = True
            if hasattr(fomo_radar, "pullback_alerted_set"):
                fomo_radar.pullback_alerted_set.add(ca)
            state_dirty = True
            sym_pb = html.escape(str(rec.get("symbol") or (best_pair.get("baseToken") or {}).get("symbol") or "TOKEN"))
            g_url_pb = html.escape(format_gmgn_token_url(chain_id, raw_ca), quote=True)
            pb_text = (
                f'📉 <b>DIP</b> · <a href="{g_url_pb}"><b>${sym_pb}</b></a> · '
                f'<code>-{drawdown_pb:.0f}% from ×{peak_mult_pb:.1f}</code> · MC <code>{format_usd(cur_mcap)}</code>'
            )
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    pb_text,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=True,
                )
            logger.info("📉 DIP алерт: $%s -%.0f%% от пика ×%.1f", rec.get("symbol"), drawdown_pb, peak_mult_pb)

    # Execute up to 10 prioritized atomic <blockquote>+button edits concurrently (Sem 4, zero PNG upload!)
    if ui_edit_jobs:
        ui_edit_jobs.sort(key=lambda it: (it[0], it[1]), reverse=True)
        edit_sem = asyncio.Semaphore(4)

        async def _run_ui_job(job: dict[str, Any]) -> None:
            nonlocal state_dirty
            rec_j = job["rec"]
            raw_ca_j = job["raw_ca"]
            ca_j = job["ca"]
            cur_mc_j = job["cur_mcap"]
            entry_mc_j = job["entry_mcap"]
            liq_j = job["liq_usd"]
            age_j = job["age_min"]
            sec_j = job["sec_text"]
            async with edit_sem:
                any_ok = False
                dead_targets: list[tuple[str, int, int | None]] = []
                for t_chat, t_msg_id, t_thread in list(rec_j["targets"]):
                    if is_dead_message(t_chat, t_msg_id):
                        dead_targets.append((t_chat, t_msg_id, t_thread))
                        continue
                    async with _get_msg_lock(t_chat, t_msg_id):
                        cached_h, cached_mk, c_is_photo, d1_entry_mc = await _hydrate_alert_cache_from_edge(
                            client, t_chat, t_msg_id
                        )
                        msg_meta = _ALERT_META_CACHE.get((str(t_chat), int(t_msg_id))) or {}
                        t_entry_mc = float(msg_meta.get("entry_mcap") or d1_entry_mc or entry_mc_j)
                        new_mc_btn = build_live_mc_button(raw_ca_j, cur_mc_j, t_entry_mc)
                        active_tab = _get_active_tab(t_chat, t_msg_id, cached_mk, cached_h)
                        if cached_h and "<blockquote>" in cached_h and cached_mk:
                            upd_h = patch_metrics_blockquote_live(
                                cached_h, cur_mc_j, liq_j, entry_mcap=t_entry_mc, age_min=age_j, sec_text=sec_j
                            )
                            dh_j = str(msg_meta.get("dossier_handle") or rec_j.get("lead") or "").strip().lower().lstrip("@")
                            upd_mk = _patch_keyboard_action_row(cached_mk, raw_ca_j, new_mc_btn=new_mc_btn, dossier_handle=dh_j)
                            if active_tab == "overview":
                                ok_ed = await edit_alert_smart(
                                    client,
                                    cfg,
                                    t_chat,
                                    t_msg_id,
                                    upd_h,
                                    upd_mk,
                                    photo_bytes=None,
                                    force_is_photo=c_is_photo,
                                    update_canonical=True,
                                    active_tab="overview",
                                )
                                if ok_ed:
                                    any_ok = True
                                    synced_cards.append(
                                        {
                                            "card_key": f"{t_chat}:{int(t_msg_id)}",
                                            "ca": ca_j,
                                            "chat_id": str(t_chat),
                                            "msg_id": int(t_msg_id),
                                            "thread_id": t_thread,
                                            "is_photo": c_is_photo,
                                            "entry_mcap": t_entry_mc,
                                            "overview_html": upd_h,
                                            "markup": upd_mk or cached_mk,
                                            "active_tab": "overview",
                                        }
                                    )
                                elif is_dead_message(t_chat, t_msg_id):
                                    dead_targets.append((t_chat, t_msg_id, t_thread))
                            else:
                                _cache_alert_html(t_chat, t_msg_id, upd_h, upd_mk, active_tab=active_tab)
                                if upd_mk and await edit_telegram_reply_markup(client, cfg, t_chat, t_msg_id, upd_mk):
                                    any_ok = True
                                elif is_dead_message(t_chat, t_msg_id):
                                    dead_targets.append((t_chat, t_msg_id, t_thread))
                        elif cached_mk:
                            upd_mk = _patch_keyboard_action_row(cached_mk, raw_ca_j, new_mc_btn=new_mc_btn)
                            if upd_mk and await edit_telegram_reply_markup(client, cfg, t_chat, t_msg_id, upd_mk):
                                any_ok = True
                            elif is_dead_message(t_chat, t_msg_id):
                                dead_targets.append((t_chat, t_msg_id, t_thread))
                if dead_targets:
                    dead_set = {(str(c), int(m)) for c, m, _ in dead_targets}
                    rec_j["targets"] = [t for t in rec_j["targets"] if (str(t[0]), int(t[1])) not in dead_set]
                    state_dirty = True
                if any_ok:
                    rec_j["last_btn_mcap"] = cur_mc_j
                    rec_j["last_ui_edit_ts"] = time.time()
                    state_dirty = True

        await asyncio.gather(*(_run_ui_job(j[2]) for j in ui_edit_jobs[:10]), return_exceptions=True)

    if synced_cards and _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
        _spawn_bg(_CLOUD_BRIDGE.push_sync(client, cards=synced_cards))

    if state_dirty:
        fomo_radar.save_state()
    await process_user_position_guards(client, cfg, resolved_pairs)
    await _reprice_shadow_learning_ledger(client, fomo_radar)


async def _refresh_user_positions_cache(client: httpx.AsyncClient, *, max_age_sec: float = 25.0) -> dict[str, dict[str, Any]]:
    global _USER_POSITIONS_CACHE, _USER_POSITIONS_LAST_PULL_MONO
    if _CLOUD_BRIDGE is None or not _CLOUD_BRIDGE.is_enabled or client is None:
        return _USER_POSITIONS_CACHE
    now_m = time.monotonic()
    if _USER_POSITIONS_LAST_PULL_MONO > 0.0 and (now_m - _USER_POSITIONS_LAST_PULL_MONO) < max_age_sec:
        return _USER_POSITIONS_CACHE
    pulled = await _CLOUD_BRIDGE.pull_user_positions(client)
    _USER_POSITIONS_LAST_PULL_MONO = now_m
    if isinstance(pulled, dict):
        merged_pos: dict[str, dict[str, Any]] = {}
        for k, v in pulled.items():
            if not isinstance(v, dict):
                continue
            row = dict(v)
            prev = _USER_POSITIONS_CACHE.get(k)
            c_st = _POS_CONFIRM_STATE.setdefault(k, {})
            c_st.setdefault("persisted_peak_mcap", float(v.get("peak_mcap") or v.get("entry_mcap") or 0.0))
            if isinstance(prev, dict):
                if float(prev.get("peak_mcap") or 0.0) > float(row.get("peak_mcap") or 0.0):
                    row["peak_mcap"] = float(prev["peak_mcap"])
                if float(prev.get("peak_liq") or 0.0) > float(row.get("peak_liq") or 0.0):
                    row["peak_liq"] = float(prev["peak_liq"])
                    if float(prev.get("peak_liq_mcap") or 0.0) > 0.0:
                        row["peak_liq_mcap"] = float(prev["peak_liq_mcap"])
                if int(prev.get("_lp_drain_ticks") or 0) > int(row.get("_lp_drain_ticks") or 0):
                    row["_lp_drain_ticks"] = int(prev["_lp_drain_ticks"])
                for fk in ("alerted_2x", "alerted_fading", "alerted_lp", "alerted_exit", "alerted_dev"):
                    if prev.get(fk):
                        row[fk] = True
            merged_pos[k] = row
        _USER_POSITIONS_CACHE = merged_pos
        live_keys = set(merged_pos.keys())
        for stale_k in [k for k in _POS_CONFIRM_STATE if k not in live_keys]:
            _POS_CONFIRM_STATE.pop(stale_k, None)
    return _USER_POSITIONS_CACHE


async def process_user_position_guards(
    client: httpx.AsyncClient,
    cfg: Config,
    resolved_pairs: dict[str, dict[str, Any]] | None = None,
) -> int:
    """Monitors personal 📌 Track positions via DM (×2.0 TP, FADING PEAK, LP DRAIN) + Paper Auto-Trader memes."""
    positions = await _refresh_user_positions_cache(client, max_age_sec=25.0)
    paper_targets = _PAPER_TRADER.get_open_meme_targets()
    if not positions and not paper_targets:
        return 0
    pair_map: dict[str, dict[str, Any]] = {}
    need_fetch: list[tuple[str, str, str]] = []
    seen_ca: set[str] = set()
    for pos in positions.values():
        if not isinstance(pos, dict):
            continue
        ca_raw = str(pos.get("ca") or "").strip()
        ca_l = str(pos.get("ca_low") or ca_raw.lower()).strip().lower()
        ch = str(pos.get("chain") or ("solana" if not ca_l.startswith("0x") else "base")).lower()
        if not ca_l or ca_l in seen_ca:
            continue
        seen_ca.add(ca_l)
        hit = (resolved_pairs or {}).get(ca_l) or get_cached_live_pair(ch, ca_raw, max_age_sec=20.0)
        if isinstance(hit, dict):
            pair_map[ca_l] = hit
        else:
            need_fetch.append((ch, ca_raw, ca_l))
    for ch_p, ca_raw_p, ca_l_p in paper_targets:
        if ca_l_p in seen_ca:
            continue
        seen_ca.add(ca_l_p)
        hit_p = (resolved_pairs or {}).get(ca_l_p) or get_cached_live_pair(ch_p, ca_raw_p, max_age_sec=20.0)
        if isinstance(hit_p, dict):
            pair_map[ca_l_p] = hit_p
        else:
            need_fetch.append((ch_p, ca_raw_p, ca_l_p))

    if need_fetch:
        xl_need = [it for it in need_fetch if it[0] in ("xlayer", "x-layer")]
        ds_need = [it for it in need_fetch if it[0] not in ("xlayer", "x-layer")]
        sol_mints = [r for c, r, _ in ds_need if c == "solana"]
        chunks = [ds_need[i : i + 5] for i in range(0, len(ds_need), 5)]

        async def _fetch_pos_chunk(chunk: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
            csv_a = ",".join(r for _, r, _ in chunk)
            td = await request_json_safe(client, "GET", DEX_TOKENS_URL.format(address=csv_a), timeout=8.0, max_retries=0)
            ps = (td or {}).get("pairs") if isinstance(td, dict) else None
            return ps if isinstance(ps, list) else []

        xl_pos_pairs: list[dict[str, Any]] = []
        if xl_need:
            xl_pos_pairs = await fetch_geckoterminal_token_pairs(
                client, "xlayer", [r for _, r, _ in xl_need], ttl_sec=15.0, timeout=8.0
            )
        if chunks:
            if sol_mints:
                chunk_res, jup_pos = await asyncio.gather(
                    asyncio.gather(*(_fetch_pos_chunk(c) for c in chunks), return_exceptions=True),
                    fetch_jupiter_v3_prices(client, sol_mints, timeout=2.0),
                )
            else:
                chunk_res = await asyncio.gather(*(_fetch_pos_chunk(c) for c in chunks), return_exceptions=True)
                jup_pos = {}
        else:
            chunk_res = []
            jup_pos = {}
        if xl_need:
            chunks.append(xl_need)
            chunk_res = list(chunk_res) + [xl_pos_pairs]
        for chunk, raw_ps in zip(chunks, chunk_res):
            ps_list = raw_ps if isinstance(raw_ps, list) else []
            for ch, ca_raw, ca_l in chunk:
                bp = select_best_pair(ps_list, ch, ca_raw) if ps_list else None
                if not bp:
                    continue
                if ch == "solana" and jup_pos:
                    bp = apply_jupiter_price_overlay(bp, jup_pos.get(ca_l))
                put_cached_live_pair(ch, ca_raw, bp)
                pair_map[ca_l] = bp

    now_ts = time.time()
    updates: dict[str, dict[str, Any]] = {}
    sent_cnt = 0
    for pos_key, pos in list(positions.items()):
        if not isinstance(pos, dict):
            continue
        ca_raw = str(pos.get("ca") or "").strip()
        ca_l = str(pos.get("ca_low") or ca_raw.lower()).strip().lower()
        bp = pair_map.get(ca_l)
        uid = str(pos.get("user_id") or "").strip()
        if not isinstance(bp, dict) or not uid:
            continue
        cur_mc = float(bp.get("marketCap") or bp.get("fdv") or 0.0)
        liq_u = float((bp.get("liquidity") or {}).get("usd") or 0.0)
        c_state = _POS_CONFIRM_STATE.setdefault(pos_key, {})
        alerts, changed = evaluate_position_guard_alerts(
            pos, bp, cur_mc, liq_u, confirm_state=c_state, now_ts=now_ts,
        )
        if changed:
            pos.update(changed)
            persisted_pk = max(1.0, float(c_state.get("persisted_peak_mcap") or pos.get("entry_mcap") or 0.0))
            cur_pk = float(pos.get("peak_mcap") or 0.0)
            has_flag = any(fk.startswith("alerted_") for fk in changed)
            if has_flag or cur_pk >= persisted_pk * 1.15:
                patch_out = dict(changed)
                if cur_pk > 0.0:
                    patch_out["peak_mcap"] = round(cur_pk, 2)
                if float(pos.get("peak_liq") or 0.0) > 0.0:
                    patch_out["peak_liq"] = round(float(pos["peak_liq"]), 2)
                if float(pos.get("peak_liq_mcap") or 0.0) > 0.0:
                    patch_out["peak_liq_mcap"] = round(float(pos["peak_liq_mcap"]), 2)
                updates[pos_key] = patch_out
                c_state["persisted_peak_mcap"] = cur_pk
        if alerts:
            kb = build_position_guard_keyboard(str(pos.get("chain") or "solana"), ca_raw)
            for al in alerts:
                mid = await send_telegram_message(
                    client, cfg, al["text"], reply_markup=kb,
                    chat_id=uid, disable_notification=False,
                )
                if mid:
                    sent_cnt += 1
    if updates and _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
        await _CLOUD_BRIDGE.push_user_position_updates(client, updates)
    # Autonomous Paper Auto-Trader meme exit evaluation (owner DM only)
    for _ch_p, ca_raw_p, ca_l_p in paper_targets:
        bp_p = pair_map.get(ca_l_p)
        if not isinstance(bp_p, dict):
            continue
        mc_p = float(bp_p.get("marketCap") or bp_p.get("fdv") or 0.0)
        liq_p = float((bp_p.get("liquidity") or {}).get("usd") or 0.0)
        if mc_p <= 0.0:
            continue
        evs_p = _PAPER_TRADER.evaluate_meme_tick(ca=ca_raw_p, best_pair=bp_p, cur_mcap=mc_p, liq_usd=liq_p)
        if evs_p:
            global _DEDUP_PUSH_URGENT
            _DEDUP_PUSH_URGENT = True
            for ev_p in evs_p:
                await _paper_send_owner_dm(
                    client, cfg, ev_p["text"],
                    reply_markup=ev_p.get("reply_markup"),
                    disable_notification=not bool(ev_p.get("loud", True)),
                )
    return sent_cnt


async def _notify_position_guards_event(
    client: httpx.AsyncClient,
    cfg: Config,
    *,
    chain: str,
    ca: str,
    kind: str,
    detail: str,
    cur_mcap: float = 0.0,
) -> int:
    """Broadcasts loud DM alert to users tracking `ca` on LEAD OUT / DEV DUMP (+ Paper Trader exits)."""
    await _paper_handle_meme_event(client, cfg, ca=ca, kind=kind, detail=detail, cur_mcap=cur_mcap)
    flag_key = "alerted_dev" if kind == "dev_dump" else "alerted_exit"
    positions = await _refresh_user_positions_cache(client, max_age_sec=20.0)
    if not positions:
        return 0
    ca_l = str(ca or "").strip().lower()
    updates: dict[str, dict[str, Any]] = {}
    sent_cnt = 0
    for pos_key, pos in list(positions.items()):
        if not isinstance(pos, dict):
            continue
        if str(pos.get("ca_low") or str(pos.get("ca") or "").lower()) != ca_l:
            continue
        if pos.get(flag_key):
            continue
        uid = str(pos.get("user_id") or "").strip()
        if not uid:
            continue
        pos_ca = str(pos.get("ca") or ca)
        pos_ch = str(pos.get("chain") or chain)
        dm_txt = format_position_guard_event_dm(pos, kind=kind, detail=detail, cur_mcap=cur_mcap)
        kb = build_position_guard_keyboard(pos_ch, pos_ca)
        mid = await send_telegram_message(
            client, cfg, dm_txt, reply_markup=kb,
            chat_id=uid, disable_notification=False,
        )
        if mid:
            pos[flag_key] = True
            updates[pos_key] = {flag_key: True}
            sent_cnt += 1
    if updates and _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
        await _CLOUD_BRIDGE.push_user_position_updates(client, updates)
    return sent_cnt


def _update_stream_health(
    name: str,
    connected: bool,
    err: str = "",
    quiet_sec: float | None = None,
) -> None:
    """Обновляет состояние здоровья WSS-потоков для тихого Watchdog."""
    now_m = time.monotonic()
    rec = _STREAM_HEALTH.setdefault(
        name,
        {
            "connected": bool(connected),
            "disconnected_since": 0.0,
            "healthy_since": now_m if connected else 0.0,
            "last_err": "",
            "quiet_sec": 0.0,
            "last_alert_mono": 0.0,
        },
    )
    if connected:
        if not rec["connected"]:
            rec["healthy_since"] = now_m
        rec["connected"] = True
        rec["disconnected_since"] = 0.0
        rec["last_err"] = ""
        if quiet_sec is not None:
            rec["quiet_sec"] = max(0.0, float(quiet_sec))
            if rec["quiet_sec"] < 600.0 and rec["healthy_since"] <= 0.0:
                rec["healthy_since"] = now_m
    else:
        if rec["connected"] or rec["disconnected_since"] <= 0.0:
            rec["disconnected_since"] = now_m
        rec["connected"] = False
        rec["healthy_since"] = 0.0
        if err:
            rec["last_err"] = str(err)[:120]


def _bump_telemetry(bucket: str, key: str, delta: int = 1) -> None:
    """Лёгкий счётчик событий по WS-потокам и отправленным алертам."""
    b = _STREAM_TELEMETRY.setdefault(bucket, {})
    b[key] = int(b.get(key) or 0) + int(delta)


# ── 24/7 Setup EV & Outcome Learning Ledger (persisted privately in EDGE_KV, zero group noise) ──
_LEARNING_LEDGER: dict[str, dict[str, Any]] = {}
_LEARNING_LEDGER_CAP: int = 800
_LAST_FOMO_LB_SYNC_MONO: float = 0.0
_LAST_PUMPFUN_LB_SYNC_MONO: float = 0.0
_PRE_CHART = PreChartEventEngine()
_PAPER_TRADER = PaperTraderEngine(initial_usd=50.0)
_FOMO_RADAR_REF: Any = None


async def _paper_send_owner_dm(
    client: httpx.AsyncClient,
    cfg: Config,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    disable_notification: bool = True,
) -> int | None:
    """Strictly sends Paper Auto-Trader messages to owner private DM (NEVER to any group chat)."""
    owner_cid = str(getattr(cfg, "telegram_chat_id", "") or "").strip()
    if not owner_cid or owner_cid.startswith("-"):
        return None
    if _GROUP_UI is not None and str(getattr(_GROUP_UI, "group_chat_id", "") or "") == owner_cid:
        return None
    return await send_telegram_message(
        client, cfg, text,
        reply_markup=reply_markup,
        chat_id=owner_cid,
        disable_notification=disable_notification,
    )


def _build_group_signal_url(chat_id: str, msg_id: int, thread_id: int | None = None) -> str:
    cid = str(chat_id or "").strip()
    try:
        mid = int(msg_id or 0)
    except (TypeError, ValueError):
        return ""
    if not cid.startswith("-100") or len(cid) <= 4 or mid <= 0:
        return ""
    url = f"https://t.me/c/{cid[4:]}/{mid}"
    if thread_id is not None:
        try:
            tid = int(thread_id)
            if tid > 0:
                url += f"?thread={tid}"
        except (TypeError, ValueError):
            pass
    return url


async def _paper_try_open_meme(
    client: httpx.AsyncClient,
    cfg: Config,
    *,
    chain: str,
    ca: str,
    symbol: str,
    setup: str,
    entry_mcap: float,
    liq_usd: float,
    conviction_tier: str = "buy_05x",
    lead: str = "",
    whales: int = 1,
    signal_url: str = "",
) -> None:
    global _DEDUP_PUSH_URGENT
    try:
        ch_l = str(chain or "").strip().lower()
        st_l = str(setup or "").strip().lower()
        conv_l = str(conviction_tier or "buy_05x").strip().lower()
        slots_full_before = _PAPER_TRADER._open_count("memes") >= _PAPER_MAX_OPEN["memes"]
        pos, txt, kb = _PAPER_TRADER.open_meme_position(
            chain=chain, ca=ca, symbol=symbol, setup=setup,
            entry_mcap=entry_mcap, liq_usd=liq_usd,
            conviction_tier=conviction_tier, lead=lead, whales=whales,
            signal_url=signal_url,
        )
        if pos is not None and txt:
            if ch_l == "solana" and client is not None:
                try:
                    sol_usd_q = float((getattr(_MACRO_RADARS, "_hl_mark_prices", None) or {}).get("SOL") or 150.0)
                    jq = await fetch_solana_roundtrip_quote_impact(
                        client,
                        mint=ca,
                        stake_usd=float(pos.get("initial_stake_usd") or 7.5),
                        sol_usd=sol_usd_q,
                        timeout=2.5,
                    )
                    if jq:
                        _PAPER_TRADER.attach_jup_quote(str(pos["id"]), jq)
                        jup_line = f"\n<b>Jup real RT</b> <code>{jq['roundtrip_drag_pct']:.2f}%</code> ({jq['hops']} hop)"
                        txt = txt.replace("</blockquote>", jup_line + "</blockquote>", 1) if "</blockquote>" in txt else (txt + jup_line)
                except Exception:
                    pass
            _DEDUP_PUSH_URGENT = True
            loud_open = bool(pos.get("conviction") == "1×" and st_l in _PAPER_TIER1_SETUPS)
            await _paper_send_owner_dm(client, cfg, txt, reply_markup=kb, disable_notification=not loud_open)
            return
        # Smart owner DM handoff for skipped Tier-1 high-WR setups (WAIT DIP or slots full)
        if st_l not in _PAPER_TIER1_SETUPS or ch_l not in _PAPER_MEME_CHAINS or _PAPER_TRADER.paused:
            return
        if conv_l == "wait_dip":
            dw_rec, dw_txt, dw_kb = _PAPER_TRADER.queue_meme_dip_watch(
                chain=ch_l, ca=ca, symbol=symbol, setup=st_l,
                signal_mcap=entry_mcap, signal_liq=liq_usd,
                lead=lead, whales=whales, signal_url=signal_url,
            )
            if dw_rec is not None and dw_txt:
                _DEDUP_PUSH_URGENT = True
                await _paper_send_owner_dm(client, cfg, dw_txt, reply_markup=dw_kb, disable_notification=True)
            return
        min_liq_h = 18_000.0 if ch_l in ("xlayer", "ink") else 25_000.0
        ca_l = str(ca or "").strip().lower()
        already_open = any(
            isinstance(p, dict) and p.get("market") == "memes" and str(p.get("ca_low") or "") == ca_l
            for p in _PAPER_TRADER.open_positions.values()
        )
        if slots_full_before and float(liq_usd or 0.0) >= min_liq_h and not already_open and not _PAPER_TRADER._on_cooldown(f"m:{ch_l}:{ca_l}", 6 * 3600.0, time.time()):
            ch_short = {"solana": "sol", "base": "base", "bsc": "bsc", "xlayer": "xlayer", "ink": "ink"}.get(ch_l, "sol")
            ch_tag = ch_short.upper() if ch_short != "sol" else "SOL"
            row0 = [{"text": "🤖 Paper Buy", "callback_data": f"pp:mbuy:{ch_short}:{ca}"}]
            if signal_url.startswith("https://t.me/"):
                row0.append({"text": "🔎 Signal", "url": signal_url})
            row0.append({"text": "📊 Portfolio", "callback_data": "pp:dash"})
            sym_esc = html.escape(str(symbol or "TOKEN").strip().lstrip("$")[:24])
            handoff_txt = (
                f"📌 <b>HIGH-WR SIGNAL (3/3 slots full) · ${sym_esc}</b> · <code>{ch_tag}</code> · <code>{html.escape(st_l)}</code>\n"
                f"<blockquote><b>MC</b> <code>{format_usd(entry_mcap)}</code> · <b>Liq</b> <code>{format_usd(liq_usd)}</code> · <code>{max(1, int(whales or 1))}w</code></blockquote>"
            )
            await _paper_send_owner_dm(client, cfg, handoff_txt, reply_markup={"inline_keyboard": [row0]}, disable_notification=True)
    except Exception as exc:
        logger.debug("Paper meme open error: %s", _redact_secrets(exc))


async def _paper_handle_meme_event(
    client: httpx.AsyncClient,
    cfg: Config,
    *,
    ca: str,
    kind: str,
    detail: str = "",
    cur_mcap: float = 0.0,
    liq_usd: float = 0.0,
) -> None:
    global _DEDUP_PUSH_URGENT
    try:
        evs = _PAPER_TRADER.handle_meme_event(
            ca=ca, kind=kind, detail=detail, cur_mcap=cur_mcap, liq_usd=liq_usd,
        )
        if evs:
            _DEDUP_PUSH_URGENT = True
            for ev in evs:
                await _paper_send_owner_dm(
                    client, cfg, ev["text"],
                    reply_markup=ev.get("reply_markup"),
                    disable_notification=not bool(ev.get("loud", True)),
                )
    except Exception as exc:
        logger.debug("Paper meme event error: %s", _redact_secrets(exc))


async def _handle_macro_paper_event(
    client: httpx.AsyncClient,
    cfg: Config,
    ev: dict[str, Any],
) -> None:
    global _DEDUP_PUSH_URGENT
    if not isinstance(ev, dict):
        return
    try:
        et = str(ev.get("type") or "")
        if et == "hl_open":
            hl_st = str(ev.get("setup") or "whale_open")
            hl_sig_url = _build_group_signal_url(str(ev.get("chat_id") or ""), int(ev.get("msg_id") or 0), ev.get("thread_id"))
            pos, txt, kb = _PAPER_TRADER.open_hl_position(
                coin=str(ev.get("coin") or ""),
                side=str(ev.get("side") or ""),
                entry_px=float(ev.get("entry_px") or 0.0),
                setup=hl_st,
                notional_usd=float(ev.get("notional") or 0.0),
                whale_addr=str(ev.get("addr") or ""),
                whale_name=str(ev.get("whale_name") or ""),
                signal_url=hl_sig_url,
            )
            if pos is not None and txt:
                _DEDUP_PUSH_URGENT = True
                loud_hl = hl_st.lower() in ("whale_cluster", "fresh_cluster", "whale_flip", "fresh_insider")
                await _paper_send_owner_dm(client, cfg, txt, reply_markup=kb, disable_notification=not loud_hl)
        elif et == "hl_ticks":
            evs = _PAPER_TRADER.evaluate_hl_ticks(ev.get("mark_prices") or {})
            if evs:
                _DEDUP_PUSH_URGENT = True
                for item in evs:
                    await _paper_send_owner_dm(
                        client, cfg, item["text"],
                        reply_markup=item.get("reply_markup"),
                        disable_notification=not bool(item.get("loud", True)),
                    )
        elif et == "hl_close":
            evs = _PAPER_TRADER.handle_hl_whale_close(
                addr=str(ev.get("addr") or ""),
                coin=str(ev.get("coin") or ""),
                exit_px=float(ev.get("exit_px") or 0.0),
                reason=str(ev.get("reason") or "WHALE_CLOSED"),
            )
            if evs:
                _DEDUP_PUSH_URGENT = True
                for item in evs:
                    await _paper_send_owner_dm(
                        client, cfg, item["text"],
                        reply_markup=item.get("reply_markup"),
                        disable_notification=not bool(item.get("loud", True)),
                    )
        elif et == "pm_open":
            pm_kind = str(ev.get("kind") or "")
            pm_sig_url = _build_group_signal_url(str(ev.get("chat_id") or ""), int(ev.get("msg_id") or 0), ev.get("thread_id"))
            pos, txt, kb = _PAPER_TRADER.open_pm_position(
                cond_id=str(ev.get("cond_id") or ""),
                token_id=str(ev.get("token_id") or ""),
                outcome=str(ev.get("outcome") or "Yes"),
                entry_px=float(ev.get("entry_px") or 0.0),
                kind=pm_kind,
                bet_usd=float(ev.get("usd") or 0.0),
                title=str(ev.get("title") or ""),
                slug=str(ev.get("slug") or ""),
                wallet=str(ev.get("wallet") or ""),
                trader_name=str(ev.get("trader_name") or ""),
                signal_url=pm_sig_url,
            )
            if pos is not None and txt:
                _DEDUP_PUSH_URGENT = True
                loud_pm = pm_kind.lower() in ("resonance", "niche_sniper")
                await _paper_send_owner_dm(client, cfg, txt, reply_markup=kb, disable_notification=not loud_pm)
        elif et == "pm_tick":
            evs = _PAPER_TRADER.evaluate_pm_tick(
                cond_id=str(ev.get("cond_id") or ""),
                outcome=str(ev.get("outcome") or ""),
                cur_px=float(ev.get("cur_px") or 0.0),
                resolved_won=ev.get("resolved_won"),
            )
            if evs:
                _DEDUP_PUSH_URGENT = True
                for item in evs:
                    await _paper_send_owner_dm(
                        client, cfg, item["text"],
                        reply_markup=item.get("reply_markup"),
                        disable_notification=not bool(item.get("loud", True)),
                    )
        elif et == "pm_sniper_out":
            evs = _PAPER_TRADER.handle_pm_sniper_out(
                cond_id=str(ev.get("cond_id") or ""),
                outcome=str(ev.get("outcome") or ""),
                sell_px=float(ev.get("sell_px") or 0.0),
                trader_name=str(ev.get("trader_name") or ""),
            )
            if evs:
                _DEDUP_PUSH_URGENT = True
                for item in evs:
                    await _paper_send_owner_dm(
                        client, cfg, item["text"],
                        reply_markup=item.get("reply_markup"),
                        disable_notification=not bool(item.get("loud", True)),
                    )
    except Exception as exc:
        logger.debug("Paper macro event error: %s", _redact_secrets(exc))


_DEDUP_PUSH_URGENT: bool = False


def _record_learning_alert(
    *,
    chain: str,
    ca: str,
    symbol: str,
    source: str,
    setup: str,
    entry_mcap: float,
    liq_usd: float = 0.0,
    alpha_score: int = 0,
    whales: int = 1,
    lead: str = "",
    lead_wallet: str = "",
    msg_id: int = 0,
    thread_id: int | None = None,
    shadow_only: bool = False,
) -> None:
    ch = str(chain or "").strip().lower()
    ca_l = str(ca or "").strip().lower()
    src = str(source or "").strip().lower()
    em = float(entry_mcap or 0.0)
    if not ch or not ca_l or em <= 0.0:
        return
    base_key = f"{ch}:{ca_l}"
    co_key = f"callouts:{ch}:{ca_l}"
    now = time.time()
    # Item #16: single canonical key {ch}:{ca_l} with secondary_branches (no dual-key double counting)
    key = base_key
    prev_co = _LEARNING_LEDGER.pop(co_key, None) if co_key in _LEARNING_LEDGER else None
    prev = _LEARNING_LEDGER.get(key) or (prev_co if isinstance(prev_co, dict) else None)
    if isinstance(prev, dict) and (now - float(prev.get("ts") or 0.0)) < 24 * 3600.0:
        if prev_co is not None and key not in _LEARNING_LEDGER:
            _LEARNING_LEDGER[key] = prev
        prev["whales"] = max(int(prev.get("whales") or 1), int(whales or 1))
        if int(msg_id or 0) > 0 and int(prev.get("msg_id") or 0) <= 0:
            prev["msg_id"] = int(msg_id)
        if not shadow_only and int(msg_id or 0) > 0:
            prev["shadow_only"] = False
        if thread_id and int(prev.get("thread_id") or 0) <= 0:
            prev["thread_id"] = int(thread_id)
        if float(liq_usd or 0.0) > 0.0 and float(prev.get("entry_liq") or 0.0) <= 0.0:
            prev["entry_liq"] = round(float(liq_usd), 2)
        if str(prev.get("source") or "").lower() != src:
            sec_b = list(prev.get("secondary_branches") or [])
            if src and src not in sec_b:
                sec_b.append(src)
                prev["secondary_branches"] = sec_b[:5]
        prev["updated_ts"] = now
        return
    _LEARNING_LEDGER[key] = {
        "ts": now,
        "updated_ts": now,
        "peak_ts": now,
        "chain": ch,
        "ca": ca,
        "symbol": str(symbol or "TOKEN").strip().lstrip("$")[:24],
        "source": src,
        "setup": str(setup or "").strip().lower(),
        "entry_mcap": round(em, 2),
        "min_mcap": round(em, 2),
        "mc_5m": 0.0,
        "mc_15m": 0.0,
        "cur_mcap": round(em, 2),
        "peak_mcap": round(em, 2),
        "max_mult": 1.0,
        "entry_liq": round(float(liq_usd or 0.0), 2),
        "peak_liq": round(float(liq_usd or 0.0), 2),
        "liq_usd": round(float(liq_usd or 0.0), 2),
        "alpha": int(alpha_score or 0),
        "whales": max(1, int(whales or 1)),
        "lead": str(lead or "").strip().lstrip("@")[:32],
        "lead_wallet": str(lead_wallet or "").strip(),
        "msg_id": int(msg_id or 0),
        "thread_id": int(thread_id) if thread_id else 0,
        "lead_exited": False,
        "dumped_after_peak": False,
        "shadow_penalized": False,
        "shadow_only": bool(shadow_only),
        "peak_tier": "sub_2x",
        "outcome": "open",
    }
    if len(_LEARNING_LEDGER) > _LEARNING_LEDGER_CAP:
        oldest = sorted(_LEARNING_LEDGER.items(), key=lambda kv: float(kv[1].get("ts") or 0.0))[: max(1, len(_LEARNING_LEDGER) - _LEARNING_LEDGER_CAP)]
        for ok, _ in oldest:
            _LEARNING_LEDGER.pop(ok, None)
    global _DEDUP_PUSH_URGENT
    _DEDUP_PUSH_URGENT = True


def _mark_learning_lead_exit(chain: str, ca: str) -> None:
    ch_l = str(chain or "").strip().lower()
    ca_l = str(ca or "").strip().lower()
    now = time.time()
    for key in (f"{ch_l}:{ca_l}", f"callouts:{ch_l}:{ca_l}"):
        rec = _LEARNING_LEDGER.get(key)
        if isinstance(rec, dict):
            rec["lead_exited"] = True
            rec["updated_ts"] = now


def _resolve_buyers_wallets_map(
    chain: str,
    handles: Any,
    lead_handle: str = "",
    lead_wallet: str = "",
) -> dict[str, str]:
    out: dict[str, str] = {}
    ch_l = str(chain or "").strip().lower()
    field = "solana" if ch_l == "solana" else "evm"
    lw = str(lead_wallet or "").strip()
    lh = str(lead_handle or "").strip().lstrip("@")
    if lw and lh:
        out[lw] = lh
    if _FOMO_DIR is not None:
        by_h = getattr(_FOMO_DIR, "by_handle", None) or {}
        iter_h = list(handles.keys()) if isinstance(handles, dict) else (list(handles) if isinstance(handles, (list, set, tuple)) else [])
        if lh and lh not in iter_h:
            iter_h.append(lh)
        for h_raw in iter_h:
            hs = str(h_raw or "").strip().lstrip("@")
            if not hs:
                continue
            prof = by_h.get(hs.lower())
            if isinstance(prof, dict):
                w_addr = str(prof.get(field) or "").strip()
                if w_addr and w_addr not in out:
                    out[w_addr] = hs
    return out


def _is_proven_insider_record(rec: Any) -> bool:
    if not isinstance(rec, dict) or rec.get("status") == "pruned":
        return False
    return PrivateInsiderHunter._qualifies_as_promoted(rec)


def _update_learning_outcome(
    chain: str,
    ca: str,
    cur_mcap: float,
    peak_mcap: float = 0.0,
    liq_usd: float = 0.0,
    source: str = "",
) -> None:
    ch_l = str(chain or "").strip().lower()
    ca_l = str(ca or "").strip().lower()
    src_l = str(source or "").strip().lower()
    base_key = f"{ch_l}:{ca_l}"
    co_key = f"callouts:{ch_l}:{ca_l}"
    if src_l == "callouts":
        rec = _LEARNING_LEDGER.get(base_key) or _LEARNING_LEDGER.get(co_key)
    else:
        rec = _LEARNING_LEDGER.get(base_key) or _LEARNING_LEDGER.get(co_key)
    if not isinstance(rec, dict):
        return
    em = float(rec.get("entry_mcap") or 0.0)
    cm = float(cur_mcap or 0.0)
    liq_f = float(liq_usd or 0.0)
    if em <= 0.0 or cm <= 0.0:
        return
    if liq_f > 0.0 and not is_sane_mcap_for_liq(cm, liq_f):
        return
    now = time.time()
    alert_ts = float(rec.get("ts") or now)
    elapsed_s = max(0.0, now - alert_ts)
    # Freeze final outcome window after 72h so delayed 2-3d pumps are captured without drifting forever
    if elapsed_s > 72 * 3600.0:
        return
    prev_peak = float(rec.get("peak_mcap") or em)
    # Item #16: NEVER validate historical prev_peak against drained current liq_f!
    cand_peak = float(peak_mcap or 0.0)
    if cand_peak > 0.0 and liq_f > 0.0 and not is_sane_mcap_for_liq(cand_peak, liq_f):
        cand_peak = 0.0
    pm = max(prev_peak, cand_peak, cm)
    mm = pm / em
    prev_min = float(rec.get("min_mcap") or em)
    rec["min_mcap"] = round(min(prev_min, cm) if prev_min > 0.0 else cm, 2)
    # Item #16: strict bounded windows for mc_5m (270..600s) and mc_15m (840..1200s)
    if 270.0 <= elapsed_s <= 600.0 and float(rec.get("mc_5m") or 0.0) <= 0.0:
        rec["mc_5m"] = round(cm, 2)
    if 840.0 <= elapsed_s <= 1200.0 and float(rec.get("mc_15m") or 0.0) <= 0.0:
        rec["mc_15m"] = round(cm, 2)
    if pm > prev_peak:
        rec["peak_ts"] = now
        if liq_f > 0.0:
            rec["peak_liq"] = round(liq_f, 2)
    rec["cur_mcap"] = round(cm, 2)
    rec["peak_mcap"] = round(pm, 2)
    rec["max_mult"] = round(mm, 2)
    if liq_usd > 0.0:
        rec["liq_usd"] = round(float(liq_usd), 2)
    rec["updated_ts"] = now
    rec["dumped_after_peak"] = bool(mm >= 2.0 and pm > 0.0 and cm <= pm * 0.35 and (cm / em) <= 0.50)
    entry_liq_l = float(rec.get("entry_liq") or 0.0)
    cur_mult = cm / em
    is_liq_rug = bool(
        0.0 < float(liq_usd or 0.0) < 2_000.0
        and (
            cur_mult <= 0.50
            or (entry_liq_l >= 5_000.0 and float(liq_usd) <= entry_liq_l * 0.25)
        )
    )
    is_sol_insider = (
        str(rec.get("source") or "") == "solana"
        and str(rec.get("setup") or "") in ("insider_onchain", "shadow_swing_combo")
        and bool(str(rec.get("lead_wallet") or "").strip())
    )
    # Item #16: Separate historical peak_tier from live/final outcome (rug overrides win_2x; recovery clears sticky rug)
    rec["peak_tier"] = "win_5x" if mm >= 5.0 else ("win_2x" if mm >= 2.0 else "sub_2x")
    if cur_mult <= 0.25 or is_liq_rug:
        rec["outcome"] = "rug"
        if _ALPHA_HUNTER is not None and _FOMO_RADAR is not None:
            tr_r = _FOMO_RADAR.tracked_alerts.get(ca_l)
            cw_rug = str((tr_r or {}).get("raw_creator_wallet") or (tr_r or {}).get("creator_wallet") or "").strip()
            if cw_rug:
                _ALPHA_HUNTER.record_rugger_dev(cw_rug, str(rec.get("ca") or ca), str(rec.get("symbol") or "TOKEN"), reason="ledger_rug")
        if is_sol_insider and not rec.get("shadow_penalized"):
            rec["shadow_penalized"] = True
            lw = str(rec["lead_wallet"]).strip()
            pruned_now = False
            if _ALPHA_HUNTER is not None and hasattr(_ALPHA_HUNTER, "record_shadow_signal_outcome"):
                pruned_now = bool(
                    _ALPHA_HUNTER.record_shadow_signal_outcome(
                        lw, peak_mult=mm, cur_mult=cur_mult, is_rug=True
                    )
                )
            if pruned_now and _CALLOUTS is not None and hasattr(_CALLOUTS, "insider_hunter"):
                _CALLOUTS.insider_hunter.prune_wallet(lw, reason="rug")
    elif mm >= 2.0 and cur_mult <= 0.50:
        rec["outcome"] = "dumped_after_peak"
    elif mm >= 5.0:
        rec["outcome"] = "win_5x"
    elif mm >= 2.0:
        rec["outcome"] = "win_2x"
    else:
        rec["outcome"] = "open"

    # Honest sustained alive_win tracking & post-peak collapse revocation for Solana insider_onchain
    if is_sol_insider and mm >= 2.0:
        lw_ins = str(rec["lead_wallet"]).strip()
        collapsed_after_peak = bool(rec.get("dumped_after_peak") or cur_mult <= 0.50 or is_liq_rug)
        if collapsed_after_peak and not rec.get("shadow_penalized"):
            rec["shadow_penalized"] = True
            was_alive_cred = bool(rec.get("shadow_alive_credited"))
            rec["shadow_alive_credited"] = False
            pruned_now = False
            if _ALPHA_HUNTER is not None and hasattr(_ALPHA_HUNTER, "record_shadow_signal_outcome"):
                pruned_now = bool(
                    _ALPHA_HUNTER.record_shadow_signal_outcome(
                        lw_ins,
                        peak_mult=mm,
                        cur_mult=cur_mult,
                        is_rug=True,
                        revoke_alive_win=was_alive_cred,
                        count_call=not bool(rec.get("shadow_win_counted") or was_alive_cred),
                        count_win_2x=False,
                    )
                )
                rec["shadow_win_counted"] = True
            if pruned_now and _CALLOUTS is not None and hasattr(_CALLOUTS, "insider_hunter"):
                _CALLOUTS.insider_hunter.prune_wallet(lw_ins, reason="rug_after_peak")
        elif (
            not collapsed_after_peak
            and not rec.get("shadow_penalized")
            and not rec.get("shadow_alive_credited")
            and mm >= 2.5
            and elapsed_s >= 1800.0
            and cur_mult >= 0.85
        ):
            rec["shadow_alive_credited"] = True
            already_counted = bool(rec.get("shadow_win_counted"))
            rec["shadow_win_counted"] = True
            if _ALPHA_HUNTER is not None and hasattr(_ALPHA_HUNTER, "record_shadow_signal_outcome"):
                _ALPHA_HUNTER.record_shadow_signal_outcome(
                    lw_ins,
                    peak_mult=mm,
                    cur_mult=cur_mult,
                    is_rug=False,
                    count_call=not already_counted,
                    count_win_2x=not already_counted,
                )


def _export_learning_ledger() -> dict[str, dict[str, Any]]:
    items = sorted(_LEARNING_LEDGER.items(), key=lambda kv: float(kv[1].get("ts") or 0.0), reverse=True)[:_LEARNING_LEDGER_CAP]
    return {k: dict(v) for k, v in items}


def _merge_learning_ledger(cloud_data: dict[str, Any]) -> None:
    if not isinstance(cloud_data, dict):
        return
    for k, v in cloud_data.items():
        if not isinstance(v, dict) or not v.get("entry_mcap"):
            continue
        cur = _LEARNING_LEDGER.get(str(k))
        if cur is None:
            _LEARNING_LEDGER[str(k)] = dict(v)
        else:
            em = float(cur.get("entry_mcap") or v.get("entry_mcap") or 1.0)
            eff_liq = max(
                float(cur.get("peak_liq") or 0.0),
                float(v.get("peak_liq") or 0.0),
                float(cur.get("entry_liq") or 0.0),
                float(v.get("entry_liq") or 0.0),
                float(cur.get("liq_usd") or 0.0),
                float(v.get("liq_usd") or 0.0),
            )
            peak_liq_best = max(float(cur.get("peak_liq") or 0.0), float(v.get("peak_liq") or 0.0))
            if peak_liq_best > 0.0:
                cur["peak_liq"] = round(peak_liq_best, 2)
            cur_pk = float(cur.get("peak_mcap") or 0.0)
            inc_pk = float(v.get("peak_mcap") or 0.0)
            sane_cands = [em]
            for pk_c in (cur_pk, inc_pk):
                if pk_c > 0.0 and (eff_liq <= 0.0 or is_sane_mcap_for_liq(pk_c, eff_liq)):
                    sane_cands.append(pk_c)
            if v.get("sanitized_peak") and inc_pk > 0.0:
                best_pk = inc_pk
            else:
                best_pk = max(sane_cands)
            cur["peak_mcap"] = round(best_pk, 2)
            cur["max_mult"] = round(best_pk / max(em, 1.0), 2)
            if int(cur.get("msg_id") or 0) <= 0 and int(v.get("msg_id") or 0) > 0:
                cur["msg_id"] = int(v["msg_id"])
            if int(cur.get("msg_id") or 0) > 0 or int(v.get("msg_id") or 0) > 0:
                cur["shadow_only"] = False
            elif "shadow_only" not in cur and "shadow_only" in v:
                cur["shadow_only"] = bool(v.get("shadow_only"))
            if int(cur.get("thread_id") or 0) <= 0 and int(v.get("thread_id") or 0) > 0:
                cur["thread_id"] = int(v["thread_id"])
            c_min = float(cur.get("min_mcap") or 0.0)
            v_min = float(v.get("min_mcap") or 0.0)
            if c_min > 0.0 and v_min > 0.0:
                cur["min_mcap"] = round(min(c_min, v_min), 2)
            elif v_min > 0.0:
                cur["min_mcap"] = round(v_min, 2)
            for ck in ("mc_5m", "mc_15m"):
                if float(cur.get(ck) or 0.0) <= 0.0 and float(v.get(ck) or 0.0) > 0.0:
                    cur[ck] = round(float(v[ck]), 2)
            if float(cur.get("entry_liq") or 0.0) <= 0.0 and float(v.get("entry_liq") or 0.0) > 0.0:
                cur["entry_liq"] = round(float(v["entry_liq"]), 2)
            if v.get("lead_exited"):
                cur["lead_exited"] = True
            if float(v.get("updated_ts") or 0.0) > float(cur.get("updated_ts") or 0.0):
                if float(v.get("cur_mcap") or 0.0) > 0.0:
                    cur["cur_mcap"] = round(float(v["cur_mcap"]), 2)
                cur["updated_ts"] = float(v["updated_ts"])
                if v.get("outcome") in ("win_5x", "win_2x", "dumped_after_peak", "rug", "open", "closed"):
                    cur["outcome"] = v["outcome"]
    if len(_LEARNING_LEDGER) > _LEARNING_LEDGER_CAP:
        keep = sorted(_LEARNING_LEDGER.items(), key=lambda kv: float(kv[1].get("ts") or 0.0), reverse=True)[:_LEARNING_LEDGER_CAP]
        _LEARNING_LEDGER.clear()
        _LEARNING_LEDGER.update(keep)


def _reconcile_learning_ledger_outcomes(now_ts: float | None = None) -> int:
    """Reconciles stale >72h open ledger entries into rug/dumped_after_peak/win_2x/win_5x/closed."""
    now = time.time() if now_ts is None else float(now_ts)
    fixed = 0
    for rec in _LEARNING_LEDGER.values():
        if not isinstance(rec, dict):
            continue
        em = float(rec.get("entry_mcap") or 0.0)
        cm = float(rec.get("cur_mcap") or 0.0)
        if em <= 0.0 or cm <= 0.0:
            continue
        pm = max(float(rec.get("peak_mcap") or 0.0), em, cm)
        mm = max(float(rec.get("max_mult") or 0.0), pm / em)
        cur_mult = cm / em
        entry_liq = float(rec.get("entry_liq") or 0.0)
        liq = float(rec.get("liq_usd") or 0.0)
        is_liq_rug = bool(
            0.0 < liq < 2_000.0
            and (cur_mult <= 0.50 or (entry_liq >= 5_000.0 and liq <= entry_liq * 0.25))
        )
        age_s = max(0.0, now - float(rec.get("ts") or now))
        if cur_mult <= 0.25 or is_liq_rug:
            new_outcome = "rug"
        elif mm >= 2.0 and cur_mult <= 0.50:
            new_outcome = "dumped_after_peak"
        elif mm >= 5.0:
            new_outcome = "win_5x"
        elif mm >= 2.0:
            new_outcome = "win_2x"
        elif age_s >= 72 * 3600.0:
            new_outcome = "closed"
        else:
            new_outcome = "open"
        rec["peak_tier"] = "win_5x" if mm >= 5.0 else ("win_2x" if mm >= 2.0 else "sub_2x")
        if rec.get("outcome") != new_outcome:
            rec["outcome"] = new_outcome
            rec["updated_ts"] = now
            fixed += 1
    return fixed


async def _sync_social_trading_rosters(
    client: httpx.AsyncClient,
    cfg: Config | None = None,
    *,
    force: bool = False,
) -> int:
    """Refreshes live FOMO v2 REST (12h) and Pump.fun official paid-callout (6h) social-trading rosters."""
    global _LAST_FOMO_LB_SYNC_MONO, _LAST_PUMPFUN_LB_SYNC_MONO
    if _FOMO_DIR is None:
        return 0
    now_m = time.monotonic()
    total_q = 0

    fomo_key = str(getattr(cfg, "fomo_api_key", "") or "").strip() if cfg is not None else ""
    if fomo_key and (force or _LAST_FOMO_LB_SYNC_MONO <= 0.0 or (now_m - _LAST_FOMO_LB_SYNC_MONO) >= 12 * 3600.0):
        _LAST_FOMO_LB_SYNC_MONO = now_m
        fomo_entries = await fetch_fomo_social_leaders(client, fomo_key, windows=("7d", "24h"), limit=100, timeout=10.0)
        if fomo_entries:
            added_f = _FOMO_DIR.merge_social_trading_traders(fomo_entries, source="fomo_live")
            logger.info("🔥 FOMO v2 REST leaderboard sync: %d live leaders (+%d new profiles)", len(fomo_entries), added_f)
            total_q += len(fomo_entries)

    pump_key = str(getattr(cfg, "pump_api_key", "") or "").strip() if cfg is not None else ""
    if pump_key and (force or _LAST_PUMPFUN_LB_SYNC_MONO <= 0.0 or (now_m - _LAST_PUMPFUN_LB_SYNC_MONO) >= 6 * 3600.0):
        _LAST_PUMPFUN_LB_SYNC_MONO = now_m
        pf_entries = await fetch_pumpfun_social_leaders(client, pump_key, max_wallets=60, timeout=10.0)
        if pf_entries:
            added_pf = _FOMO_DIR.merge_social_trading_traders(pf_entries, source="pumpfun")
            logger.info("💊 Pump.fun paid-callouts sync: %d qualified callers (+%d new SOL wallets)", len(pf_entries), added_pf)
            total_q += len(pf_entries)

    return total_q


# One-time hints for cards that are still tracked but were lost from ledger before a74b538.
_TRACKED_LEDGER_SETUP_HINTS: dict[str, tuple[str, str, str]] = {
    "solana:4mxbhe2wsq96yb8awftalkbnj61sru69dkjqfnm5pump": ("solana", "pre_pump", ""),
    "solana:2fjmuxqnmrzymqeec11n63weqyozprmmmlpdpatqpump": ("solana", "insider_onchain", ""),
}


def _restore_missing_tracked_alerts_from_edge(
    fomo_radar: Any,
    recent_cards: list[dict[str, Any]],
) -> int:
    """Restores active <72h tracked_alerts dropped by a mid-shift cancel using Edge ledger + D1 alert_cards."""
    if fomo_radar is None or not isinstance(recent_cards, list) or not recent_cards:
        return 0
    cards_by_ca: dict[str, list[tuple[str, int, int | None]]] = {}
    for row in recent_cards:
        if not isinstance(row, dict):
            continue
        ca_l = str(row.get("ca") or "").strip().lower()
        chat_id = str(row.get("chat_id") or "").strip()
        try:
            msg_id = int(row.get("msg_id") or 0)
        except (TypeError, ValueError):
            msg_id = 0
        if not ca_l or not chat_id or msg_id <= 0:
            continue
        tid_raw = row.get("thread_id")
        tid: int | None = int(tid_raw) if tid_raw is not None and str(tid_raw).strip() != "" else None
        tlist = cards_by_ca.setdefault(ca_l, [])
        tk = (chat_id, msg_id)
        if not any((t[0], t[1]) == tk for t in tlist):
            tlist.append((chat_id, msg_id, tid))

    if not cards_by_ca:
        return 0

    now_ts = time.time()
    restored = 0
    tracked = getattr(fomo_radar, "tracked_alerts", None) or {}
    for l_rec in _LEARNING_LEDGER.values():
        if not isinstance(l_rec, dict):
            continue
        src = str(l_rec.get("source") or "").strip().lower()
        if src not in ("solana", "multichain", "xlayer_ink", "elysium"):
            continue
        al_ts = float(l_rec.get("ts") or 0.0)
        if al_ts <= 0.0 or (now_ts - al_ts) > 72 * 3600.0:
            continue
        raw_ca = str(l_rec.get("ca") or "").strip()
        ca_l = raw_ca.lower()
        if not ca_l or ca_l in tracked:
            continue
        if hasattr(fomo_radar, "is_token_muted") and fomo_radar.is_token_muted(raw_ca):
            continue
        targets = cards_by_ca.get(ca_l)
        if not targets:
            continue
        entry_mc = float(l_rec.get("entry_mcap") or 0.0)
        if entry_mc <= 0.0:
            continue
        peak_mc = max(entry_mc, float(l_rec.get("peak_mcap") or entry_mc))
        chain = str(l_rec.get("chain") or ("solana" if src == "solana" else ("xlayer" if src == "xlayer_ink" else "elysium"))).strip().lower()
        whales = int(l_rec.get("whales") or 1)
        fomo_radar.register_alert_for_exit_tracking(
            token_address=raw_ca,
            symbol=str(l_rec.get("symbol") or "TOKEN").strip().lstrip("$"),
            entry_mcap=entry_mc,
            targets=targets,
            buyer_wallet=str(l_rec.get("lead_wallet") or "").strip(),
            handle=str(l_rec.get("lead") or "").strip(),
            chain=chain,
            alpha_score=int(l_rec.get("alpha") or 0),
            setup=str(l_rec.get("setup") or "").strip().lower(),
            source=src,
            lead=str(l_rec.get("lead") or "").strip(),
            is_solo_entry=(whales <= 1),
        )
        rec_new = fomo_radar.tracked_alerts.get(ca_l)
        if isinstance(rec_new, dict):
            rec_new["peak_mcap"] = max(float(rec_new.get("peak_mcap") or 0.0), peak_mc)
            rec_new["alerted_at_ts"] = al_ts
        restored += 1
    if restored:
        fomo_radar._dirty = True
    return restored


def _backfill_learning_ledger_from_tracked(fomo_radar: Any) -> int:
    """Restore ledger rows for still-tracked cards that never survived handover."""
    if fomo_radar is None:
        return 0
    restored = 0
    tracked = getattr(fomo_radar, "tracked_alerts", None) or {}
    for ca, rec in list(tracked.items()):
        if not isinstance(rec, dict):
            continue
        chain = str(rec.get("chain") or "").strip().lower()
        raw_ca = str(rec.get("raw_address") or ca).strip()
        ca_l = str(ca or raw_ca).strip().lower()
        if not chain or not ca_l:
            continue
        key = f"{chain}:{ca_l}"
        entry = float(rec.get("entry_mcap") or 0.0)
        peak = float(rec.get("peak_mcap") or entry or 0.0)
        if entry <= 0.0:
            continue
        hint = _TRACKED_LEDGER_SETUP_HINTS.get(key)
        setup = str(rec.get("setup") or (hint[1] if hint else "") or "tracked_backfill").strip().lower()
        source = str(rec.get("source") or (hint[0] if hint else "") or _topic_slot_for_chain(chain)).strip().lower()
        lead = str(rec.get("lead") or "").strip()
        if key not in _LEARNING_LEDGER:
            ts = float(rec.get("alerted_at_ts") or time.time())
            _LEARNING_LEDGER[key] = {
                "ts": ts,
                "updated_ts": ts,
                "chain": chain,
                "ca": raw_ca,
                "symbol": str(rec.get("symbol") or "TOKEN").strip().lstrip("$")[:24],
                "source": source,
                "setup": setup,
                "entry_mcap": round(entry, 2),
                "cur_mcap": 0.0,
                "peak_mcap": round(peak, 2),
                "max_mult": round((peak / entry) if entry > 0 else 1.0, 2),
                "liq_usd": 0.0,
                "alpha": int(rec.get("alpha_score") or 0),
                "whales": 1,
                "lead": lead[:32],
                "outcome": "open",
            }
            restored += 1
        else:
            # Item #16: never stamp cur_mcap=peak or mc_5m=peak during boot backfill — only restore higher peak
            existing = _LEARNING_LEDGER[key]
            prev_pk = float(existing.get("peak_mcap") or 0.0)
            if peak > prev_pk and entry > 0.0:
                existing["peak_mcap"] = round(peak, 2)
                existing["max_mult"] = round(peak / entry, 2)
    if len(_LEARNING_LEDGER) > _LEARNING_LEDGER_CAP:
        keep = sorted(_LEARNING_LEDGER.items(), key=lambda kv: float(kv[1].get("ts") or 0.0), reverse=True)[:_LEARNING_LEDGER_CAP]
        _LEARNING_LEDGER.clear()
        _LEARNING_LEDGER.update(keep)
    return restored


def _build_dedup_kv_payload(fomo_radar: Any) -> dict[str, Any]:
    """Build the EDGE_KV dedup_state snapshot. Always include learning_ledger so a replace cannot drop it."""
    dedup_kv: dict[str, Any] = {}
    if _MACRO_RADARS is not None and hasattr(_MACRO_RADARS, "export_dedup_state"):
        dedup_kv["macro"] = _MACRO_RADARS.export_dedup_state()
    if fomo_radar is not None and hasattr(fomo_radar, "export_dedup_state"):
        dedup_kv["fomo"] = fomo_radar.export_dedup_state()
    if _CALLOUTS is not None and hasattr(_CALLOUTS, "export_dedup_state"):
        dedup_kv["callouts"] = _CALLOUTS.export_dedup_state()
    dedup_kv["watchdog"] = dict(_WATCHDOG_PERSIST)
    dedup_kv["telemetry"] = _export_stream_telemetry()
    recent_m = export_recent_sent_msgs()
    if recent_m:
        dedup_kv["recent_msgs"] = recent_m
    now_ap = time.time()
    dedup_kv["apex_seen"] = {
        str(k): round(float(v), 1)
        for k, v in list(_APEX_MIRROR_SEEN.items())[-200:]
        if (now_ap - float(v or 0.0)) <= 12 * 3600.0
    }
    dedup_kv["learning_ledger"] = _export_learning_ledger()
    dedup_kv["pre_chart"] = _PRE_CHART.export_state()
    dedup_kv["paper_trader"] = _PAPER_TRADER.export_state()
    _dig_candidates = [str(getattr(_TRADER_STATS, "last_digest_day", "") or ""), *sorted(_DIGEST_SENT_DAYS_MEM)]
    dedup_kv["last_digest_day"] = max((d for d in _dig_candidates if d), default="")
    return dedup_kv


async def _persist_dedup_state_now(client: Any, fomo_radar: Any) -> bool:
    """Await a final ledger+dedup sync (used on session shutdown / handover)."""
    if _CLOUD_BRIDGE is None or not getattr(_CLOUD_BRIDGE, "is_enabled", False):
        return False
    try:
        dedup_kv = _build_dedup_kv_payload(fomo_radar)
        return bool(await _CLOUD_BRIDGE.push_sync(client, kv={"dedup_state": dedup_kv}))
    except Exception as exc:
        logger.debug("Dedup/ledger persist error: %s", _redact_secrets(exc))
        return False


def _export_stream_telemetry() -> dict[str, Any]:
    """Компактный снимок телеметрии потоков для EDGE_KV (без записей в D1)."""
    return {
        "started_at": _TELEMETRY_STARTED_AT,
        "bucket_ts": int(time.time() // 600) * 600,
        "counts": {k: dict(v) for k, v in _STREAM_TELEMETRY.items()},
        "streams": {
            name: {
                "ok": bool(rec.get("connected")),
                "quiet_s": (int(rec.get("quiet_sec") or 0) // 60) * 60,
                "err": str(rec.get("last_err") or "")[:60],
            }
            for name, rec in _STREAM_HEALTH.items()
            if str(name) != "fomo_ws"
        },
    }


def _maybe_log_telemetry() -> None:
    """Раз в 30 минут пишет одну компактную строку со статистикой потоков в лог Actions."""
    global _LAST_TELEMETRY_LOG_MONO
    now_m = time.monotonic()
    if (now_m - _LAST_TELEMETRY_LOG_MONO) < 1800.0:
        return
    _LAST_TELEMETRY_LOG_MONO = now_m
    bad_streams = [
        f"{name}({'err=' + str(rec.get('last_err') or 'down')[:30] if not rec.get('connected') else 'quiet=' + str(int(rec.get('quiet_sec') or 0)) + 's'})"
        for name, rec in _STREAM_HEALTH.items()
        if (not rec.get("connected")) or float(rec.get("quiet_sec") or 0.0) >= 600.0
    ]
    def _fmt_bucket(bname: str) -> str:
        d = _STREAM_TELEMETRY.get(bname) or {}
        if not d:
            return "0"
        return ",".join(f"{k}={v}" for k, v in sorted(d.items()))
    drop_s = _fmt_bucket("evm_wss_drop")
    logger.info(
        "📡 Telemetry (30m): evm_raw[%s] | evm_ev[%s]%s | helius[%s] | alerts[%s]%s",
        _fmt_bucket("evm_wss_raw"),
        _fmt_bucket("evm_wss_ev"),
        f" | evm_drop[{drop_s}]" if drop_s != "0" else "",
        _fmt_bucket("helius_ws"),
        _fmt_bucket("alerts_sent"),
        f" | warn=[{', '.join(bad_streams)}]" if bad_streams else "",
    )


async def _check_stream_watchdogs(client: httpx.AsyncClient, cfg: Config) -> None:
    """Раз в 60с проверяет обрыв любого живого WSS (helius_ws / evm_wss_*) >15м."""
    global _LAST_STREAM_WATCHDOG_MONO
    now_m = time.monotonic()
    if (now_m - _LAST_STREAM_WATCHDOG_MONO) < 60.0:
        return
    _LAST_STREAM_WATCHDOG_MONO = now_m

    for name, rec in list(_STREAM_HEALTH.items()):
        if str(name) == "fomo_ws":
            continue
        connected = bool(rec.get("connected"))
        quiet_s = float(rec.get("quiet_sec") or 0.0)
        healthy_since = float(rec.get("healthy_since") or 0.0)
        last_alert = float(rec.get("last_alert_mono") or 0.0)

        # Reset cooldown after 5+ min of sustained recovery
        if connected and quiet_s < 600.0 and healthy_since > 0.0 and (now_m - healthy_since) >= 300.0:
            rec["last_alert_mono"] = 0.0
            continue

        if last_alert > 0.0 and (now_m - last_alert) < 6 * 3600.0:
            continue

        if not connected:
            disc_since = float(rec.get("disconnected_since") or 0.0)
            if disc_since > 0.0 and (now_m - disc_since) >= 900.0:
                mins = int((now_m - disc_since) // 60)
                err_txt = html.escape(str(rec.get("last_err") or "connection lost"))
                rec["last_alert_mono"] = now_m
                await send_telegram_message(
                    client,
                    cfg,
                    (
                        f"{_ui_emoji('alert')} <b>Watchdog:</b> stream <code>{html.escape(name)}</code> "
                        f"disconnected for <b>{mins}m</b> (<i>{err_txt}</i>). Reconnecting automatically."
                    ),
                    chat_id=cfg.telegram_chat_id,
                    disable_notification=True,
                )




async def process_alpha_hunter(
    client: httpx.AsyncClient,
    cfg: Config,
    stats: BotRuntimeStats,
) -> None:
    """Фоновый цикл AlphaHunter: учится на выживших ракетах Solana (Shadow Smart)."""
    global _LAST_ALPHA_SCAN_MONO
    if stats.paused or _ALPHA_HUNTER is None or not cfg.helius_api_key:
        return

    now_mono = time.monotonic()
    if now_mono - _LAST_ALPHA_SCAN_MONO < 600.0 or _TRADER_STATS is None:
        return
    _LAST_ALPHA_SCAN_MONO = now_mono

    sol_to_analyze: list[tuple[str, str, float, float]] = []
    for item in _TRADER_STATS.recent_closed:
        ch_i = str(item.get("chain_id") or "").lower()
        ca = str(item.get("token_address") or "").lower()
        raw_ca = str(item.get("raw_address") or item.get("token_address") or "").strip()
        sym_c = str(item.get("symbol") or "TOKEN")
        if ch_i != "solana" or not ca or is_ignored_token(raw_ca, sym_c):
            continue
        pm = float(item.get("peak_mult") or 0.0)
        pk = float(item.get("peak_mcap") or 0.0)
        last_liq_c = float(item.get("last_liq") or 0.0)
        last_mc_c = float(item.get("last_mcap") or 0.0)
        if (
            ca not in _ALPHA_HUNTER.sol_analyzed_winners
            and not item.get("is_rug")
            and pm >= 4.0
            and pk >= 250_000.0
            and last_liq_c >= 20_000.0
            and last_mc_c >= max(100_000.0, pk * 0.35)
        ):
            sol_to_analyze.append((raw_ca, sym_c, pk, pm))

    for tr in _TRADER_STATS.active_trades.values():
        ch_t = str(tr.get("chain_id") or "").lower()
        ca = str(tr.get("token_address") or "").lower()
        raw_ca = str(tr.get("raw_address") or tr.get("token_address") or "").strip()
        sym_a = str(tr.get("symbol") or "TOKEN")
        if ch_t != "solana" or not ca or is_ignored_token(raw_ca, sym_a):
            continue
        pk = float(tr.get("peak_mcap") or 0.0)
        es = list((tr.get("entries") or {}).values())
        em = min((float(e.get("entry_mcap") or 0.0) for e in es if float(e.get("entry_mcap") or 0.0) > 0), default=0.0)
        pm = (pk / em) if em > 0 else 0.0
        last_liq_t = float(tr.get("last_liq") or 0.0)
        last_mc_t = float(tr.get("last_mcap") or 0.0)
        if (
            ca not in _ALPHA_HUNTER.sol_analyzed_winners
            and not tr.get("is_rug")
            and pm >= 4.0
            and pk >= 250_000.0
            and last_liq_t >= 20_000.0
            and last_mc_t >= max(100_000.0, pk * 0.35)
        ):
            sol_to_analyze.append((raw_ca, sym_a, pk, pm))

    on_win_cb = _make_on_winner_cb(client, cfg)
    for s_mint, s_sym, s_pk, s_pm in sol_to_analyze[:2]:
        _spawn_bg(_ALPHA_HUNTER.analyze_solana_winner_token(client, s_mint, s_sym, s_pk, s_pm, cfg.helius_api_key, _FOMO_DIR, on_winner_analyzed=on_win_cb))


def _is_clean_swing_trader(handle: str, chain: str) -> bool:
    """High-WR FOMO / Clean Swing eligibility: pinned VIPs, ultra/vip, 2/2+ proven non-fade traders, or top-PnL verified FOMO KOLs."""
    h = str(handle or "").strip().lstrip("@")
    hl = h.lower()
    if not hl or hl.startswith("shadow "):
        return False
    if _GROUP_UI is not None and _GROUP_UI.is_trader_muted(hl):
        return False
    if _CALLOUTS is not None:
        if hasattr(_CALLOUTS, "is_auto_kicked") and _CALLOUTS.is_auto_kicked(hl):
            return False
        if hl in (getattr(_CALLOUTS, "pinned_vips", None) or set()):
            if _TRADER_STATS is not None and hasattr(_TRADER_STATS, "is_cross_chain_fade") and _TRADER_STATS.is_cross_chain_fade(hl):
                return False
            return True
    if _TRADER_STATS is None:
        return False
    if hasattr(_TRADER_STATS, "is_cross_chain_fade") and _TRADER_STATS.is_cross_chain_fade(hl):
        return False
    ch_l = str(chain or "").strip().lower()
    prof = (_FOMO_DIR.by_handle or {}).get(hl) if _FOMO_DIR is not None else None
    t = _TRADER_STATS.get_tier(h, set(), set(), chain_id=ch_l, fomo_profile=prof)
    if t == "muted":
        return False
    if t in ("ultra", "vip"):
        return True
    rec: dict[str, Any] | None = None
    if ch_l == "solana":
        sol_map = getattr(_TRADER_STATS, "sol_traders", None) or {}
        if isinstance(sol_map.get(hl), dict):
            rec = sol_map.get(hl)
    else:
        if hasattr(_TRADER_STATS, "_resolve_combined_rec"):
            rec = _TRADER_STATS._resolve_combined_rec(hl, ch_l)
        if not isinstance(rec, dict):
            ch_map = (getattr(_TRADER_STATS, "evm_chain_traders", None) or {}).get(ch_l) or {}
            if isinstance(ch_map.get(hl), dict):
                rec = ch_map.get(hl)
    if isinstance(rec, dict):
        n_c = int(rec.get("total_calls") or 0)
        w2_c = int(rec.get("wins_2x") or 0)
        rg_c = int(rec.get("rugs") or 0)
        avg_m = (float(rec.get("sum_peak_mult") or 0.0) / n_c) if n_c > 0 else 0.0
        if n_c >= 3 and (rg_c / n_c) <= 0.25 and (
            (w2_c / n_c) >= 0.33
            or (w2_c >= 2 and avg_m >= 2.0)
            or (w2_c >= 1 and rg_c == 0 and avg_m >= 2.8)
        ):
            return True
        if n_c == 2 and w2_c == 2 and rg_c == 0 and avg_m >= 2.0:
            return True
    if (
        isinstance(prof, dict)
        and bool(prof.get("fomo_verified"))
        and (float(prof.get("pnl_7d") or 0.0) >= 35_000.0 or float(prof.get("pnl_30d") or 0.0) >= 75_000.0)
    ):
        if not isinstance(rec, dict) or int(rec.get("total_calls") or 0) < 2:
            return True
        n_p = int(rec.get("total_calls") or 0)
        w2_p = int(rec.get("wins_2x") or 0)
        rg_p = int(rec.get("rugs") or 0)
        if (rg_p / n_p) <= 0.20 and (n_p < 4 or (w2_p / n_p) >= 0.25):
            return True
    return False


def _get_sol_tier(handle: str) -> str:
    h = str(handle or "").strip()
    if not h or h.lower().startswith("shadow "):
        return "normal"
    if _GROUP_UI is not None and _GROUP_UI.is_trader_muted(h):
        return "muted"
    if _TRADER_STATS is None:
        return "normal"
    prof = _FOMO_DIR.by_handle.get(h.lower().lstrip("@")) if _FOMO_DIR is not None else None
    return _TRADER_STATS.get_tier(h, set(), set(), chain_id="solana", fomo_profile=prof)


def _is_sol_ultra_handle(handle: str) -> bool:
    return _get_sol_tier(handle) == "ultra"






def _is_sol_muted_handle(handle: str) -> bool:
    return is_blocked_kol_handle(handle) or _get_sol_tier(handle) == "muted"


async def _send_solana_alert_card(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
    *,
    mint: str,
    best_pair: dict[str, Any],
    sym_raw: str,
    mcap: Any,
    mcap_val: float,
    liq_usd: float,
    age_min: float | None,
    snap: dict[str, Any],
    title_line: str,
    subtitle_line: str = "",
    buyers_items: dict[str, float] | None = None,
    lead_handle: str = "",
    rugger_meta: dict[str, Any] | None = None,
    disable_notification: bool = False,
    milestone_code: int = 1,
    pre_rendered_chart: bytes | None = None,
    alpha_score: int = 0,
    catalyst: str = "",
    pre_chart: str = "",
    entry_plan: str = "",
    setup: str = "",
    source: str = "solana",
    lead_wallet: str = "",
    buyers_wallets_map: dict[str, str] | None = None,
    is_solo_entry: bool = False,
    conviction_line: str = "",
    whale_entry_mcap: float = 0.0,
    whale_entry_ts: float = 0.0,
) -> list[tuple[str, int, int | None]]:
    """Единый рендерер и отправитель Pro-Terminal карточки Solana (GOD CONFLUENCE / EARLY COMBO / CLEAN MIGRATION)."""
    t_key = mint.lower()
    vol_h1 = (best_pair.get("volume") or {}).get("h1")
    vol_m5 = (best_pair.get("volume") or {}).get("m5")
    pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
    pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
    links = extract_links({}, best_pair)
    buys, sells, buys_pct = extract_buys_sells(best_pair, age_min)
    sec_line = format_sec_compact(snap)

    is_combo_sol = bool(buyers_items and len(buyers_items) >= 2)
    head_lines: list[str] = [title_line]
    if subtitle_line:
        if is_combo_sol:
            if "\n🏆 " in subtitle_line:
                head_lines.append("🏆 " + subtitle_line.split("\n🏆 ", 1)[1])
        else:
            head_lines.append(subtitle_line)
    if rugger_meta is not None:
        r_cnt = int(rugger_meta.get("count") or 2)
        head_lines.append(f"🚨 <b>SERIAL RUGGER</b> <i>({r_cnt} rugs)</i>")

    if is_combo_sol and buyers_items:
        total_u = sum(buyers_items.values())
        ranked_b = sorted(buyers_items.items(), key=lambda x: x[1], reverse=True)
        lead_key = str(lead_handle or "").strip().lower().lstrip("@")
        lead_chosen = next((h for h, _ in ranked_b if h.strip().lower().lstrip("@") == lead_key), ranked_b[0][0])
        b_items: list[str] = []
        rev_bw_sol: dict[str, str] = {}
        for wk_s, hv_s in (buyers_wallets_map or {}).items():
            if wk_s and hv_s:
                rev_bw_sol[str(hv_s).strip().lower().lstrip("@")] = str(wk_s).strip()
        for h, u in ranked_b[:8]:
            b_badge = _TRADER_STATS.format_trader_edge_badge(h, chain_id="solana", buy_usd=float(u or 0.0)) if _TRADER_STATS else ""
            b_lbl = f" <i>({b_badge})</i>" if b_badge else ""
            is_lead_b = h == lead_chosen
            h_k = h.strip().lower().lstrip("@")
            w_hint = (lead_wallet if is_lead_b and lead_wallet else "") or rev_bw_sol.get(h_k, "")
            b_items.append(
                f"{_buyer_links(h, chain='solana', wallet=w_hint, bold=is_lead_b, include_wallet_links=is_lead_b, token_ca=mint)}{b_lbl} {format_usd(u)}"
            )
        if len(ranked_b) >= 4:
            p_lines = [" · ".join(b_items[j : j + 2]) for j in range(0, len(b_items), 2)]
            if len(ranked_b) > 8:
                p_lines.append(f"<i>+{len(ranked_b) - 8} more</i>")
            head_lines.append(
                f"<blockquote expandable><b>In {format_usd(total_u)} ({len(ranked_b)} whales)</b>\n"
                + "\n".join(p_lines)
                + "</blockquote>"
            )
        else:
            head_lines.append(
                f"↳ <b>{format_usd(total_u)}</b> · " + " · ".join(b_items)
            )

    if conviction_line:
        head_lines.append(conviction_line)
    head_lines.append(
        build_metrics_blockquote(
            mcap,
            liq_usd,
            vol_h1,
            pc_m5,
            pc_h1,
            age_min,
            sec_text=sec_line,
            buys=buys,
            sells=sells,
            buys_pct=buys_pct,
            vol_m5=vol_m5,
            catalyst="",
            pre_chart="",
            entry_plan="",
        )
    )
    links_sol = dict(links)
    tw_url_sol = links_sol.get("twitter", "")
    dex_url = str(best_pair.get("url") or f"https://dexscreener.com/solana/{mint}")
    solscan_url = f"https://solscan.io/token/{mint}"
    markup = build_pro_keyboard(
        cfg=cfg,
        token_address=mint,
        dex_url=dex_url,
        tx_url=solscan_url,
        cur_mcap=mcap,
        entry_mcap=mcap_val,
        topic_slot="solana",
        handle=lead_handle,
        tx_label="Solscan",
        chain="solana",
    )
    if pre_rendered_chart is not None:
        chart_png = pre_rendered_chart
        if tw_url_sol and not await verify_twitter_url(client, tw_url_sol):
            links_sol.pop("twitter", None)
    elif tw_url_sol:
        chart_png, tw_ok_sol = await asyncio.gather(
            _render_live_chart_for_pair(
                client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct, network="solana",
                whale_entry_ts=whale_entry_ts, whale_entry_mcap=whale_entry_mcap,
            ),
            verify_twitter_url(client, tw_url_sol),
        )
        if not tw_ok_sol:
            links_sol.pop("twitter", None)
    else:
        chart_png = await _render_live_chart_for_pair(
            client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct, network="solana",
            whale_entry_ts=whale_entry_ts, whale_entry_mcap=whale_entry_mcap,
        )
    soc_s = format_socials_inline(links_sol)
    if soc_s:
        head_lines.append(soc_s)
    head_lines.append(f"<code>{html.escape(mint)}</code>")
    targets = await broadcast_alert(
        client,
        cfg,
        "solana",
        "\n".join(head_lines),
        markup,
        photo_bytes=chart_png,
        disable_notification=disable_notification,
        meta={"entry_mcap": mcap_val, "ca": mint, "chain": "solana"},
    )
    if targets:
        sent_ms = fomo_radar.alerted_milestones.setdefault(t_key, set())
        sent_ms.add(int(milestone_code))
        if int(milestone_code) >= 2:
            fomo_radar.last_combo_ts[t_key] = time.time()
        stats.alerts_sent += 1
        fomo_radar.mark_token_activity(mint, is_mature=_is_mature_token(mcap_val, age_min))
        eff_sol_bw = buyers_wallets_map or _resolve_buyers_wallets_map(
            "solana", buyers_items or ([lead_handle] if lead_handle else []), lead_handle, lead_wallet
        )
        eff_lead_w = lead_wallet or next(iter(eff_sol_bw.keys()), "")
        fomo_radar.register_alert_for_exit_tracking(
            token_address=mint,
            symbol=sym_raw,
            entry_mcap=mcap_val,
            targets=targets,
            buyer_wallet=eff_lead_w,
            handle=lead_handle,
            pool_address=str(best_pair.get("pairAddress") or ""),
            chain="solana",
            creator_wallet=str(snap.get("creator") or ""),
            initial_creator_pct=float(snap.get("creator_pct") or 0.0),
            total_supply_raw=int(snap.get("total_supply_raw") or 0),
            alpha_score=int(alpha_score or 0),
            setup=setup,
            source=source or "solana",
            lead=lead_handle,
            buyers_wallets_map=eff_sol_bw,
            is_solo_entry=bool(is_solo_entry or not buyers_items or len(buyers_items) <= 1),
            entry_liq=liq_usd,
            whale_entry_mcap=whale_entry_mcap,
            whale_entry_ts=whale_entry_ts,
        )
        rec_saved = fomo_radar.tracked_alerts.get(t_key)
        if rec_saved is not None and sec_line:
            rec_saved["sec_text"] = sec_line
            fomo_radar.save_state()
        if _TRADER_STATS is not None and mcap_val > 0:
            _TRADER_STATS.mark_alerted(
                "solana", mint, sym_raw, mcap_val, alert_liq=liq_usd, alpha_score=int(alpha_score or 0)
            )
        if snap and snap.get("ok"):
            _SNAP_CACHE[t_key] = (time.monotonic(), snap)
            _prune_lru(_SNAP_CACHE, max_size=300, drop=80)
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                hld_bq = build_holders_blockquote(snap, mint, chain="solana")
                _spawn_bg(_CLOUD_BRIDGE.push_sync(client, snapshots=[{"ca": t_key, "holders_html": hld_bq}]))
    return targets


async def _handle_solana_ws_event(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
    ev: dict[str, Any],
) -> None:
    """
    Фаза 2 Solana-сканера (FOMO WS + Helius анти-бандл + DEX Paid + раздельный SOL-мозг):
    - GOD CONFLUENCE: свежая миграция + DEX Paid + 1+ SOL-VIP (или 2+ не-мут китов);
    - EARLY SOL VIP / COMBO: 2+ VIP / 3+ не-мут китов от $45K MC ($300K+ для mature);
    - THESIS реплаи к уже алертованным монетам;
    - Вторая Волна на откате -35%..-65% и тихие/громкие выходы китов (WHALE / MASS EXIT).
    """
    alert_type = str(ev.get("alert_type") or "")
    handle = str(ev.get("trader") or "").strip().lstrip("@")
    mint = str(ev.get("token_address") or "").strip()
    t_key = mint.lower()
    sym_hint = str(ev.get("token") or "TOKEN").strip().lstrip("$")
    usd_val = float(ev.get("usd_value") or 0.0)
    thesis_text = str(ev.get("thesis_text") or "").strip()
    ev_source = str(ev.get("source") or "onchain")

    if not handle or not mint or is_ignored_token(mint, sym_hint) or fomo_radar.is_token_muted(mint):
        return

    h_low = handle.lower()
    is_sol_muted = _is_sol_muted_handle(handle)

    # ── SOLANA THESIS (тихий реплай к алерту ИЛИ строгая карточка от VIP/кита) ──

    # ── SOLANA LEAD EXIT (solo cards) & MASS EXIT (2+ combo cards) ──────────
    if alert_type == "sell":
        is_xfer_out = bool(ev.get("transfer_out"))
        moved_pct_ev = float(ev.get("moved_pct") or 0.0)
        # Immediately flag pre-alert exits before awaiting lock so 60s incubators catch live dumps
        if usd_val >= 150.0 or (is_xfer_out and moved_pct_ev >= 50.0):
            fomo_radar.record_pre_alert_exit(t_key, handle)
            _ev_w_pre_fast = str(ev.get("wallet") or "").strip().lower()
            if _ev_w_pre_fast:
                fomo_radar.record_pre_alert_exit(t_key, _ev_w_pre_fast)
        async with _get_token_lock(t_key):
            if not is_xfer_out and fomo_radar.is_cross_source_duplicate("solana", "sell", handle, t_key, ev_source, window_sec=90.0):
                return
            if usd_val >= 150.0 or (is_xfer_out and moved_pct_ev >= 50.0):
                fomo_radar.record_pre_alert_exit(t_key, handle)
                ev_w_pre = str(ev.get("wallet") or "").strip().lower()
                if ev_w_pre:
                    fomo_radar.record_pre_alert_exit(t_key, ev_w_pre)
            rec = fomo_radar.tracked_alerts.get(t_key)
            if rec is None or not rec.get("targets") or str(rec.get("chain") or "") != "solana":
                return
            if not is_xfer_out and usd_val < 250.0:
                return
            if is_xfer_out and moved_pct_ev < 50.0:
                return
            init_buyers = rec.get("initial_buyers") or set()
            buyers_map = fomo_radar.token_buyers.get(t_key) or {}
            bw_map_rec = rec.get("buyers_wallets") or {}
            ev_w_sell_low = str(ev.get("wallet") or "").strip().lower()
            lead_low = str(rec.get("lead") or "").strip().lower().lstrip("@")
            matched_buyer = (
                h_low in init_buyers
                or any(k.lower() == h_low for k in buyers_map.keys())
                or (bool(ev_w_sell_low) and ev_w_sell_low in bw_map_rec)
                or (bool(lead_low) and h_low == lead_low)
            )
            if not matched_buyer:
                return
            now_ts = time.time()
            card_age_s = now_ts - float(rec.get("alerted_at_ts") or now_ts)
            gmgn_sol_u = html.escape(format_gmgn_token_url("solana", mint), quote=True)
            sold_pct_raw = ev.get("sold_pct")
            sold_pct_ev = float(sold_pct_raw) if sold_pct_raw is not None else None
            rem_pct_raw = ev.get("remaining_pct")
            rem_pct_ev = float(rem_pct_raw) if rem_pct_raw is not None else max(0.0, 100.0 - float(sold_pct_ev or 100.0))
            if not is_xfer_out and sold_pct_ev is not None and 30.0 <= sold_pct_ev < 70.0 and usd_val >= 250.0:
                if card_age_s > 3 * 3600.0:
                    return
                trim_key = ev_w_sell_low or h_low
                trim_map = rec.setdefault("lead_trim_ts", {})
                if (now_ts - float(trim_map.get(trim_key) or 0.0)) >= 1200.0:
                    trim_map[trim_key] = now_ts
                    cur_mc_tr = 0.0
                    tdata_tr = await request_json_safe(client, "GET", DEX_TOKENS_URL.format(address=mint), timeout=6.0, max_retries=0)
                    pairs_tr = (tdata_tr or {}).get("pairs") if isinstance(tdata_tr, dict) else None
                    if isinstance(pairs_tr, list) and pairs_tr:
                        bp_tr = select_best_pair(pairs_tr, "solana", mint)
                        if bp_tr:
                            cur_mc_tr = float(bp_tr.get("marketCap") or bp_tr.get("fdv") or 0.0)
                    sym_tr = html.escape(str(rec.get("symbol") or sym_hint))
                    delta_tr, _ = _format_mc_delta(cur_mc_tr, float(rec.get("entry_mcap") or 0.0))
                    mult_tr = f" (<b>{delta_tr}</b>)" if delta_tr else ""
                    lbl_tr_h = handle.replace("🕵️", "").strip() or handle
                    seller_tr = (
                        f'<a href="{html.escape(explorer_address_url("solana", str(ev.get("wallet") or "")), quote=True)}"><b>{html.escape(lbl_tr_h)}</b></a>'
                        if (handle.startswith("Shadow ") or handle.startswith("🕵️ ")) and ev.get("wallet")
                        else _buyer_links(handle, chain="solana", wallet=str(ev.get("wallet") or ""), bold=True)
                    )
                    trim_lbl = "SOLD HALF" if 40.0 <= sold_pct_ev <= 60.0 else f"SOLD {sold_pct_ev:.0f}%"
                    if _TRADER_STATS is not None:
                        _TRADER_STATS.record_exit("solana", mint, handle, cur_mc_tr, exit_ts=now_ts, is_full_exit=False)
                    mc_bit_tr = f" · <code>MC {format_usd(cur_mc_tr)}</code>{mult_tr}" if cur_mc_tr > 0 else ""
                    trim_txt = f'🟠 <b>{trim_lbl}</b> · <a href="{gmgn_sol_u}">${sym_tr}</a> · <code>-{format_usd(usd_val)} · {rem_pct_ev:.0f}% left</code> · {seller_tr}{mc_bit_tr}'
                    rec["last_exit_push_ts"] = now_ts
                    fomo_radar.save_state()
                    for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, mint, rec.get("targets")):
                        await send_telegram_message(
                            client,
                            cfg,
                            trim_txt,
                            chat_id=t_chat,
                            reply_to_message_id=t_reply_id,
                            message_thread_id=t_thread_id,
                            disable_notification=True,
                        )
                    logger.info("🟠 Solana %s: %s -> $%s (-%.0f%%, left %.0f%%)", trim_lbl, handle, rec.get("symbol") or sym_hint, sold_pct_ev, rem_pct_ev)
                return
            exited_set = rec.setdefault("exited_handles", set())
            if h_low in exited_set:
                return
            exited_set.add(h_low)
            rec.setdefault("exited_usd", {})[handle] = usd_val
            raw_ex_ts = rec.get("exit_events_ts") or []
            ex_wave: list[list[Any]] = []
            for it in raw_ex_ts:
                if isinstance(it, list) and len(it) >= 3:
                    if (now_ts - float(it[0])) <= 900.0:
                        ex_wave.append(it)
                elif isinstance(it, (int, float)) and (now_ts - float(it)) <= 900.0:
                    ex_wave.append([float(it), "", 0.0])
            ex_wave.append([now_ts, handle, round(usd_val, 1)])
            rec["exit_events_ts"] = ex_wave[-20:]

            is_mass = (
                not is_xfer_out
                and len(ex_wave) >= 2
                and (now_ts - float(rec.get("mass_exit_alerted_at") or 0.0)) >= 900.0
            )
            is_solo_card = bool(rec.get("is_solo_entry")) or len(init_buyers) <= 1
            is_lead_seller = (not lead_low) or h_low == lead_low or (bool(ev_w_sell_low) and ev_w_sell_low in bw_map_rec) or h_low in init_buyers
            if not is_mass:
                if (
                    (is_xfer_out or is_solo_card)
                    and is_lead_seller
                    and (usd_val >= 300.0 or (is_xfer_out and moved_pct_ev >= 50.0))
                    and not rec.get("lead_exit_alerted")
                    and t_key not in getattr(fomo_radar, "lead_exit_alerted_set", set())
                ):
                    rec["lead_exit_alerted"] = True
                    le_set_s = getattr(fomo_radar, "lead_exit_alerted_set", None)
                    if le_set_s is None:
                        le_set_s = set()
                        fomo_radar.lead_exit_alerted_set = le_set_s
                    le_set_s.add(t_key)
                    _mark_learning_lead_exit("solana", mint)
                    if (
                        str(rec.get("setup") or "") in ("insider_onchain", "shadow_swing_combo")
                        and card_age_s <= 1800.0
                        and ev_w_sell_low
                    ):
                        pruned_fe = False
                        if _ALPHA_HUNTER is not None and hasattr(_ALPHA_HUNTER, "record_shadow_signal_outcome"):
                            pruned_fe = bool(_ALPHA_HUNTER.record_shadow_signal_outcome(ev_w_sell_low, fast_exit=True))
                        if pruned_fe and _CALLOUTS is not None and hasattr(_CALLOUTS, "insider_hunter"):
                            _CALLOUTS.insider_hunter.prune_wallet(ev_w_sell_low, reason="fast_flip")
                    if card_age_s > 12 * 3600.0:
                        fomo_radar.save_state()
                        return
                    cur_mc_le = 0.0
                    tdata_le = await request_json_safe(client, "GET", DEX_TOKENS_URL.format(address=mint), timeout=6.0, max_retries=0)
                    pairs_le = (tdata_le or {}).get("pairs") if isinstance(tdata_le, dict) else None
                    if isinstance(pairs_le, list) and pairs_le:
                        bp_le = select_best_pair(pairs_le, "solana", mint)
                        if bp_le:
                            cur_mc_le = float(bp_le.get("marketCap") or bp_le.get("fdv") or 0.0)
                    sym_le = html.escape(str(rec.get("symbol") or sym_hint))
                    if _TRADER_STATS is not None:
                        _TRADER_STATS.record_exit("solana", mint, handle, cur_mc_le, exit_ts=now_ts, is_full_exit=True)
                    entry_mc_le = float(rec.get("entry_mcap") or 0.0)
                    delta_le, _ = _format_mc_delta(cur_mc_le, entry_mc_le)
                    mult_le = f" (<b>{delta_le}</b>)" if delta_le else ""
                    mc_bit_le = f" · <code>MC {format_usd(cur_mc_le)}</code>{mult_le}" if cur_mc_le > 0 else ""
                    lbl_le_h = handle.replace("🕵️", "").strip() or handle
                    seller_disp = (
                        f'<a href="{html.escape(explorer_address_url("solana", str(ev.get("wallet") or "")), quote=True)}"><b>{html.escape(lbl_le_h)}</b></a>'
                        if (handle.startswith(("Shadow ", "🕵", "Insider_", "Alt_", "Hop "))) and ev.get("wallet")
                        else _buyer_links(handle, chain="solana", wallet=str(ev.get("wallet") or ""), bold=True)
                    )
                    if is_xfer_out:
                        badge_le = f"-{moved_pct_ev:.0f}% xfer"
                        lead_txt = f'🚨 <b>MOVED OUT</b> · <a href="{gmgn_sol_u}">${sym_le}</a> · <code>{badge_le}</code> · {seller_disp}{mc_bit_le}'
                    else:
                        badge_le = f"-{format_usd(usd_val)}"
                        lead_txt = f'🚪 <b>OUT</b> · <a href="{gmgn_sol_u}">${sym_le}</a> · <code>{badge_le}</code> · {seller_disp}{mc_bit_le}'
                    rec["last_exit_push_ts"] = now_ts
                    fomo_radar.save_state()
                    quiet_sol_ex = card_age_s > 4 * 3600.0
                    for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, mint, rec.get("targets")):
                        await send_telegram_message(
                            client,
                            cfg,
                            lead_txt,
                            chat_id=t_chat,
                            reply_to_message_id=t_reply_id,
                            message_thread_id=t_thread_id,
                            disable_notification=quiet_sol_ex,
                        )
                    _spawn_bg(_notify_position_guards_event(
                        client, cfg, chain="solana", ca=mint, kind="lead_exit",
                        detail=f"{lbl_le_h} {'moved out' if is_xfer_out else 'exited'} ({badge_le})",
                        cur_mcap=cur_mc_le,
                    ))
                    logger.info("🚪 Solana %s: %s -> $%s (%s)", "MOVED OUT" if is_xfer_out else "OUT", handle, rec.get("symbol") or sym_hint, badge_le)
                    return
                fomo_radar.save_state()
                logger.debug("🔇 Solana single exit suppressed: @%s -> $%s ($%.0f)", handle, rec.get("symbol") or sym_hint, usd_val)
                return

            if card_age_s > 12 * 3600.0:
                fomo_radar.save_state()
                return
            cur_mc_val = 0.0
            tdata_s = await request_json_safe(client, "GET", DEX_TOKENS_URL.format(address=mint), timeout=6.0, max_retries=0)
            pairs_s = (tdata_s or {}).get("pairs") if isinstance(tdata_s, dict) else None
            if isinstance(pairs_s, list) and pairs_s:
                bp_s = select_best_pair(pairs_s, "solana", mint)
                if bp_s:
                    cur_mc_val = float(bp_s.get("marketCap") or bp_s.get("fdv") or 0.0)
            if _TRADER_STATS is not None:
                _TRADER_STATS.record_exit("solana", mint, handle, cur_mc_val, exit_ts=now_ts, is_full_exit=True)

            sym_esc = html.escape(str(rec.get("symbol") or sym_hint))
            entry_mc_s = float(rec.get("entry_mcap") or 0.0)
            delta_s, _ = _format_mc_delta(cur_mc_val, entry_mc_s)
            mult_s = f" (<b>{delta_s}</b>)" if delta_s else ""
            mc_bit_m = f" · <code>MC {format_usd(cur_mc_val)}</code>{mult_s}" if cur_mc_val > 0 else ""

            rec["mass_exit_alerted_at"] = now_ts
            wave_by_h: dict[str, float] = {}
            for it in ex_wave:
                wh = str(it[1] or "").strip()
                wu = float(it[2] or 0.0)
                if wh:
                    wave_by_h[wh] = wave_by_h.get(wh, 0.0) + wu
            if len(wave_by_h) >= 2:
                ex_list = list(wave_by_h.items())[-4:]
                shown_cnt = len(wave_by_h)
            else:
                ex_list = list(rec.get("exited_usd", {}).items())[-max(2, min(4, len(ex_wave))):]
                shown_cnt = len(ex_list)
            rev_bw_ex = {str(hv).strip().lower().lstrip("@"): str(wk) for wk, hv in (rec.get("buyers_wallets") or {}).items() if wk and hv}
            ex_parts = [
                f"{_buyer_links(h, chain='solana', wallet=rev_bw_ex.get(str(h).strip().lower().lstrip('@'), ''), bold=False)} {format_usd(float(u))}"
                for h, u in ex_list
            ]
            sum_ex_u = sum(float(u) for _, u in ex_list)
            exit_txt = f'🚨 <b>WHALES OUT</b> · <a href="{gmgn_sol_u}">${sym_esc}</a> · <code>{shown_cnt} out · -{format_usd(sum_ex_u)}</code> · {" · ".join(ex_parts)}{mc_bit_m}'

            fomo_radar.save_state()
            quiet_sol_m = card_age_s > 4 * 3600.0
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, mint, rec.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    exit_txt,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=quiet_sol_m,
                )
            _spawn_bg(_notify_position_guards_event(
                client, cfg, chain="solana", ca=mint, kind="lead_exit",
                detail=f"{shown_cnt} whales out (-{format_usd(sum_ex_u)})",
                cur_mcap=cur_mc_val,
            ))
            logger.info("🚪 Solana WHALES OUT: @%s -> $%s ($%.0f)", handle, rec.get("symbol") or sym_hint, usd_val)
        return

    # ── SOLANA BUY (GOD CONFLUENCE / EARLY VIP & COMBO / SECOND WAVE) ────────
    if alert_type != "buy" or usd_val < 100.0:
        return

    tdata = await fetch_dex_token_cached(
        client, mint, ttl_sec=12.0, timeout=8.0, max_retries=1
    )
    pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
    if not isinstance(pairs, list) or not pairs:
        return
    best_pair = select_best_pair(pairs, "solana", mint)
    if not best_pair:
        return

    sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or sym_hint)
    if is_ignored_token(mint, sym_raw):
        return

    liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
    mcap = best_pair.get("marketCap") or best_pair.get("fdv")
    mcap_val = float(mcap or 0.0)
    created_ms = best_pair.get("pairCreatedAt")
    age_min: float | None = (
        max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0)
        if created_ms
        else None
    )
    prof = _FOMO_DIR.by_handle.get(h_low) if _FOMO_DIR is not None else None
    conv = _compute_conviction(handle, "solana", usd_val, prof)

    t_lock = _get_token_lock(t_key)
    lock_held = False
    await t_lock.acquire()
    lock_held = True
    try:
        if fomo_radar.is_cross_source_duplicate("solana", "buy", handle, t_key, ev_source, window_sec=90.0):
            return
        tracked_sol = fomo_radar.tracked_alerts.get(t_key)
        has_card = bool(tracked_sol is not None and tracked_sol.get("targets"))
        if tracked_sol is not None and liq_usd >= 12_000.0 and mcap_val > float(tracked_sol.get("peak_mcap") or 0.0):
            tracked_sol["peak_mcap"] = mcap_val

        if _TRADER_STATS is not None and not is_sol_muted and mcap_val > 0.0:
            _TRADER_STATS.record_entry("solana", mint, sym_raw, handle, mcap_val, usd_val, entry_liq=liq_usd)

        buyers_map = fomo_radar.token_buyers.setdefault(t_key, {})
        now_ts = time.time()
        fomo_radar.token_updated_at[t_key] = now_ts
        if not buyers_map or t_key not in fomo_radar.token_first_buy_ts:
            fomo_radar.token_first_buy_ts[t_key] = now_ts
        buyers_map[handle] = buyers_map.get(handle, 0.0) + usd_val
        prev_sol_buyer_ts = float((fomo_radar.token_buyer_ts.get(t_key) or {}).get(handle.lower()) or 0.0)
        fomo_radar.record_buyer_ts(t_key, handle, now_ts)

        active_buyers = {h: float(v or 0.0) for h, v in buyers_map.items() if float(v or 0.0) > 0.0}
        # Для новых карточек считаем скользящее 45-минутное окно и исключаем китов, уже продавших до алерта
        eval_buyers = active_buyers if has_card else fomo_radar.get_recent_buyers(t_key, window_sec=2700.0)
        if not eval_buyers:
            eval_buyers = active_buyers
        pinned_vips_sol = getattr(_CALLOUTS, "pinned_vips", set()) if _CALLOUTS is not None else set()
        is_pinned_vip_sol = h_low in pinned_vips_sol
        ev_wallet_sol = str(ev.get("wallet") or ((prof or {}).get("solana") if isinstance(prof, dict) else "") or "").strip()
        if has_card and ev_wallet_sol:
            fomo_radar.add_buyer_to_tracked(mint, ev_wallet_sol, handle)
        sol_ih = getattr(_CALLOUTS, "insider_hunter", None) if _CALLOUTS is not None else None
        raw_sol_ins = (
            sol_ih.is_tracked_insider(ev_wallet_sol)
            if (sol_ih is not None and ev_wallet_sol and hasattr(sol_ih, "is_tracked_insider"))
            else None
        )
        sol_insider_rec = raw_sol_ins if _is_proven_insider_record(raw_sol_ins) else None
        buyer_tiers = {h: _get_sol_tier(h) for h in eval_buyers}
        non_muted_buyers = {h: u for h, u in eval_buyers.items() if buyer_tiers.get(h) != "muted"}
        ultra_buyers = {h: u for h, u in non_muted_buyers.items() if buyer_tiers.get(h) == "ultra"}
        boot_ultra_buyers = {h: u for h, u in non_muted_buyers.items() if buyer_tiers.get(h) == "ultra_boot"}
        vip_buyers = {
            h: u
            for h, u in non_muted_buyers.items()
            if buyer_tiers.get(h) in ("ultra", "ultra_boot", "vip") or h.lower() in pinned_vips_sol
        }
        eff_whale_weight = sum(
            2.0 if buyer_tiers.get(h) == "ultra" else (1.5 if buyer_tiers.get(h) == "ultra_boot" else 1.0)
            for h in non_muted_buyers
        )
        combo_count = len(eval_buyers)
        total_combo_u = sum(eval_buyers.values())
        total_non_muted_u = sum(non_muted_buyers.values())
        sent_milestones = fomo_radar.alerted_milestones.setdefault(t_key, set())
        last_sol_combo = float(fomo_radar.last_combo_ts.get(t_key, 0.0))

        mig_rec = fomo_radar.recent_sol_migrations.get(t_key)
        dex_id_low = str(best_pair.get("dexId") or "").lower()
        is_fresh_migration = bool(
            (mig_rec and (now_ts - float(mig_rec.get("ts") or 0.0)) <= 7200.0)
            or (mint.endswith("pump") and dex_id_low != "pumpfun" and age_min is not None and age_min <= 90.0)
        )

        # v12.5 Active high-WR FOMO lanes: standard $45K-$1.5M / Liq>=$18K ($15K for 2+ whales) + ultra-lowcap $22K-$45K / Liq>=$12K for proven traders
        cur_tier = buyer_tiers.get(handle, "normal")
        is_high_wr_sol = bool(
            cur_tier in ("ultra", "vip")
            or (is_pinned_vip_sol and cur_tier != "muted")
            or _is_clean_swing_trader(handle, "solana")
        )
        in_entry_range = (45_000.0 <= mcap_val <= 1_500_000.0) and (
            liq_usd >= (15_000.0 if len(non_muted_buyers) >= 2 else 18_000.0)
        )
        in_ultralow_hw_sol = (
            22_000.0 <= mcap_val < 45_000.0
            and liq_usd >= 12_000.0
            and (is_high_wr_sol or (combo_count >= 2 and total_combo_u >= 800.0))
        )
        in_tracked_range = (mcap_val >= 20_000.0) and (liq_usd >= 10_000.0)
        is_mature = _is_mature_token(mcap_val, age_min)

        is_dex_paid = bool(
            f"solana:{t_key}" in fomo_radar.sol_dex_paid_cache or t_key in fomo_radar.sol_dex_paid_cache
        )
        # Feed silent Pre-Chart Event Engine (Mode 1: high precision, zero spam)
        if cur_tier != "muted":
            if sol_insider_rec is not None:
                _PRE_CHART.record_event("solana", t_key, "insider_buy", "Insider", ts=now_ts)
            elif is_high_wr_sol or bool(_TRADER_STATS and combo_count >= 2 and _TRADER_STATS.get_best_synergy(list(non_muted_buyers.keys()), chain_id="solana")):
                _PRE_CHART.record_event("solana", t_key, "proven_buy", "Proven", ts=now_ts)
            else:
                _PRE_CHART.record_event("solana", t_key, "whale_buy", "Whale", ts=now_ts)
            if prev_sol_buyer_ts > 0.0 and (now_ts - prev_sol_buyer_ts) >= 120.0 and usd_val >= 300.0:
                _PRE_CHART.record_event("solana", t_key, "whale_add", "Whale Add", ts=now_ts)
        if is_fresh_migration:
            _PRE_CHART.record_event("solana", t_key, "migration", "Migration", ts=float((mig_rec or {}).get("ts") or now_ts))
        if is_dex_paid:
            _PRE_CHART.record_event("solana", t_key, "dex_paid", "DEX Paid", ts=now_ts)
        if detect_pre_chart_vol_ignition(best_pair, liq_usd):
            _PRE_CHART.record_event("solana", t_key, "vol_ignition", "Vol Ignition", ts=now_ts)
        elif detect_pre_chart_holder_surge(best_pair, liq_usd):
            _PRE_CHART.record_event("solana", t_key, "holder_surge", "Breadth", ts=now_ts)

        dp_info: dict[str, Any] = {}
        sol_pc_check = _PRE_CHART.evaluate("solana", t_key, best_pair=best_pair, liq_usd=liq_usd, is_fade_lead=(cur_tier == "muted"), now_ts=now_ts)
        if (
            not is_dex_paid
            and (in_tracked_range if has_card else in_entry_range)
            and (
                (is_fresh_migration and 100 not in sent_milestones and len(vip_buyers) >= 2 and total_non_muted_u >= 1_200.0)
                or (not has_card and in_entry_range and sol_pc_check["signal_count"] >= 2)
            )
        ):
            dp_info = await check_chain_dex_paid(client, "solana", mint, fomo_radar.sol_dex_paid_cache)
            is_dex_paid = bool(dp_info.get("is_paid"))
            if is_dex_paid:
                _PRE_CHART.record_event("solana", t_key, "dex_paid", "DEX Paid", ts=now_ts)

        sol_ms: int | None = None
        trigger_kind = ""
        if (
            is_fresh_migration
            and is_dex_paid
            and 100 not in sent_milestones
            and (in_tracked_range if has_card else in_entry_range)
            and len(vip_buyers) >= 2
            and total_non_muted_u >= 1_200.0
        ):
            sol_ms = 100
            trigger_kind = "god"
        elif has_card:
            if in_tracked_range and len(non_muted_buyers) >= 2 and combo_count >= 5 and total_combo_u >= 1_500.0:
                cand_ms = next((m for m in (10, 5) if combo_count >= m), None)
                if cand_ms is not None and cand_ms not in sent_milestones:
                    if cand_ms >= 10 or last_sol_combo <= 0.0 or (now_ts - last_sol_combo) >= 900.0:
                        sol_ms = cand_ms
                        trigger_kind = "combo"
        elif (in_entry_range or in_ultralow_hw_sol) and len(non_muted_buyers) >= 2:
            swing_buyers_cnt = sum(1 for h in non_muted_buyers if _is_clean_swing_trader(h, "solana"))
            has_proven_duo_sol = bool(_TRADER_STATS and combo_count >= 2 and _TRADER_STATS.get_best_synergy(list(non_muted_buyers.keys()), chain_id="solana"))
            if (len(vip_buyers) >= 2 or swing_buyers_cnt >= 2 or has_proven_duo_sol) and total_combo_u >= 750.0 and 2 not in sent_milestones:
                if last_sol_combo <= 0.0 or (now_ts - last_sol_combo) >= 900.0:
                    sol_ms = 2
                    trigger_kind = "vip2"
            elif combo_count >= 2 and total_combo_u >= 900.0:
                cand_ms = next((m for m in (10, 5, 3, 2) if combo_count >= m), None)
                if cand_ms is not None and cand_ms not in sent_milestones:
                    if cand_ms >= 10 or last_sol_combo <= 0.0 or (now_ts - last_sol_combo) >= 900.0:
                        sol_ms = cand_ms
                        trigger_kind = "combo"

        if (
            not has_card
            and sol_ms is None
            and not sent_milestones
            and not conv["is_dust"]
        ):
            if (in_entry_range or in_ultralow_hw_sol) and is_high_wr_sol and usd_val >= 400.0:
                sol_ms = 1
                trigger_kind = "ultra_solo"
            elif in_entry_range and mcap_val >= 45_000.0 and liq_usd >= 18_000.0 and usd_val >= 1_000.0:
                sol_ms = 1
                trigger_kind = "whale_solo"

        # Unconditionally feed 24h midcap accumulation tracker for non-muted buys >= $300 on $150K-$10M
        sol_acc_rec_pre: dict[str, Any] | None = None
        if cur_tier != "muted" and usd_val >= 300.0 and 150_000.0 <= mcap_val <= 10_000_000.0:
            sol_acc_rec_pre = fomo_radar.record_midcap_accum_buy("solana", mint, handle, usd_val, mcap_val, is_proven=is_high_wr_sol, ts=now_ts)

        # Mode 1 Pre-Chart Ready lane (>=3 distinct pre-chart signals, score >= 60, clean flow)
        sol_pc_pre = _PRE_CHART.evaluate("solana", t_key, best_pair=best_pair, liq_usd=liq_usd, is_fade_lead=(cur_tier == "muted"), now_ts=now_ts)
        if (
            not has_card
            and (sol_ms is None or trigger_kind == "whale_solo")
            and not sent_milestones
            and in_entry_range
            and not conv["is_dust"]
            and sol_pc_pre["ready"]
            and usd_val >= 300.0
        ):
            sol_ms = 1
            trigger_kind = "pre_pump"

        sol_acc_ev: dict[str, Any] | None = None
        if sol_ms is None and not has_card and cur_tier != "muted" and f"solana:{t_key}" not in getattr(fomo_radar, "midcap_accum_alerted_set", set()):
            if sol_acc_rec_pre is not None:
                sol_acc_ev = evaluate_midcap_accumulation(sol_acc_rec_pre, best_pair, mcap_val, liq_usd, age_min, now_ts=now_ts, chain="solana")
            if sol_acc_ev is not None:
                sol_ms = 2
                trigger_kind = "midcap_accum"
                eval_buyers = sol_acc_ev["buyers"]
                combo_count = int(sol_acc_ev["whale_cnt"])
                total_combo_u = float(sol_acc_ev["total_usd"])
                non_muted_buyers = dict(eval_buyers)

        sol_dip_ev: dict[str, Any] | None = None
        if (
            sol_ms is None
            and not has_card
            and not sent_milestones
            and cur_tier != "muted"
            and is_high_wr_sol
            and usd_val >= 500.0
            and f"solana:{t_key}" not in getattr(fomo_radar, "smart_dip_alerted_set", set())
        ):
            sol_dip_ev = evaluate_smart_dip_reclaim(
                best_pair, mcap_val, liq_usd, age_min,
                has_proven_whale=True, whale_buy_usd=usd_val, chain="solana",
            )
            if sol_dip_ev is not None:
                sol_ms = 2
                trigger_kind = "smart_dip_reclaim"

        # Item #4: pre_mig_degen ($15K-$30K pre-bond casino) permanently disabled in v8.

        if sol_ms is None:
            fomo_radar.mark_token_activity(mint, is_mature=is_mature)
            await _maybe_send_second_wave_reply(
                client,
                cfg,
                fomo_radar,
                mint,
                sym_raw,
                handle,
                usd_val,
                mcap_val,
                liq_usd,
                age_min,
                min_mcap=30_000.0,
                min_liq=12_000.0,
                max_drawdown=65.0,
                chain="solana",
            )
            return

        # Avoid duplicating a fresh solo CALLOUTS card within 30m (allow multi-whale / breakout setups)
        if not has_card and _CALLOUTS is not None:
            co_ac_sol = (getattr(_CALLOUTS, "active_callouts", None) or {}).get(("solana", t_key))
            if isinstance(co_ac_sol, dict) and (now_ts - float(co_ac_sol.get("entry_ts") or 0.0)) <= 1800.0:
                if combo_count < 2 and trigger_kind not in ("god", "pre_pump", "midcap_accum", "smart_dip_reclaim"):
                    return

        # Upgrade existing card (CLEAN MIGRATION / ULTRA SOLO) to GOD CONFLUENCE reply
        if trigger_kind == "god" and 1 in sent_milestones and has_card and tracked_sol is not None:
            sent_milestones.add(100)
            fomo_radar.mark_token_activity(mint, is_mature=False)
            ranked_b = sorted(active_buyers.items(), key=lambda x: x[1], reverse=True)
            b_parts = [
                f"{'👑 ' if _is_sol_ultra_handle(h) else ''}@{html.escape(h)} {format_usd(u)}"
                for h, u in ranked_b[:4]
            ]
            god_reply = (
                f"🔥 <b>GOD CONFLUENCE · ${html.escape(sym_raw)}</b>  <code>💎 DEX PAID</code>\n"
                f"<blockquote>"
                f"<b>Smarts</b> {' · '.join(b_parts)}\n"
                f"<b>MC</b> <code>{format_usd(mcap_val)}</code> · <b>LIQ</b> <code>{format_usd(liq_usd)}</code>"
                f"</blockquote>"
            )
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, mint, tracked_sol.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    god_reply,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=False,
                )
            fomo_radar.save_state()
            logger.info("🔥 GOD CONFLUENCE reply on existing card: $%s", sym_raw)
            return

        # Strictly 1 main photo card per token: higher milestones (5/10 smarts) post compact SCALE-IN reply
        if has_card and tracked_sol is not None:
            if await _send_scale_in_reply(
                client,
                cfg,
                fomo_radar,
                mint,
                sym_raw,
                active_buyers,
                mcap_val,
                liq_usd,
                tracked_sol.get("targets"),
                milestone_code=sol_ms,
                chain="solana",
            ):
                sent_milestones.add(sol_ms)
                fomo_radar.last_combo_ts[t_key] = time.time()
                fomo_radar.mark_token_activity(mint, is_mature=is_mature)
                fomo_radar.save_state()
                logger.info("🔥 Solana SCALE-IN: $%s (%s, MC %s)", sym_raw, _ru_whales(combo_count), format_usd(mcap_val))
            return

        # Anti-Chase & Copycat guards apply to ALL setups (including 'god' and solo whale_solo/pre_pump!)
        if combo_count < 5:
            chase_blocked, chase_reason = _check_anti_chase(
                best_pair, age_min, is_solo=(len(eval_buyers) == 1)
            )
            if chase_blocked:
                fomo_radar.mark_token_activity(mint, is_mature=is_mature)
                logger.info("🛑 Solana Anti-Chase blocked %s $%s: %s", trigger_kind, sym_raw, chase_reason)
                return

        # Check cross-topic security blocklist cache before spending Helius credits
        if fomo_radar.is_security_blocked("solana", mint):
            return

        # Copycat ticker guard (before spending Helius credits)
        is_copycat_sol, _orig_sol_ca = _is_recent_copycat_ticker(fomo_radar, "solana", mint, sym_raw)
        if is_copycat_sol and not (combo_count >= 3 and total_combo_u >= 2500.0):
            logger.info("🛡 Solana copycat ticker blocked (%s): $%s (%s)", trigger_kind, sym_raw, mint[:8])
            return

        # Auto-Pilot Circuit Breaker: keep tripped/low-EV setups in shadow-only ledger
        cb_sol = _CIRCUIT_BREAKER.evaluate_setup("solana", trigger_kind, "solana", _LEARNING_LEDGER, now_ts=now_ts)
        if cb_sol.get("shadow_only"):
            logger.info("⚡ CircuitBreaker shadow-only solana/%s: $%s (%s)", trigger_kind, sym_raw, cb_sol.get("reason"))
            _record_learning_alert(
                chain="solana", ca=mint, symbol=sym_raw, source="solana", setup=trigger_kind,
                entry_mcap=mcap_val, liq_usd=liq_usd, whales=max(combo_count, 1), lead=handle, shadow_only=True,
            )
            return

        # Entry volume & buy-pressure gate (rejects dead/sell-dominated tokens before incubation/Helius)
        if not has_card:
            vq_ok_sol, vq_r_sol = check_entry_volume_quality(
                best_pair, mcap_val, liq_usd, age_min=age_min, pairs=pairs,
                whale_count=max(len(non_muted_buyers), 1), chain="solana",
            )
            if not vq_ok_sol:
                logger.info("🛡 Solana volume gate blocked %s $%s: %s", trigger_kind, sym_raw, vq_r_sol)
                return

        # Capture whale entry reference BEFORE 60s hold incubation
        whale_entry_mcap_sol = float((sol_acc_ev or {}).get("avg_entry_mcap") or 0.0) or mcap_val
        whale_entry_ts_sol = float((sol_acc_ev or {}).get("first_ts") or 0.0) or now_ts
        hold_60s_sol = False
        # Universal 60s Hold-Confirmation incubator for early/sub-$250K Solana entries
        if (
            _EARLY_HOLD_CONFIRM_SEC > 0.0
            and (combo_count < 3 or mcap_val < 100_000.0)
            and (mcap_val < 250_000.0 or (age_min is not None and age_min < 180.0))
        ):
            t_lock.release()
            lock_held = False
            ok_h_sol, fresh_bp_sol, fresh_pairs_sol = await _incubate_early_token(
                client, cfg, fomo_radar, stats,
                chain="solana", ca=mint, sym_raw=sym_raw,
                entry_mcap=mcap_val, entry_liq=liq_usd, min_liq=(12_000.0 if mcap_val < 45_000.0 else 18_000.0),
                watch_handles=list(eval_buyers.keys()),
                watch_wallets=([ev_wallet_sol] if ev_wallet_sol else None),
                min_mc_ratio=0.90, min_buys_ratio=0.50, skip_dead_vol=(combo_count >= 2),
            )
            if not ok_h_sol:
                return
            hold_60s_sol = True
            await t_lock.acquire()
            lock_held = True
            if (fomo_radar.tracked_alerts.get(t_key) or {}).get("targets") or sol_ms in fomo_radar.alerted_milestones.get(t_key, set()):
                return
            if fresh_bp_sol is not None:
                best_pair = fresh_bp_sol
                pairs = fresh_pairs_sol
                mcap = best_pair.get("marketCap") or best_pair.get("fdv")
                mcap_val = float(mcap or mcap_val)
                liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or liq_usd)
                created_ms = best_pair.get("pairCreatedAt")
                age_min = max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0) if created_ms else age_min
        elif trigger_kind in ("midcap_accum", "smart_dip_reclaim") or (mcap_val >= 250_000.0 and combo_count >= 3):
            hold_60s_sol = True

        # Item #18 + #4: Fetch snapshot & DexPaid FIRST (fail-closed), THEN run bundles + chart in PARALLEL!
        pair_addrs = {
            str(p.get("pairAddress") or "").strip()
            for p in pairs
            if isinstance(p, dict) and p.get("pairAddress")
        }
        _, _, buys_pct_chart = extract_buys_sells(best_pair, age_min)
        snap_coro = fetch_solana_deep_snapshot(
            client,
            mint,
            pair_addrs,
            cfg.helius_api_key,
            _FOMO_DIR,
            sol_shadow_wallets=(_ALPHA_HUNTER.sol_shadow_wallets if _ALPHA_HUNTER is not None else None),
        )
        dp_coro = (
            asyncio.sleep(0, result=dp_info)
            if is_dex_paid
            else check_chain_dex_paid(client, "solana", mint, fomo_radar.sol_dex_paid_cache)
        )
        snap, dp_opt = await asyncio.gather(snap_coro, dp_coro)
        if isinstance(dp_opt, dict):
            dp_info = dp_opt
            if not is_dex_paid:
                is_dex_paid = bool(dp_opt.get("is_paid"))

        snap_ok_sol = bool(snap.get("ok"))
        max_top10_pct = 26.0 if trigger_kind in ("ultra_solo", "whale_solo") else 28.0
        max_top1_pct = 8.0
        max_bundle_pct = 16.0
        if not snap_ok_sol:
            fomo_radar.mark_token_activity(mint, is_mature=is_mature)
            logger.info("🛡 Solana fail-closed (snapshot unavailable) for %s: $%s", trigger_kind, sym_raw)
            return
        bundle, chart_png = await asyncio.gather(
            detect_solana_bundles(
                client, mint, snap, cfg.helius_api_key, created_ms, early_stop_pct=max_bundle_pct
            ),
            _render_live_chart_for_pair(
                client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct_chart, network="solana",
                whale_entry_ts=whale_entry_ts_sol, whale_entry_mcap=whale_entry_mcap_sol,
            ),
        )
        snap["bundle"] = bundle
        fw_sol_ok, fw_sol_reason = evaluate_solana_firewall(
            snap, bundle, best_pair, mcap_val, liq_usd,
            alpha_hunter=_ALPHA_HUNTER, helius_api_key=cfg.helius_api_key,
            max_top10_pct=max_top10_pct, max_top1_pct=max_top1_pct, max_bundle_pct=max_bundle_pct,
        )
        if not fw_sol_ok:
            fomo_radar.mark_token_activity(mint, is_mature=is_mature)
            if _should_cache_security_block(fw_sol_reason):
                fomo_radar.mark_security_blocked("solana", mint, fw_sol_reason, now_ts=now_ts)
            logger.info("🛡 Solana firewall blocked $%s (%s): %s", sym_raw, mint[:8], fw_sol_reason)
            return
        creator_s = str(snap.get("creator") or "")
        r_meta = _ALPHA_HUNTER.get_rugger_dev(creator_s, min_rugs=1) if (_ALPHA_HUNTER is not None and creator_s) else None

        symbol = html.escape(sym_raw)
        first_combo_ts = fomo_radar.get_recent_first_buy_ts(t_key, list(eval_buyers.keys()))
        elapsed_s = max(0.0, now_ts - first_combo_ts)
        if elapsed_s < 60.0:
            speed_lbl = "&lt;1m"
        elif elapsed_s < 3600.0:
            speed_lbl = f"{int(round(elapsed_s / 60.0))}m"
        else:
            speed_lbl = f"{elapsed_s / 3600.0:.1f}h"

        syn_sol = (
            _TRADER_STATS.get_best_synergy(list(eval_buyers.keys()), chain_id="solana")
            if (_TRADER_STATS is not None and len(eval_buyers) >= 2)
            else None
        )
        shadow_hits = snap.get("shadow_holders") or []
        sol_w_dev = (
            _ALPHA_HUNTER.get_winner_dev(creator_s, "solana", exclude_token=mint)
            if (_ALPHA_HUNTER is not None and creator_s)
            else None
        )
        sol_sideways = _is_sideways_accumulation_entry(
            best_pair,
            age_min,
            liq_usd,
            total_combo_u,
            usd_val,
            top10_pct=float(snap.get("people_top10_pct") or 0.0),
            dev_pct=float(snap.get("creator_pct") or 0.0),
        )
        alpha_sc = compute_alpha_score(
            whale_count=(1 if trigger_kind == "ultra_solo" else len(non_muted_buyers)),
            ultra_count=len(ultra_buyers) + (1 if buyer_tiers.get(handle) == "ultra_boot" and not ultra_buyers else 0),
            vip_count=len(vip_buyers),
            has_synergy=bool(syn_sol),
            conv_ratio=float(conv.get("ratio") or 0.0),
            total_buy_usd=(usd_val if trigger_kind == "ultra_solo" else total_combo_u),
            elapsed_s=elapsed_s,
            top10_pct=float(snap.get("people_top10_pct") or 0.0),
            bundle_pct=float(bundle.get("pct") or 0.0),
            dev_pct=float(snap.get("creator_pct") or 0.0),
            buys_pct=buys_pct_chart,
            has_breakout=_has_volume_breakout(best_pair, liq_usd),
            is_dex_paid=is_dex_paid,
            is_fresh_migration=is_fresh_migration,
            shadow_hits=len(shadow_hits),
        )
        if sol_w_dev is not None:
            alpha_sc = min(100, alpha_sc + 15)
        if sol_sideways:
            alpha_sc = min(100, alpha_sc + 14)
        if len(shadow_hits) >= 2:
            alpha_sc = min(100, alpha_sc + 10)
        if sol_insider_rec is not None:
            alpha_sc = min(100, alpha_sc + 12)

        raw_sol_tags: list[str] = []
        if trigger_kind == "pre_mig_degen":
            raw_sol_tags.append("🔴 HIGH RISK · PRE-BOND")
        if sol_insider_rec is not None:
            raw_sol_tags.append("🕵️ INSIDER")
        if sol_w_dev is not None:
            raw_sol_tags.append("🏆 PROVEN DEV")
        if sol_sideways:
            raw_sol_tags.append("💎 SIDEWAYS + WHALE")
        if is_copycat_sol:
            raw_sol_tags.append("⚠️ COPYCAT")
        if conv["is_high"]:
            raw_sol_tags.append(f"⚡ {conv['ratio']:.1f}× size")
        if is_dex_paid:
            raw_sol_tags.append("💎 DEX PAID")
            fomo_radar.dex_paid_seen[f"paid:{t_key}"] = time.time()
        if len(shadow_hits) >= 2:
            raw_sol_tags.append(f"🕵️ INSIDER CLUSTER ({len(shadow_hits)})")
        elif shadow_hits:
            raw_sol_tags.append(f"🕵️ {len(shadow_hits)} insider{'s' if len(shadow_hits) != 1 else ''}")

        if trigger_kind == "pre_pump" and sol_pc_pre.get("conviction_tier") == "conviction":
            raw_sol_tags.append("CONVICTION")
        elif trigger_kind == "vip2":
            raw_sol_tags.append(f"{len(vip_buyers)} VIP")
        elif trigger_kind == "early2":
            if ultra_buyers or boot_ultra_buyers:
                u_cnt = len(ultra_buyers) + len(boot_ultra_buyers)
                raw_sol_tags.append("👑 TOP + " + _ru_whales(max(1, len(non_muted_buyers) - u_cnt)))
            else:
                raw_sol_tags.append(f"{_ru_whales(len(non_muted_buyers))}")
        elif trigger_kind not in ("pre_mig_degen", "pre_pump", "god", "insider_solo", "ultra_solo", "whale_solo"):
            raw_sol_tags.append(_ru_whales(combo_count))

        tags = cap_header_tags("SOL", raw_sol_tags, max_extra=2)
        extra_sol_tags = tags[1:]
        extra_sol_s = f" <i>({' · '.join(extra_sol_tags)})</i>" if extra_sol_tags else ""
        extra_sol_spd = f" <i>({' · '.join(extra_sol_tags + [speed_lbl])})</i>"

        if trigger_kind == "pre_mig_degen":
            title_line = f"⚡ <b>FRESH LAUNCH · ${symbol}</b> · <code>SOL</code>{extra_sol_s}"
        elif trigger_kind == "smart_dip_reclaim":
            dd_lbl = f"-{(sol_dip_ev or {}).get('drawdown_pct', 0):.0f}% dip"
            title_line = f"🟢 <b>SMART DIP RECLAIM · ${symbol}</b> · <code>SOL</code> <i>({dd_lbl})</i>"
        elif trigger_kind == "midcap_accum":
            title_line = f"💎 <b>MIDCAP ACCUM · ${symbol}</b> · <code>SOL</code>{extra_sol_s}"
        elif trigger_kind == "pre_pump":
            title_line = f"⚡ <b>PRE-PUMP · ${symbol}</b> · <code>SOL</code>{extra_sol_s}"
        elif trigger_kind == "god":
            title_line = f"🔥 <b>GOD SIGNAL · ${symbol}</b> · <code>SOL</code>{extra_sol_s}"
        elif trigger_kind == "ultra_solo":
            title_line = f"👑 <b>VIP · ${symbol}</b> · <code>SOL</code>{extra_sol_s}"
        elif trigger_kind == "whale_solo":
            title_line = f"🐳 <b>WHALE · ${symbol}</b> · <code>SOL</code>{extra_sol_s}"
        elif trigger_kind == "vip2":
            title_line = f"{_ui_emoji('vip')} <b>{len(vip_buyers)} VIPS · ${symbol}</b> · <code>SOL</code>{extra_sol_spd}"
        else:
            title_line = f"{_ui_emoji('combo')} <b>{max(2, combo_count)} WHALES · ${symbol}</b> · <code>SOL</code>{extra_sol_spd}"

        sol_lead_w = str(ev.get("wallet") or (prof or {}).get("solana") or "")
        sol_lead_html = _buyer_links(handle, chain="solana", wallet=sol_lead_w, bold=True, token_ca=mint)
        subtitle_line = f"↳ {sol_lead_html} · <b>{format_usd(usd_val)}</b>"
        if sol_w_dev is not None:
            wd_sym = html.escape(str(sol_w_dev.get("symbol") or "TOKEN"))
            wd_m = float(sol_w_dev.get("peak_mult") or 0.0)
            subtitle_line += f"\n🏆 <i>Dev previously launched ${wd_sym} (×{wd_m:.1f})</i>"
        sol_quiet = bool(
            trigger_kind not in ("god", "vip2")
            and sol_w_dev is None
            and not sol_sideways
            and len(shadow_hits) < 2
            and alpha_sc < 66
            and combo_count < 3
        )

        if is_dex_paid:
            _PRE_CHART.record_event("solana", t_key, "dex_paid", "DEX Paid", ts=now_ts)
        if sol_w_dev is not None:
            _PRE_CHART.record_event("solana", t_key, "proven_dev", "Proven Dev", ts=now_ts)
        sol_pc_final = _PRE_CHART.evaluate(
            "solana",
            t_key,
            best_pair=best_pair,
            liq_usd=liq_usd,
            top10_pct=float(snap.get("people_top10_pct") or 0.0),
            bundle_pct=float(bundle.get("pct") or 0.0),
            lp_locked_pct=snap.get("lp_locked_pct"),
            is_rugger=(r_meta is not None),
            is_fade_lead=(cur_tier == "muted"),
            now_ts=now_ts,
        )
        sol_catalyst = detect_onchain_catalyst(
            best_pair,
            liq_usd,
            buys_pct_chart,
            is_dex_paid=is_dex_paid,
            insider_cnt=len(shadow_hits) + (1 if sol_insider_rec is not None else 0),
            whale_cnt=max(combo_count, 1),
            is_migration=is_fresh_migration,
            pre_chart=sol_pc_final["timeline"],
        )
        sol_proven_pre = sum(1 for h in non_muted_buyers if buyer_tiers.get(h) in ("ultra", "vip")) + (1 if is_high_wr_sol and not non_muted_buyers else 0)
        sol_conv_ev = evaluate_conviction_entry_badge(
            setup=trigger_kind,
            mcap_val=mcap_val,
            liq_usd=liq_usd,
            best_pair=best_pair,
            whale_entry_mcap=whale_entry_mcap_sol,
            hold_60s_confirmed=hold_60s_sol,
            whale_count=max(combo_count, 1),
            proven_count=sol_proven_pre,
            top10_pct=float(snap.get("people_top10_pct") or 0.0),
            bundle_pct=float(bundle.get("pct") or 0.0),
            dev_pct=float(snap.get("creator_pct") or 0.0),
        )
        sol_conv_line = format_conviction_entry_line(sol_conv_ev)
        targets = await _send_solana_alert_card(
            client,
            cfg,
            fomo_radar,
            stats,
            mint=mint,
            best_pair=best_pair,
            sym_raw=sym_raw,
            mcap=mcap,
            mcap_val=mcap_val,
            liq_usd=liq_usd,
            age_min=age_min,
            snap=snap,
            title_line=title_line,
            subtitle_line=subtitle_line,
            buyers_items=(None if trigger_kind == "ultra_solo" else eval_buyers),
            lead_handle=handle,
            rugger_meta=r_meta,
            disable_notification=sol_quiet,
            milestone_code=sol_ms,
            pre_rendered_chart=chart_png,
            alpha_score=alpha_sc,
            catalyst=sol_catalyst,
            pre_chart="",
            entry_plan="",
            setup=trigger_kind,
            source="solana",
            lead_wallet=sol_lead_w,
            buyers_wallets_map=_resolve_buyers_wallets_map("solana", eval_buyers, handle, sol_lead_w),
            is_solo_entry=(trigger_kind in ("ultra_solo", "whale_solo", "insider_solo") or combo_count <= 1),
            conviction_line=sol_conv_line,
            whale_entry_mcap=whale_entry_mcap_sol,
            whale_entry_ts=whale_entry_ts_sol,
        )
        if targets:
            if trigger_kind == "midcap_accum" and hasattr(fomo_radar, "midcap_accum_alerted_set"):
                fomo_radar.midcap_accum_alerted_set.add(f"solana:{t_key}")
            if trigger_kind == "smart_dip_reclaim" and hasattr(fomo_radar, "smart_dip_alerted_set"):
                fomo_radar.smart_dip_alerted_set.add(f"solana:{t_key}")
            _record_learning_alert(
                chain="solana",
                ca=mint,
                symbol=sym_raw,
                source="solana",
                setup=trigger_kind,
                entry_mcap=mcap_val,
                liq_usd=liq_usd,
                alpha_score=alpha_sc,
                whales=max(combo_count, 1),
                lead=handle,
                lead_wallet=sol_lead_w,
                msg_id=int(targets[0][1]),
                thread_id=targets[0][2],
            )
            _spawn_bg(_paper_try_open_meme(
                client, cfg, chain="solana", ca=mint, symbol=sym_raw, setup=trigger_kind,
                entry_mcap=mcap_val, liq_usd=liq_usd,
                conviction_tier=str((sol_conv_ev or {}).get("tier") or "buy_05x"),
                lead=handle, whales=max(combo_count, 1),
                signal_url=_build_group_signal_url(targets[0][0], int(targets[0][1]), targets[0][2]),
            ))
            logger.info("🔥 Solana %s: $%s (MC %s, Liq %s, Top10 %.1f%%, Bundle %.1f%%)", trigger_kind.upper(), sym_raw, format_usd(mcap_val), format_usd(liq_usd), float(snap.get("people_top10_pct") or 0.0), float(bundle.get("pct") or 0.0))
            sol_proven_cnt = sum(1 for h in non_muted_buyers if buyer_tiers.get(h) in ("ultra", "vip"))
            sol_apex = passes_apex_midcap_conviction_gate(
                mcap_val=mcap_val,
                liq_usd=liq_usd,
                age_min=age_min,
                wallet_count=max(combo_count, 1),
                proven_count=sol_proven_cnt,
                total_buy_usd=total_combo_u,
                single_buy_usd=usd_val,
                size_mult=float(conv.get("ratio") or 1.0),
                sec_ok=snap_ok_sol,
                has_rug_flag=(r_meta is not None),
                top10_pct=float(snap.get("people_top10_pct") or 0.0),
                creator_pct=float(snap.get("creator_pct") or 0.0),
                bundle_pct=float(bundle.get("pct") or 0.0),
                is_copycat=is_copycat_sol,
            ) and _passes_apex_volume_gate(
                best_pair, liq_usd, whale_count=max(combo_count, 1), mcap_val=mcap_val, age_min=age_min
            )
            if sol_apex:
                sol_apex_lbl = f"{combo_count} WALLETS" if combo_count >= 2 else "CONVICTION"
                sol_apex_lines = [
                    f"<b>Lead:</b> {sol_lead_html} ({format_usd(usd_val)}) · <b>Total:</b> {combo_count} ({format_usd(total_combo_u)})",
                    build_metrics_blockquote(mcap_val, liq_usd, age_min=age_min, sec_text=format_sec_compact(snap)).replace("<blockquote>", "").replace("</blockquote>", ""),
                ]
                _spawn_bg(
                    _mirror_apex_signal(
                        client,
                        cfg,
                        source="SOLANA",
                        dedup_key=t_key,
                        title=f"${symbol} · {sol_apex_lbl}",
                        body_lines=sol_apex_lines,
                        ca=mint,
                        chain="solana",
                        entry_mcap=mcap_val,
                        liq_usd=liq_usd,
                        age_min=age_min,
                        dossier_handle=handle,
                        markup=build_pro_keyboard(cfg=cfg, token_address=mint, dex_url=str(best_pair.get("url") or f"https://dexscreener.com/solana/{mint}"), tx_url=f"https://solscan.io/token/{mint}", cur_mcap=mcap, entry_mcap=mcap_val, topic_slot="solana", handle=handle, tx_label="Solscan", chain="solana"),
                        photo_bytes=chart_png,
                    )
                )
    finally:
        if lock_held:
            t_lock.release()


_MULTICHAIN_EXPLORERS: dict[str, tuple[str, str]] = {
    "base": ("Basescan", "https://basescan.org/token/{ca}"),
    "ethereum": ("Etherscan", "https://etherscan.io/token/{ca}"),
    "bsc": ("BscScan", "https://bscscan.com/token/{ca}"),
    "xlayer": ("OKLink", "https://www.oklink.com/xlayer/token/{ca}"),
    "ink": ("Inkscan", "https://explorer.inkonchain.com/token/{ca}"),
}


def _get_multichain_tier(handle: str, chain: str) -> str:
    h = str(handle or "").strip()
    if not h:
        return "normal"
    if _GROUP_UI is not None and _GROUP_UI.is_trader_muted(h):
        return "muted"
    if _TRADER_STATS is None:
        return "normal"
    prof = _FOMO_DIR.by_handle.get(h.lower().lstrip("@")) if _FOMO_DIR is not None else None
    return _TRADER_STATS.get_tier(h, set(), set(), chain_id=chain, fomo_profile=prof)








async def _handle_multichain_evm_ws_event(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
    ev: dict[str, Any],
) -> None:
    """
    Zero-Spam Sniper для EVM-мультичейна (Base / Ethereum / BSC) из 0-кредитного FOMO WS:
    - COMBO 2+ не-мут кита с суммой >= $1,500;
    - Solo ULTRA SMART вход >= $1,000;
    - FOMO THESIS от VIP/ULTRA (или кита с balance >= $100K и сделкой >= $1,000);
    - MASS EXIT (2+ отслеживаемых китов продали >= $500 за 15м).
    """
    chain = str(ev.get("chain") or "").strip().lower()
    if chain not in _MULTICHAIN_EXPLORERS:
        return

    alert_type = str(ev.get("alert_type") or "")
    handle = str(ev.get("trader") or "").strip().lstrip("@")
    ca = str(ev.get("token_address") or "").strip().lower()
    sym_hint = str(ev.get("token") or "TOKEN").strip().lstrip("$")
    usd_val = float(ev.get("usd_value") or 0.0)
    thesis_text = str(ev.get("thesis_text") or "").strip()
    ev_source = str(ev.get("source") or "onchain")

    if not handle or not ca or is_ignored_token(ca, sym_hint) or fomo_radar.is_token_muted(ca):
        return

    h_low = handle.lower()
    tier = _get_multichain_tier(handle, chain)
    if tier == "muted":
        return

    prof = _FOMO_DIR.by_handle.get(h_low) if _FOMO_DIR is not None else None
    balance_usd = float((prof or {}).get("balance_usd") or 0.0)

    # Авто-создание топика (EVM MULTICHAIN или X LAYER · INK) перед отправкой карточек
    topic_slot = _topic_slot_for_chain(chain)
    topic_title = _topic_title_for_slot(topic_slot)
    had_topic = bool(_GROUP_UI and _GROUP_UI.topics.get(topic_slot))
    if _GROUP_UI is not None and _GROUP_UI.group_chat_id and not had_topic:
        tid = await _GROUP_UI.ensure_topic(client, cfg.telegram_bot_token, topic_slot, topic_title)
        if tid:
            _spawn_bg(_GROUP_UI.sync_to_github(client))

    # ── ВЕТКА 1: FOMO THESIS ────────────────────────────────────────────────

    # ── ВЕТКА 2: STEALTH EXIT, LEAD TRIM, LEAD EXIT (solo) & MASS EXIT (2+) ──
    if alert_type == "sell":
        is_xfer_out_mc = bool(ev.get("transfer_out"))
        moved_pct_mc = float(ev.get("moved_pct") or 0.0)
        dest_w_mc = str(ev.get("dest_wallet") or "").strip()
        if usd_val >= 250.0 or (is_xfer_out_mc and moved_pct_mc >= 40.0):
            fomo_radar.record_pre_alert_exit(ca, handle)
            _ev_w_pre_mc_fast = str(ev.get("wallet") or "").strip().lower()
            if _ev_w_pre_mc_fast:
                fomo_radar.record_pre_alert_exit(ca, _ev_w_pre_mc_fast)
        async with _get_token_lock(ca):
            if not is_xfer_out_mc and fomo_radar.is_cross_source_duplicate(chain, "sell", handle, ca, ev_source, window_sec=90.0):
                return
            if usd_val >= 250.0 or (is_xfer_out_mc and moved_pct_mc >= 40.0):
                fomo_radar.record_pre_alert_exit(ca, handle)
                ev_w_pre_mc = str(ev.get("wallet") or "").strip().lower()
                if ev_w_pre_mc:
                    fomo_radar.record_pre_alert_exit(ca, ev_w_pre_mc)
            rec = fomo_radar.tracked_alerts.get(ca)
            if rec is None or not rec.get("targets") or str(rec.get("chain") or "").lower() != chain:
                return
            if is_xfer_out_mc:
                if moved_pct_mc < 40.0:
                    return
            elif not (bool(ev.get("has_balance")) and ev.get("sold_pct") is not None and 30.0 <= float(ev.get("sold_pct") or 0.0) < 70.0 and usd_val >= 350.0):
                if usd_val < 500.0:
                    return
            init_buyers = rec.get("initial_buyers") or set()
            buyers_map = fomo_radar.token_buyers.get(ca) or {}
            bw_map_mc = rec.get("buyers_wallets") or {}
            ev_w_mc_low = str(ev.get("wallet") or "").strip().lower()
            lead_mc_low = str(rec.get("lead") or "").strip().lower().lstrip("@")
            matched_mc_buyer = (
                h_low in init_buyers
                or any(k.lower() == h_low for k in buyers_map.keys())
                or (bool(ev_w_mc_low) and ev_w_mc_low in bw_map_mc)
                or (bool(lead_mc_low) and h_low == lead_mc_low)
            )
            if not matched_mc_buyer:
                return
            now_ts = time.time()
            card_age_mc = now_ts - float(rec.get("alerted_at_ts") or now_ts)
            gmgn_mc_u = html.escape(format_gmgn_token_url(chain, ca), quote=True)
            sold_pct_mc_raw = ev.get("sold_pct")
            sold_pct_mc = float(sold_pct_mc_raw) if (bool(ev.get("has_balance")) and sold_pct_mc_raw is not None) else None
            rem_pct_mc_raw = ev.get("remaining_pct")
            rem_pct_mc = float(rem_pct_mc_raw) if rem_pct_mc_raw is not None else max(0.0, 100.0 - float(sold_pct_mc or 100.0))
            if not is_xfer_out_mc and sold_pct_mc is not None and 30.0 <= sold_pct_mc < 70.0 and usd_val >= 350.0:
                if card_age_mc > 3 * 3600.0:
                    return
                trim_key_mc = ev_w_mc_low or h_low
                trim_map_mc = rec.setdefault("lead_trim_ts", {})
                if (now_ts - float(trim_map_mc.get(trim_key_mc) or 0.0)) >= 1200.0:
                    trim_map_mc[trim_key_mc] = now_ts
                    cur_mc_tr = 0.0
                    tdata_tr = await fetch_dex_token_cached(client, ca, ttl_sec=5.0, timeout=6.0, max_retries=0, chain=chain)
                    pairs_tr = (tdata_tr or {}).get("pairs") if isinstance(tdata_tr, dict) else None
                    if isinstance(pairs_tr, list) and pairs_tr:
                        bp_tr = select_best_pair(pairs_tr, chain, ca)
                        if bp_tr:
                            cur_mc_tr = float(bp_tr.get("marketCap") or bp_tr.get("fdv") or 0.0)
                    sym_tr = html.escape(str(rec.get("symbol") or sym_hint))
                    delta_tr, _ = _format_mc_delta(cur_mc_tr, float(rec.get("entry_mcap") or 0.0))
                    mult_tr = f" (<b>{delta_tr}</b>)" if delta_tr else ""
                    trim_lbl_mc = "SOLD HALF" if 40.0 <= sold_pct_mc <= 60.0 else f"SOLD {sold_pct_mc:.0f}%"
                    if _TRADER_STATS is not None:
                        _TRADER_STATS.record_exit(chain, ca, handle, cur_mc_tr, exit_ts=now_ts, is_full_exit=False)
                    mc_bit_tr_mc = f" · <code>MC {format_usd(cur_mc_tr)}</code>{mult_tr}" if cur_mc_tr > 0 else ""
                    seller_tr_mc = _buyer_links(handle, chain=chain, wallet=ev_w_mc_low, bold=True)
                    trim_txt_mc = f'🟠 <b>{trim_lbl_mc}</b> · <a href="{gmgn_mc_u}">${sym_tr}</a> · <code>-{format_usd(usd_val)} · {rem_pct_mc:.0f}% left</code> · {seller_tr_mc}{mc_bit_tr_mc}'
                    rec["last_exit_push_ts"] = now_ts
                    fomo_radar.save_state()
                    for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                        await send_telegram_message(
                            client,
                            cfg,
                            trim_txt_mc,
                            chat_id=t_chat,
                            reply_to_message_id=t_reply_id,
                            message_thread_id=t_thread_id,
                            disable_notification=True,
                        )
                    logger.info("🟠 Multichain %s (%s): @%s -> $%s (-%.0f%%)", trim_lbl_mc, chain, handle, rec.get("symbol") or sym_hint, sold_pct_mc)
                return
            exited_set = rec.setdefault("exited_handles", set())
            if h_low in exited_set:
                return
            exited_set.add(h_low)
            rec.setdefault("exited_usd", {})[handle] = usd_val
            raw_ex_ts = rec.get("exit_events_ts") or []
            ex_wave: list[list[Any]] = []
            for it in raw_ex_ts:
                if isinstance(it, list) and len(it) >= 3:
                    if (now_ts - float(it[0])) <= 900.0:
                        ex_wave.append(it)
                elif isinstance(it, (int, float)) and (now_ts - float(it)) <= 900.0:
                    ex_wave.append([float(it), "", 0.0])
            ex_wave.append([now_ts, handle, round(usd_val, 1)])
            rec["exit_events_ts"] = ex_wave[-20:]

            is_mass = (
                not is_xfer_out_mc
                and len(ex_wave) >= 2
                and (now_ts - float(rec.get("mass_exit_alerted_at") or 0.0)) >= 900.0
            )
            is_solo_mc = bool(rec.get("is_solo_entry")) or len(init_buyers) <= 1
            is_lead_mc = (not lead_mc_low) or h_low == lead_mc_low or (bool(ev_w_mc_low) and ev_w_mc_low in bw_map_mc) or h_low in init_buyers
            if not is_mass:
                if (
                    (is_xfer_out_mc or is_solo_mc)
                    and is_lead_mc
                    and not rec.get("lead_exit_alerted")
                    and ca not in getattr(fomo_radar, "lead_exit_alerted_set", set())
                ):
                    rec["lead_exit_alerted"] = True
                    rec["last_exit_push_ts"] = now_ts
                    le_set_m = getattr(fomo_radar, "lead_exit_alerted_set", None)
                    if le_set_m is None:
                        le_set_m = set()
                        fomo_radar.lead_exit_alerted_set = le_set_m
                    le_set_m.add(ca)
                    _mark_learning_lead_exit(chain, ca)
                    if card_age_mc > 12 * 3600.0:
                        fomo_radar.save_state()
                        return
                    cur_mc_le = 0.0
                    tdata_le = await fetch_dex_token_cached(client, ca, ttl_sec=5.0, timeout=6.0, max_retries=0, chain=chain)
                    pairs_le = (tdata_le or {}).get("pairs") if isinstance(tdata_le, dict) else None
                    if isinstance(pairs_le, list) and pairs_le:
                        bp_le = select_best_pair(pairs_le, chain, ca)
                        if bp_le:
                            cur_mc_le = float(bp_le.get("marketCap") or bp_le.get("fdv") or 0.0)
                    sym_le = html.escape(str(rec.get("symbol") or sym_hint))
                    if _TRADER_STATS is not None:
                        _TRADER_STATS.record_exit(chain, ca, handle, cur_mc_le, exit_ts=now_ts, is_full_exit=True)
                    entry_mc_le = float(rec.get("entry_mcap") or 0.0)
                    delta_le, _ = _format_mc_delta(cur_mc_le, entry_mc_le)
                    mult_le = f" (<b>{delta_le}</b>)" if delta_le else ""
                    mc_bit_le_mc = f" · <code>MC {format_usd(cur_mc_le)}</code>{mult_le}" if cur_mc_le > 0 else ""
                    seller_mc_le = _buyer_links(handle, chain=chain, wallet=ev_w_mc_low, bold=True)
                    if is_xfer_out_mc:
                        lead_mc_txt = f'🚨 <b>MOVED OUT</b> · <a href="{gmgn_mc_u}">${sym_le}</a> · <code>-{moved_pct_mc:.0f}% xfer</code> · {seller_mc_le}{mc_bit_le_mc}'
                    else:
                        lead_mc_txt = f'🚪 <b>OUT</b> · <a href="{gmgn_mc_u}">${sym_le}</a> · <code>-{format_usd(usd_val)}</code> · {seller_mc_le}{mc_bit_le_mc}'
                    fomo_radar.save_state()
                    quiet_mc_ex = card_age_mc > 4 * 3600.0
                    for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                        await send_telegram_message(
                            client,
                            cfg,
                            lead_mc_txt,
                            chat_id=t_chat,
                            reply_to_message_id=t_reply_id,
                            message_thread_id=t_thread_id,
                            disable_notification=quiet_mc_ex,
                        )
                    _spawn_bg(_notify_position_guards_event(
                        client, cfg, chain=chain, ca=ca, kind="lead_exit",
                        detail=f"@{handle} {'moved out' if is_xfer_out_mc else 'exited'} ({f'-{moved_pct_mc:.0f}% xfer' if is_xfer_out_mc else f'-{format_usd(usd_val)}'})",
                        cur_mcap=cur_mc_le,
                    ))
                    logger.info("%s Multichain (%s): @%s -> $%s", "🚨 MOVED OUT" if is_xfer_out_mc else "🚪 OUT", chain, handle, rec.get("symbol") or sym_hint)
                    return
                fomo_radar.save_state()
                return

            if card_age_mc > 12 * 3600.0:
                fomo_radar.save_state()
                return
            cur_mc_val = 0.0
            tdata_s = await fetch_dex_token_cached(client, ca, ttl_sec=5.0, timeout=6.0, max_retries=0, chain=chain)
            pairs_s = (tdata_s or {}).get("pairs") if isinstance(tdata_s, dict) else None
            if isinstance(pairs_s, list) and pairs_s:
                bp_s = select_best_pair(pairs_s, chain, ca)
                if bp_s:
                    cur_mc_val = float(bp_s.get("marketCap") or bp_s.get("fdv") or 0.0)

            sym_esc = html.escape(str(rec.get("symbol") or sym_hint))
            if _TRADER_STATS is not None:
                _TRADER_STATS.record_exit(chain, ca, handle, cur_mc_val, exit_ts=now_ts, is_full_exit=True)
            entry_mc_s = float(rec.get("entry_mcap") or 0.0)
            delta_s, _ = _format_mc_delta(cur_mc_val, entry_mc_s)
            mult_s = f" (<b>{delta_s}</b>)" if delta_s else ""
            mc_bit_m_mc = f" · <code>MC {format_usd(cur_mc_val)}</code>{mult_s}" if cur_mc_val > 0 else ""

            rec["mass_exit_alerted_at"] = now_ts
            wave_by_h: dict[str, float] = {}
            for it in ex_wave:
                wh = str(it[1] or "").strip()
                wu = float(it[2] or 0.0)
                if wh:
                    wave_by_h[wh] = wave_by_h.get(wh, 0.0) + wu
            if len(wave_by_h) >= 2:
                ex_list = list(wave_by_h.items())[-4:]
                shown_cnt = len(wave_by_h)
            else:
                ex_list = list(rec.get("exited_usd", {}).items())[-max(2, min(4, len(ex_wave))):]
                shown_cnt = len(ex_list)
            rev_bw_mc_ex = {str(hv).strip().lower().lstrip("@"): str(wk) for wk, hv in (rec.get("buyers_wallets") or {}).items() if wk and hv}
            ex_parts = [
                f"{_buyer_links(h, chain=chain, wallet=rev_bw_mc_ex.get(str(h).strip().lower().lstrip('@'), ''), bold=False)} {format_usd(float(u))}"
                for h, u in ex_list
            ]
            sum_ex_u = sum(float(u) for _, u in ex_list)
            exit_txt = f'🚨 <b>WHALES OUT</b> · <a href="{gmgn_mc_u}">${sym_esc}</a> · <code>{shown_cnt} out · -{format_usd(sum_ex_u)}</code> · {" · ".join(ex_parts)}{mc_bit_m_mc}'
            fomo_radar.save_state()
            quiet_mc_m = card_age_mc > 4 * 3600.0
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, ca, rec.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    exit_txt,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=quiet_mc_m,
                )
            _spawn_bg(_notify_position_guards_event(
                client, cfg, chain=chain, ca=ca, kind="lead_exit",
                detail=f"{shown_cnt} whales out (-{format_usd(sum_ex_u)})",
                cur_mcap=cur_mc_val,
            ))
            logger.info("🚪 Multichain WHALES OUT (%s): @%s -> $%s ($%.0f)", chain, handle, rec.get("symbol") or sym_hint, usd_val)
        return

    # ── ВЕТКА 3: BUY (Zero-Spam Alpha Sniper: Early $45K–$600K / Midcap $600K–$3M) ─
    if alert_type != "buy" or usd_val < 200.0:
        return

    tdata = await fetch_dex_token_cached(client, ca, ttl_sec=12.0, timeout=8.0, max_retries=1, chain=chain)
    pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
    if not isinstance(pairs, list) or not pairs:
        return
    best_pair = select_best_pair(pairs, chain, ca)
    if not best_pair:
        return

    sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or sym_hint)
    if is_ignored_token(ca, sym_raw):
        return
    liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
    mcap = best_pair.get("marketCap") or best_pair.get("fdv")
    mcap_val = float(mcap or 0.0)
    if liq_usd < 8_000.0 or mcap_val < 15_000.0:
        return
    _is_tracked_mc_pre = ca in fomo_radar.tracked_alerts and bool((fomo_radar.tracked_alerts.get(ca) or {}).get("targets"))
    _mc_floor_pre = 22_000.0
    _liq_floor_pre = 12_000.0
    if not _is_tracked_mc_pre and (mcap_val < _mc_floor_pre or liq_usd < _liq_floor_pre):
        return

    age_min: float | None = _extract_pair_age_min(best_pair, pairs)
    conv = _compute_conviction(handle, chain, usd_val, prof)
    buys_chk, sells_chk, buys_pct_chk = extract_buys_sells(best_pair, age_min)
    is_breakout = _has_volume_breakout(best_pair, liq_usd)

    t_lock = _get_token_lock(ca)
    lock_held = False
    await t_lock.acquire()
    lock_held = True
    try:
        if fomo_radar.is_cross_source_duplicate(chain, "buy", handle, ca, ev_source, window_sec=90.0):
            return
        tracked_rec = fomo_radar.tracked_alerts.get(ca)
        has_card = bool(tracked_rec is not None and tracked_rec.get("targets"))
        if tracked_rec is not None and liq_usd >= 10_000.0 and mcap_val > float(tracked_rec.get("peak_mcap") or 0.0):
            tracked_rec["peak_mcap"] = mcap_val

        if _TRADER_STATS is not None and mcap_val > 0.0:
            _TRADER_STATS.record_entry(chain, ca, sym_raw, handle, mcap_val, usd_val, entry_liq=liq_usd)

        buyers_map = fomo_radar.token_buyers.setdefault(ca, {})
        now_ts = time.time()
        fomo_radar.token_updated_at[ca] = now_ts
        if not buyers_map or ca not in fomo_radar.token_first_buy_ts:
            fomo_radar.token_first_buy_ts[ca] = now_ts
        buyers_map[handle] = buyers_map.get(handle, 0.0) + usd_val
        prev_mc_buyer_ts = float((fomo_radar.token_buyer_ts.get(ca) or {}).get(handle.lower()) or 0.0)
        fomo_radar.record_buyer_ts(ca, handle, now_ts)

        active_buyers = {h: float(v or 0.0) for h, v in buyers_map.items() if float(v or 0.0) > 0.0}
        eval_buyers = active_buyers if has_card else fomo_radar.get_recent_buyers(ca, window_sec=2700.0)
        if not eval_buyers:
            eval_buyers = active_buyers
        pinned_vips_mc = getattr(_CALLOUTS, "pinned_vips", set()) if _CALLOUTS is not None else set()
        is_pinned_vip_mc = h_low in pinned_vips_mc
        ev_wallet_mc = str(ev.get("wallet") or ((prof or {}).get("evm") if isinstance(prof, dict) else "") or "").strip().lower()
        if has_card and ev_wallet_mc:
            fomo_radar.add_buyer_to_tracked(ca, ev_wallet_mc, handle)
        mc_ih = getattr(_CALLOUTS, "insider_hunter", None) if _CALLOUTS is not None else None
        raw_mc_ins = (
            mc_ih.is_tracked_insider(ev_wallet_mc)
            if (mc_ih is not None and ev_wallet_mc and hasattr(mc_ih, "is_tracked_insider"))
            else None
        )
        mc_insider_rec = raw_mc_ins if _is_proven_insider_record(raw_mc_ins) else None
        is_shadow_evm = bool(
            _ALPHA_HUNTER is not None
            and ev_wallet_mc
            and ev_wallet_mc in (_ALPHA_HUNTER.shadow_wallets or {})
            and len(((_ALPHA_HUNTER.shadow_wallets or {}).get(ev_wallet_mc) or {}).get("wins") or []) >= 2
        )
        is_insider_mc = bool(mc_insider_rec is not None or is_shadow_evm)
        buyer_tiers = {h: _get_multichain_tier(h, chain) for h in eval_buyers}
        non_muted_buyers = {h: u for h, u in eval_buyers.items() if buyer_tiers.get(h) != "muted"}
        combo_count = len(non_muted_buyers)
        total_combo_u = sum(non_muted_buyers.values())
        has_ultra_in_combo = any(
            buyer_tiers.get(h) in ("ultra", "ultra_boot", "vip") or h.lower() in pinned_vips_mc
            for h in non_muted_buyers
        )
        sent_milestones = fomo_radar.alerted_milestones.setdefault(ca, set())
        last_combo = float(fomo_radar.last_combo_ts.get(ca, 0.0))

        mc_lead_tier_pre = buyer_tiers.get(handle, "normal")
        mc_is_hw_pre = bool(
            mc_lead_tier_pre in ("ultra", "vip")
            or (is_pinned_vip_mc and mc_lead_tier_pre != "muted")
            or _is_clean_swing_trader(handle, chain)
            or bool(_TRADER_STATS and combo_count >= 2 and _TRADER_STATS.get_best_synergy(list(non_muted_buyers.keys()), chain_id=chain))
        )
        # Unconditionally feed 24h midcap accumulation tracker for non-muted buys >= $300 ($100K+ L2 / $150K+ core)
        mc_acc_min_mcap = 100_000.0 if chain in _L2_ALPHA_CHAINS else 150_000.0
        mc_acc_rec_pre: dict[str, Any] | None = None
        if mc_lead_tier_pre != "muted" and usd_val >= 300.0 and mc_acc_min_mcap <= mcap_val <= 10_000_000.0:
            mc_acc_rec_pre = fomo_radar.record_midcap_accum_buy(
                chain, ca, handle, usd_val, mcap_val,
                is_proven=(mc_is_hw_pre or is_shadow_evm),
                ts=now_ts,
            )

        # Для новых карточек режем тяжёлые монеты >$3.5M MC (24ч midcap_accum разрешён до $10M)
        if not has_card and mcap_val > 3_500_000.0:
            if mcap_val <= 10_000_000.0 and mc_lead_tier_pre != "muted":
                if f"{chain}:{ca}" in getattr(fomo_radar, "midcap_accum_alerted_set", set()):
                    return
                if evaluate_midcap_accumulation(mc_acc_rec_pre, best_pair, mcap_val, liq_usd, age_min, now_ts=now_ts, chain=chain) is None:
                    return
            else:
                return

        mc_sideways_pre = _is_sideways_accumulation_entry(
            best_pair, age_min, liq_usd, total_combo_u, usd_val
        )
        # Feed silent Pre-Chart Event Engine on EVM (Mode 1: high precision, zero spam)
        if mc_lead_tier_pre != "muted":
            if is_insider_mc:
                _PRE_CHART.record_event(chain, ca, "insider_buy", "Insider", ts=now_ts)
            elif mc_is_hw_pre:
                _PRE_CHART.record_event(chain, ca, "proven_buy", "Proven", ts=now_ts)
            else:
                _PRE_CHART.record_event(chain, ca, "whale_buy", "Whale", ts=now_ts)
            if prev_mc_buyer_ts > 0.0 and (now_ts - prev_mc_buyer_ts) >= 120.0 and usd_val >= 300.0:
                _PRE_CHART.record_event(chain, ca, "whale_add", "Whale Add", ts=now_ts)
        if f"{chain}:{ca}" in fomo_radar.sol_dex_paid_cache:
            _PRE_CHART.record_event(chain, ca, "dex_paid", "DEX Paid", ts=now_ts)
        if age_min is not None and age_min <= 45.0 and liq_usd >= 10_000.0:
            _PRE_CHART.record_event(chain, ca, "migration", "Fresh Pool", ts=now_ts)
        if detect_pre_chart_vol_ignition(best_pair, liq_usd):
            _PRE_CHART.record_event(chain, ca, "vol_ignition", "Vol Ignition", ts=now_ts)
        elif detect_pre_chart_holder_surge(best_pair, liq_usd):
            _PRE_CHART.record_event(chain, ca, "holder_surge", "Breadth", ts=now_ts)
        mc_pc_pre = _PRE_CHART.evaluate(chain, ca, best_pair=best_pair, liq_usd=liq_usd, is_fade_lead=(mc_lead_tier_pre == "muted"), now_ts=now_ts)
        if (
            not has_card
            and f"{chain}:{ca}" not in fomo_radar.sol_dex_paid_cache
            and 45_000.0 <= mcap_val <= 600_000.0
            and liq_usd >= 20_000.0
            and mc_pc_pre["signal_count"] >= 2
        ):
            dp_mc = await check_chain_dex_paid(client, chain, ca, fomo_radar.sol_dex_paid_cache)
            if dp_mc.get("is_paid"):
                _PRE_CHART.record_event(chain, ca, "dex_paid", "DEX Paid", ts=now_ts)
                mc_pc_pre = _PRE_CHART.evaluate(chain, ca, best_pair=best_pair, liq_usd=liq_usd, is_fade_lead=(mc_lead_tier_pre == "muted"), now_ts=now_ts)

        mc_ms: int | None = None
        trigger_kind = ""
        if has_card and tracked_rec is not None:
            init_b_mc = tracked_rec.get("initial_buyers") or set()
            if is_insider_mc or h_low in init_b_mc:
                await _maybe_send_backstage_insider_add(
                    client,
                    cfg,
                    fomo_radar,
                    tracked_rec,
                    chain=chain,
                    ca=ca,
                    wallet=ev_wallet_mc,
                    label=handle,
                    usd_val=usd_val,
                    cur_mcap=mcap_val,
                    is_proven=is_insider_mc,
                )
            if combo_count >= 3 and total_combo_u >= 1_500.0:
                cand_ms = next((m for m in (10, 5, 3) if combo_count >= m), None)
                if cand_ms is not None and cand_ms not in sent_milestones:
                    if cand_ms >= 10 or last_combo <= 0.0 or (now_ts - last_combo) >= 900.0:
                        mc_ms = cand_ms
                        trigger_kind = "combo"
        elif mc_sideways_pre and not sent_milestones and mcap_val <= 5_000_000.0 and usd_val >= 6_000.0:
            mc_ms = 2 if combo_count >= 2 else 1
            trigger_kind = "sideways_whale"
        elif is_pinned_vip_mc and tier != "muted" and not sent_milestones and (35_000.0 if chain in _L2_ALPHA_CHAINS else 45_000.0) <= mcap_val <= 1_500_000.0 and liq_usd >= (15_000.0 if chain in _L2_ALPHA_CHAINS else 18_000.0) and usd_val >= 500.0:
            mc_ms = 2 if combo_count >= 2 else 1
            trigger_kind = "ultra_solo"
        elif mcap_val < (35_000.0 if chain in _L2_ALPHA_CHAINS else 45_000.0) or liq_usd < (15_000.0 if chain in _L2_ALPHA_CHAINS else 18_000.0):
            # v12.5 Ultra-lowcap high-WR lane ($22K-$45K, Liq>=$12K) strictly for high-WR FOMO traders / 2+ combos
            is_hw_mc = bool(
                tier in ("ultra", "vip")
                or (is_pinned_vip_mc and tier != "muted")
                or is_shadow_evm
                or _is_clean_swing_trader(handle, chain)
            )
            if 22_000.0 <= mcap_val < 45_000.0 and liq_usd >= 12_000.0:
                if combo_count >= 2 and total_combo_u >= 800.0 and 2 not in sent_milestones:
                    mc_ms = 2
                    trigger_kind = "combo"
                elif not sent_milestones and not conv["is_dust"] and is_hw_mc and usd_val >= 500.0:
                    mc_ms = 1
                    trigger_kind = "ultra_solo"
            if mc_ms is None:
                return
        elif mcap_val <= 1_500_000.0:
            # Active Early/Midcap Alpha: $45K..$1.5M MC, Liq >= $18K (unblocked high-WR FOMO buys!)
            has_proven_duo_mc = bool(_TRADER_STATS and combo_count >= 2 and _TRADER_STATS.get_best_synergy(list(non_muted_buyers.keys()), chain_id=chain))
            is_hw_mc = bool(
                tier in ("ultra", "vip")
                or (is_pinned_vip_mc and tier != "muted")
                or is_shadow_evm
                or _is_clean_swing_trader(handle, chain)
            )
            if (
                (combo_count >= 2 and (has_proven_duo_mc or has_ultra_in_combo) and total_combo_u >= 750.0)
                or (combo_count >= 2 and total_combo_u >= 900.0)
                or (combo_count >= 3 and total_combo_u >= 1_500.0)
            ):
                cand_ms = next((m for m in (10, 5, 3, 2) if combo_count >= m), None)
                if cand_ms is not None and cand_ms not in sent_milestones:
                    if cand_ms >= 10 or last_combo <= 0.0 or (now_ts - last_combo) >= 900.0:
                        mc_ms = cand_ms
                        trigger_kind = "combo"
            elif not sent_milestones and not conv["is_dust"]:
                if is_hw_mc and usd_val >= 500.0:
                    mc_ms = 1
                    trigger_kind = "ultra_solo"
                elif usd_val >= 1_000.0:
                    mc_ms = 1
                    trigger_kind = "whale_solo"
        else:
            # Коридор Midcap Breakout: $1.5M..$3.5M MC, Liq >= $35K, 2+ non-muted whales
            if (
                liq_usd >= 35_000.0
                and combo_count >= 2
                and total_combo_u >= 2_500.0
            ):
                cand_ms = next((m for m in (10, 5, 3, 2) if combo_count >= m), None)
                if cand_ms is not None and cand_ms not in sent_milestones:
                    if cand_ms >= 10 or last_combo <= 0.0 or (now_ts - last_combo) >= 900.0:
                        mc_ms = cand_ms
                        trigger_kind = "combo"

        if (
            (mc_ms is None or trigger_kind == "whale_solo")
            and not has_card
            and not sent_milestones
            and not conv["is_dust"]
            and (35_000.0 if chain in _L2_ALPHA_CHAINS else 45_000.0) <= mcap_val <= 600_000.0
            and liq_usd >= (15_000.0 if chain in _L2_ALPHA_CHAINS else 20_000.0)
            and mc_pc_pre["ready"]
            and usd_val >= 300.0
        ):
            mc_ms = 1
            trigger_kind = "pre_pump"

        mc_acc_ev: dict[str, Any] | None = None
        if (
            mc_ms is None
            and not has_card
            and mc_lead_tier_pre != "muted"
            and f"{chain}:{ca}" not in getattr(fomo_radar, "midcap_accum_alerted_set", set())
        ):
            if mc_acc_rec_pre is not None:
                mc_acc_ev = evaluate_midcap_accumulation(mc_acc_rec_pre, best_pair, mcap_val, liq_usd, age_min, now_ts=now_ts, chain=chain)
            if mc_acc_ev is not None:
                mc_ms = 2
                trigger_kind = "midcap_accum"
                eval_buyers = mc_acc_ev["buyers"]
                combo_count = int(mc_acc_ev["whale_cnt"])
                total_combo_u = float(mc_acc_ev["total_usd"])
                non_muted_buyers = dict(eval_buyers)

        mc_dip_ev: dict[str, Any] | None = None
        if (
            mc_ms is None
            and not has_card
            and not sent_milestones
            and mc_lead_tier_pre != "muted"
            and mc_is_hw_pre
            and usd_val >= 500.0
            and f"{chain}:{ca}" not in getattr(fomo_radar, "smart_dip_alerted_set", set())
        ):
            mc_dip_ev = evaluate_smart_dip_reclaim(
                best_pair, mcap_val, liq_usd, age_min,
                has_proven_whale=True, whale_buy_usd=usd_val, chain=chain,
            )
            if mc_dip_ev is not None:
                mc_ms = 2
                trigger_kind = "smart_dip_reclaim"

        if mc_ms is None:
            return

        # Avoid duplicating a fresh solo CALLOUTS card within 30m (allow multi-whale / breakout setups)
        if not has_card and _CALLOUTS is not None:
            co_ac_mc = (getattr(_CALLOUTS, "active_callouts", None) or {}).get((chain, ca))
            if isinstance(co_ac_mc, dict) and (now_ts - float(co_ac_mc.get("entry_ts") or 0.0)) <= 1800.0:
                if combo_count < 2 and trigger_kind not in ("god", "pre_pump", "midcap_accum", "smart_dip_reclaim"):
                    return

        if has_card and tracked_rec is not None:
            if await _send_scale_in_reply(
                client,
                cfg,
                fomo_radar,
                ca,
                sym_raw,
                non_muted_buyers,
                mcap_val,
                liq_usd,
                tracked_rec.get("targets"),
                milestone_code=mc_ms,
                chain=chain,
            ):
                sent_milestones.add(mc_ms)
                fomo_radar.last_combo_ts[ca] = time.time()
                fomo_radar.mark_token_activity(ca, is_mature=_is_mature_token(mcap_val, age_min))
                fomo_radar.save_state()
                logger.info("🔥 Multichain SCALE-IN (%s): $%s (%s)", chain, sym_raw, _ru_whales(combo_count))
            return

        if combo_count < 5 and trigger_kind not in ("sideways_whale", "insider_solo"):
            chase_blocked, chase_reason = _check_anti_chase(
                best_pair, age_min, is_solo=(trigger_kind in ("ultra_solo", "whale_solo"))
            )
            if chase_blocked:
                logger.info("🛑 Multichain Anti-Chase blocked (%s) $%s: %s", chain, sym_raw, chase_reason)
                return

        # Cross-topic security blocklist cache
        if fomo_radar.is_security_blocked(chain, ca):
            return

        # Copycat ticker guard (before spending GoPlus/Honeypot/chart resources)
        is_copycat_mc, _orig_mc_ca = _is_recent_copycat_ticker(fomo_radar, chain, ca, sym_raw)
        if is_copycat_mc and not (combo_count >= 3 and total_combo_u >= 2500.0):
            logger.info("🛡 Multichain copycat ticker blocked (%s/%s): $%s (%s)", chain, trigger_kind, sym_raw, ca[:10])
            return

        # Auto-Pilot Circuit Breaker
        cb_mc = _CIRCUIT_BREAKER.evaluate_setup(topic_slot, trigger_kind, chain, _LEARNING_LEDGER, now_ts=now_ts)
        if cb_mc.get("shadow_only"):
            logger.info("⚡ CircuitBreaker shadow-only %s/%s (%s): $%s (%s)", topic_slot, trigger_kind, chain, sym_raw, cb_mc.get("reason"))
            _record_learning_alert(
                chain=chain, ca=ca, symbol=sym_raw, source=topic_slot, setup=trigger_kind,
                entry_mcap=mcap_val, liq_usd=liq_usd, whales=max(combo_count, 1), lead=handle, shadow_only=True,
            )
            return

        # Entry volume & buy-pressure gate (before incubation/GoPlus/Honeypot)
        if not has_card:
            vq_ok_mc, vq_r_mc = check_entry_volume_quality(
                best_pair, mcap_val, liq_usd, age_min=age_min, pairs=pairs,
                whale_count=max(combo_count, 1), chain=chain,
            )
            if not vq_ok_mc:
                logger.info("🛡 Multichain volume gate blocked (%s/%s) $%s: %s", chain, trigger_kind, sym_raw, vq_r_mc)
                return

        # Capture whale entry reference BEFORE 60s hold incubation
        whale_entry_mcap_mc = float((mc_acc_ev or {}).get("avg_entry_mcap") or 0.0) or mcap_val
        whale_entry_ts_mc = float((mc_acc_ev or {}).get("first_ts") or 0.0) or now_ts
        hold_60s_mc = False
        # Universal 60s Hold-Confirmation incubator for early/sub-$250K EVM entries
        if (
            _EARLY_HOLD_CONFIRM_SEC > 0.0
            and (combo_count < 3 or mcap_val < 100_000.0)
            and (mcap_val < 250_000.0 or (age_min is not None and age_min < 180.0))
        ):
            t_lock.release()
            lock_held = False
            ok_h_mc, fresh_bp_mc, fresh_pairs_mc = await _incubate_early_token(
                client, cfg, fomo_radar, stats,
                chain=chain, ca=ca, sym_raw=sym_raw,
                entry_mcap=mcap_val, entry_liq=liq_usd, min_liq=(12_000.0 if mcap_val < 45_000.0 else 18_000.0),
                watch_handles=list(non_muted_buyers.keys()),
                watch_wallets=([ev_wallet_mc] if ev_wallet_mc else None),
                min_mc_ratio=0.90, min_buys_ratio=0.50, skip_dead_vol=(combo_count >= 2),
            )
            if not ok_h_mc:
                return
            hold_60s_mc = True
            await t_lock.acquire()
            lock_held = True
            if (fomo_radar.tracked_alerts.get(ca) or {}).get("targets") or mc_ms in fomo_radar.alerted_milestones.get(ca, set()):
                return
            if fresh_bp_mc is not None:
                best_pair = fresh_bp_mc
                pairs = fresh_pairs_mc
                mcap = best_pair.get("marketCap") or best_pair.get("fdv")
                mcap_val = float(mcap or mcap_val)
                liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or liq_usd)
                age_min = _extract_pair_age_min(best_pair, pairs)
                buys_chk, sells_chk, buys_pct_chk = extract_buys_sells(best_pair, age_min)
        elif trigger_kind in ("midcap_accum", "smart_dip_reclaim") or (mcap_val >= 250_000.0 and combo_count >= 3):
            hold_60s_mc = True

        # Strict fail-closed EVM Firewall + DEX Paid + chart + Twitter check in parallel
        links_mc = dict(extract_links({}, best_pair))
        tw_url_mc = links_mc.get("twitter", "")
        fw_mc_coro = evaluate_evm_firewall(
            client, chain, ca, best_pair, age_min,
            alpha_hunter=_ALPHA_HUNTER, mcap_val=mcap_val, liq_usd=liq_usd,
        )
        dp_coro = check_chain_dex_paid(client, chain, ca, fomo_radar.sol_dex_paid_cache)
        chart_coro = _render_live_chart_for_pair(
            client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct_chk, network=chain,
            whale_entry_ts=whale_entry_ts_mc, whale_entry_mcap=whale_entry_mcap_mc,
        )
        tw_ok_mc = True
        if tw_url_mc:
            (fw_mc_ok, fw_mc_reason, mc_sec), dp_info, chart_png, tw_ok_mc = await asyncio.gather(
                fw_mc_coro, dp_coro, chart_coro, verify_twitter_url(client, tw_url_mc)
            )
        else:
            (fw_mc_ok, fw_mc_reason, mc_sec), dp_info, chart_png = await asyncio.gather(fw_mc_coro, dp_coro, chart_coro)
        if not fw_mc_ok:
            if _should_cache_security_block(fw_mc_reason):
                fomo_radar.mark_security_blocked(chain, ca, fw_mc_reason, now_ts=now_ts)
            logger.info("🛡 Multichain firewall blocked (%s/%s) $%s: %s", chain, trigger_kind, sym_raw, fw_mc_reason)
            return
        mc_sec_ok = bool(mc_sec.get("ok"))
        creator_addr = str(mc_sec.get("creator_address") or "").strip().lower()
        r_meta_mc = None
        is_wash_mc = False
        mc_w_dev = (
            _ALPHA_HUNTER.get_winner_dev(creator_addr, chain, exclude_token=ca)
            if (_ALPHA_HUNTER is not None and creator_addr)
            else None
        )
        mc_sideways = _is_sideways_accumulation_entry(
            best_pair,
            age_min,
            liq_usd,
            total_combo_u,
            usd_val,
            top10_pct=float(mc_sec.get("top10_pct") or 0.0),
            dev_pct=float(mc_sec.get("dev_pct") or 0.0),
        )
        if trigger_kind == "sideways_whale" and not mc_sideways:
            return
        mc_sec_text = str(mc_sec.get("sec_text") or "")
        if is_wash_mc:
            mc_sec_text = f"{mc_sec_text} · ⚠️ Wash volume" if mc_sec_text else "⚠️ Wash volume"
        is_dex_paid_mc = bool(isinstance(dp_info, dict) and dp_info.get("is_paid"))
        is_cto_mc = bool(isinstance(dp_info, dict) and dp_info.get("is_cto"))
        boost_amt_mc = int((dp_info or {}).get("boost_amount") or 0) if isinstance(dp_info, dict) else 0

        symbol = html.escape(sym_raw)
        chain_tag = "ETH" if chain == "ethereum" else chain.upper()
        first_mc_ts = fomo_radar.get_recent_first_buy_ts(ca, list(non_muted_buyers.keys()))
        elapsed_s = max(0.0, now_ts - first_mc_ts)
        speed_lbl = "&lt;1m" if elapsed_s < 60.0 else (f"{int(round(elapsed_s / 60.0))}m" if elapsed_s < 3600.0 else f"{elapsed_s / 3600.0:.1f}h")

        syn_mc = (
            _TRADER_STATS.get_best_synergy(list(non_muted_buyers.keys()), chain_id=chain)
            if (_TRADER_STATS is not None and trigger_kind != "ultra_solo")
            else None
        )
        mc_ultras = sum(1 for h in non_muted_buyers if buyer_tiers.get(h) in ("ultra", "ultra_boot"))
        mc_vips = sum(1 for h in non_muted_buyers if buyer_tiers.get(h) in ("ultra", "ultra_boot", "vip"))
        alpha_mc = compute_alpha_score(
            whale_count=(1 if trigger_kind == "ultra_solo" else combo_count),
            ultra_count=mc_ultras,
            vip_count=mc_vips,
            has_synergy=bool(syn_mc),
            conv_ratio=float(conv.get("ratio") or 0.0),
            total_buy_usd=(usd_val if trigger_kind == "ultra_solo" else total_combo_u),
            elapsed_s=elapsed_s,
            top10_pct=float(mc_sec.get("top10_pct") or 0.0),
            bundle_pct=0.0,
            dev_pct=float(mc_sec.get("dev_pct") or 0.0),
            buys_pct=buys_pct_chk,
            has_breakout=is_breakout,
            is_dex_paid=is_dex_paid_mc,
        )
        if mc_w_dev is not None:
            alpha_mc = min(100, alpha_mc + 15)
        if mc_sideways:
            alpha_mc = min(100, alpha_mc + 14)
        if is_insider_mc:
            alpha_mc = min(100, alpha_mc + 12)

        vol_m5_val_chk = float((best_pair.get("volume") or {}).get("m5") or 0.0)
        vl_m5_ratio = (vol_m5_val_chk / liq_usd) if liq_usd > 0.0 else 0.0
        has_vol_explosion = bool(vl_m5_ratio >= 2.5 and buys_pct_chk is not None and buys_pct_chk >= 58)
        if has_vol_explosion:
            alpha_mc = min(100, alpha_mc + 10)

        raw_mc_tags: list[str] = []
        if trigger_kind == "micro_cap":
            raw_mc_tags.append("🔴 HIGH RISK")
        if is_insider_mc:
            raw_mc_tags.append("🕵️ INSIDER")
        if mc_w_dev is not None:
            raw_mc_tags.append("🏆 PROVEN DEV")
        if mc_sideways and trigger_kind != "sideways_whale":
            raw_mc_tags.append("💎 SIDEWAYS + WHALE")
        if is_copycat_mc:
            raw_mc_tags.append("⚠️ COPYCAT")
        if conv["is_high"]:
            raw_mc_tags.append(f"⚡ {conv['ratio']:.1f}× size")
        if is_dex_paid_mc:
            raw_mc_tags.append("💎 DEX PAID")
            fomo_radar.dex_paid_seen[f"paid:{ca}"] = time.time()
        if is_cto_mc:
            raw_mc_tags.append("👑 CTO")
        if boost_amt_mc > 0:
            raw_mc_tags.append(f"⚡ BOOST {boost_amt_mc}")
        if trigger_kind == "pre_pump" and mc_pc_pre.get("conviction_tier") == "conviction":
            raw_mc_tags.append("CONVICTION")
        if trigger_kind not in ("micro_cap", "pre_pump", "sideways_whale", "insider_solo", "ultra_solo", "whale_solo"):
            raw_mc_tags.append(_ru_whales(combo_count))

        tags = cap_header_tags(chain_tag, raw_mc_tags, max_extra=2)
        extra_mc_tags = tags[1:]
        extra_mc_s = f" <i>({' · '.join(extra_mc_tags)})</i>" if extra_mc_tags else ""
        extra_mc_spd = f" <i>({' · '.join(extra_mc_tags + [speed_lbl])})</i>"

        if trigger_kind == "micro_cap":
            title_line = f"⚡ <b>MICRO-CAP · ${symbol}</b> · <code>{chain_tag}</code>{extra_mc_s}"
        elif trigger_kind == "smart_dip_reclaim":
            dd_lbl_mc = f"-{(mc_dip_ev or {}).get('drawdown_pct', 0):.0f}% dip"
            title_line = f"🟢 <b>SMART DIP RECLAIM · ${symbol}</b> · <code>{chain_tag}</code> <i>({dd_lbl_mc})</i>"
        elif trigger_kind == "midcap_accum":
            title_line = f"💎 <b>MIDCAP ACCUM · ${symbol}</b> · <code>{chain_tag}</code>{extra_mc_s}"
        elif trigger_kind == "pre_pump":
            title_line = f"⚡ <b>PRE-PUMP · ${symbol}</b> · <code>{chain_tag}</code>{extra_mc_s}"
        elif trigger_kind == "sideways_whale":
            title_line = f"💎 <b>WHALE DIP · ${symbol}</b> · <code>{chain_tag}</code>{extra_mc_s}"
        elif trigger_kind == "ultra_solo":
            title_line = f"👑 <b>VIP · ${symbol}</b> · <code>{chain_tag}</code>{extra_mc_s}"
        elif trigger_kind == "whale_solo":
            title_line = f"🐳 <b>WHALE · ${symbol}</b> · <code>{chain_tag}</code>{extra_mc_s}"
        else:
            title_line = f"{_ui_emoji('combo')} <b>{max(2, combo_count)} WHALES · ${symbol}</b> · <code>{chain_tag}</code>{extra_mc_spd}"

        lead_avg_b = _TRADER_STATS.format_badge(handle, chain_id=chain) if _TRADER_STATS is not None else ""
        lead_meta: list[str] = [f"<b>{format_usd(usd_val)}</b>"]
        if lead_avg_b:
            lead_meta.append(lead_avg_b)
        if balance_usd >= 100_000.0:
            lead_meta.append(f"bal {format_usd(balance_usd)}")
        mc_lead_w = str(ev.get("wallet") or (prof or {}).get("evm") or "")
        mc_lead_html = _buyer_links(handle, chain=chain, wallet=mc_lead_w, bold=True, token_ca=ca)
        lead_meta_s = " · ".join(lead_meta)
        lead_pfx = "🕵️" if is_insider_mc else "↳"
        subtitle_line = f"{lead_pfx} {mc_lead_html} · {lead_meta_s}"
        if mc_w_dev is not None:
            wd_sym = html.escape(str(mc_w_dev.get("symbol") or "TOKEN"))
            wd_m = float(mc_w_dev.get("peak_mult") or 0.0)
            subtitle_line += f"\n🏆 <i>Dev previously launched ${wd_sym} (×{wd_m:.1f})</i>"

        is_combo_mc = bool(trigger_kind != "ultra_solo" and len(non_muted_buyers) >= 2)
        head_lines: list[str] = [title_line]
        if is_combo_mc:
            if mc_w_dev is not None:
                wd_sym = html.escape(str(mc_w_dev.get("symbol") or "TOKEN"))
                wd_m = float(mc_w_dev.get("peak_mult") or 0.0)
                head_lines.append(f"🏆 <i>Dev previously launched ${wd_sym} (×{wd_m:.1f})</i>")
        else:
            head_lines.append(subtitle_line)
        if r_meta_mc is not None:
            head_lines.append(f"🚨 <b>SERIAL RUGGER</b> <i>({int(r_meta_mc.get('count') or 2)} rugs)</i>")
        if is_combo_mc:
            ranked_b = sorted(non_muted_buyers.items(), key=lambda x: x[1], reverse=True)
            lead_key_mc = str(handle or "").strip().lower().lstrip("@")
            lead_chosen_mc = next((h for h, _ in ranked_b if h.strip().lower().lstrip("@") == lead_key_mc), ranked_b[0][0])
            b_items: list[str] = []
            mc_bw_map = _resolve_buyers_wallets_map(chain, non_muted_buyers, handle, mc_lead_w)
            rev_bw_mc = {str(hv).strip().lower().lstrip("@"): str(wk) for wk, hv in (mc_bw_map or {}).items() if wk and hv}
            for h, u in ranked_b[:8]:
                b_badge = _TRADER_STATS.format_trader_edge_badge(h, chain_id=chain, buy_usd=float(u or 0.0)) if _TRADER_STATS else ""
                b_lbl = f" <i>({b_badge})</i>" if b_badge else ""
                is_lead_mc = h == lead_chosen_mc
                h_k_mc = h.strip().lower().lstrip("@")
                w_hint_mc = (mc_lead_w if is_lead_mc and mc_lead_w else "") or rev_bw_mc.get(h_k_mc, "")
                b_items.append(
                    f"{_buyer_links(h, chain=chain, wallet=w_hint_mc, bold=is_lead_mc, include_wallet_links=is_lead_mc, token_ca=ca)}{b_lbl} {format_usd(u)}"
                )
            if len(ranked_b) >= 4:
                p_lines = [" · ".join(b_items[j : j + 2]) for j in range(0, len(b_items), 2)]
                if len(ranked_b) > 8:
                    p_lines.append(f"<i>+{len(ranked_b) - 8} more</i>")
                head_lines.append(
                    f"<blockquote expandable><b>In {format_usd(total_combo_u)} ({len(ranked_b)} whales)</b>\n"
                    + "\n".join(p_lines)
                    + "</blockquote>"
                )
            else:
                head_lines.append(
                    f"↳ <b>{format_usd(total_combo_u)}</b> · " + " · ".join(b_items)
                )

        vol_h1 = (best_pair.get("volume") or {}).get("h1")
        vol_m5_mc = (best_pair.get("volume") or {}).get("m5")
        pc_m5 = (best_pair.get("priceChange") or {}).get("m5")
        pc_h1 = (best_pair.get("priceChange") or {}).get("h1")
        buys, sells, buys_pct = buys_chk, sells_chk, buys_pct_chk
        if is_dex_paid_mc:
            _PRE_CHART.record_event(chain, ca, "dex_paid", "DEX Paid", ts=now_ts)
        if mc_w_dev is not None:
            _PRE_CHART.record_event(chain, ca, "proven_dev", "Proven Dev", ts=now_ts)
        mc_pc_final = _PRE_CHART.evaluate(
            chain,
            ca,
            best_pair=best_pair,
            liq_usd=liq_usd,
            top10_pct=float(mc_sec.get("top10_pct") or 0.0),
            is_rugger=(r_meta_mc is not None),
            is_fade_lead=(mc_lead_tier_pre == "muted"),
            now_ts=now_ts,
        )
        mc_catalyst = detect_onchain_catalyst(
            best_pair,
            liq_usd,
            buys_pct,
            is_dex_paid=is_dex_paid_mc,
            boost_amt=boost_amt_mc,
            insider_cnt=(1 if is_insider_mc else 0),
            whale_cnt=max(combo_count, 1),
            pre_chart=mc_pc_final["timeline"],
        )
        mc_proven_pre = sum(1 for h in non_muted_buyers if buyer_tiers.get(h) in ("ultra", "vip")) + (1 if mc_is_hw_pre and not non_muted_buyers else 0)
        mc_conv_ev = evaluate_conviction_entry_badge(
            setup=trigger_kind,
            mcap_val=mcap_val,
            liq_usd=liq_usd,
            best_pair=best_pair,
            whale_entry_mcap=whale_entry_mcap_mc,
            hold_60s_confirmed=hold_60s_mc,
            whale_count=max(combo_count, 1),
            proven_count=mc_proven_pre,
            top10_pct=float(mc_sec.get("top10_pct") or 0.0),
            dev_pct=float(mc_sec.get("dev_pct") or 0.0),
        )
        mc_conv_line = format_conviction_entry_line(mc_conv_ev)
        if mc_conv_line:
            head_lines.append(mc_conv_line)
        head_lines.append(
            build_metrics_blockquote(
                mcap,
                liq_usd,
                vol_h1,
                pc_m5,
                pc_h1,
                age_min,
                sec_text=mc_sec_text,
                buys=buys,
                sells=sells,
                buys_pct=buys_pct,
                vol_m5=vol_m5_mc,
                catalyst=mc_catalyst,
                pre_chart="",
                entry_plan="",
            )
        )
        if tw_url_mc and not tw_ok_mc:
            links_mc.pop("twitter", None)
        soc_s = format_socials_inline(links_mc)
        if soc_s:
            head_lines.append(soc_s)
        head_lines.append(f"<code>{html.escape(ca)}</code>")

        exp_label, exp_tpl = _MULTICHAIN_EXPLORERS[chain]
        dex_url = str(
            best_pair.get("url")
            or (f"https://www.geckoterminal.com/x-layer/tokens/{ca}" if chain == "xlayer" else f"https://dexscreener.com/{chain}/{ca}")
        )
        markup = build_pro_keyboard(
            cfg=cfg,
            token_address=ca,
            dex_url=dex_url,
            tx_url=exp_tpl.format(ca=ca),
            cur_mcap=mcap,
            entry_mcap=mcap_val,
            topic_slot=topic_slot,
            handle=handle,
            tx_label=exp_label,
            chain=chain,
        )
        mc_quiet = bool(mc_w_dev is None and not mc_sideways and alpha_mc < 66 and combo_count < 3)
        targets = await broadcast_alert(
            client,
            cfg,
            topic_slot,
            "\n".join(head_lines),
            markup,
            photo_bytes=chart_png,
            disable_notification=mc_quiet,
            meta={"entry_mcap": mcap_val, "ca": ca, "chain": chain},
        )
        if targets:
            sent_milestones.add(mc_ms)
            if mc_ms >= 2:
                fomo_radar.last_combo_ts[ca] = time.time()
            stats.alerts_sent += 1
            fomo_radar.mark_token_activity(ca, is_mature=_is_mature_token(mcap_val, age_min))
            fomo_radar.register_alert_for_exit_tracking(
                token_address=ca,
                symbol=sym_raw,
                entry_mcap=mcap_val,
                targets=targets,
                buyer_wallet=mc_lead_w,
                handle=handle,
                pool_address=str(best_pair.get("pairAddress") or ""),
                chain=chain,
                creator_wallet=creator_addr,
                alpha_score=alpha_mc,
                setup=trigger_kind,
                source=topic_slot,
                lead=handle,
                buyers_wallets_map=_resolve_buyers_wallets_map(chain, non_muted_buyers, handle, mc_lead_w),
                is_solo_entry=(trigger_kind in ("ultra_solo", "whale_solo", "insider_solo", "sideways_whale") or combo_count <= 1),
                entry_liq=liq_usd,
                whale_entry_mcap=whale_entry_mcap_mc,
                whale_entry_ts=whale_entry_ts_mc,
            )
            if _TRADER_STATS is not None and mcap_val > 0:
                _TRADER_STATS.mark_alerted(
                    chain, ca, sym_raw, mcap_val, alert_liq=liq_usd, alpha_score=alpha_mc
                )
            rec_mc = fomo_radar.tracked_alerts.get(ca)
            if rec_mc is not None and mc_sec_text:
                rec_mc["sec_text"] = mc_sec_text
                fomo_radar.save_state()
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                hld_bq_mc = _build_multichain_holders_blockquote(chain, ca, sec_data=mc_sec)
                _spawn_bg(_CLOUD_BRIDGE.push_sync(client, snapshots=[{"ca": ca, "holders_html": hld_bq_mc}]))
            logger.info("🔥 Multichain %s (%s): $%s (MC %s, Liq %s)", trigger_kind.upper(), chain, sym_raw, format_usd(mcap_val), format_usd(liq_usd))
            if trigger_kind == "midcap_accum" and hasattr(fomo_radar, "midcap_accum_alerted_set"):
                fomo_radar.midcap_accum_alerted_set.add(f"{chain}:{ca}")
            if trigger_kind == "smart_dip_reclaim" and hasattr(fomo_radar, "smart_dip_alerted_set"):
                fomo_radar.smart_dip_alerted_set.add(f"{chain}:{ca}")
            _record_learning_alert(
                chain=chain,
                ca=ca,
                symbol=sym_raw,
                source=topic_slot,
                setup=trigger_kind,
                entry_mcap=mcap_val,
                liq_usd=liq_usd,
                alpha_score=alpha_mc,
                whales=max(combo_count, 1),
                lead=handle,
                lead_wallet=mc_lead_w,
                msg_id=int(targets[0][1]),
                thread_id=targets[0][2],
            )
            _spawn_bg(_paper_try_open_meme(
                client, cfg, chain=chain, ca=ca, symbol=sym_raw, setup=trigger_kind,
                entry_mcap=mcap_val, liq_usd=liq_usd,
                conviction_tier=str((mc_conv_ev or {}).get("tier") or "buy_05x"),
                lead=handle, whales=max(combo_count, 1),
                signal_url=_build_group_signal_url(targets[0][0], int(targets[0][1]), targets[0][2]),
            ))
            mc_proven_cnt = sum(1 for h in non_muted_buyers if buyer_tiers.get(h) in ("ultra", "vip"))
            evm_apex = passes_apex_midcap_conviction_gate(
                mcap_val=mcap_val,
                liq_usd=liq_usd,
                age_min=age_min,
                wallet_count=max(combo_count, 1),
                proven_count=mc_proven_cnt,
                total_buy_usd=total_combo_u,
                single_buy_usd=usd_val,
                size_mult=float(conv.get("ratio") or 1.0),
                sec_ok=mc_sec_ok,
                has_rug_flag=(r_meta_mc is not None),
                top10_pct=float(mc_sec.get("top10_pct") or 0.0),
                creator_pct=float(mc_sec.get("dev_pct") or 0.0),
                bundle_pct=0.0,
            ) and _passes_apex_volume_gate(
                best_pair, liq_usd, whale_count=max(combo_count, 1), mcap_val=mcap_val, age_min=age_min
            )
            if evm_apex:
                evm_apex_lbl = f"{combo_count} WALLETS" if combo_count >= 2 else "CONVICTION"
                evm_apex_lines = [
                    f"<b>Lead:</b> {mc_lead_html} ({format_usd(usd_val)}) · <b>Total:</b> {combo_count} ({format_usd(total_combo_u)})",
                    build_metrics_blockquote(mcap_val, liq_usd, age_min=age_min, sec_text=mc_sec_text).replace("<blockquote>", "").replace("</blockquote>", ""),
                ]
                _spawn_bg(
                    _mirror_apex_signal(
                        client,
                        cfg,
                        source=f"EVM · {chain_tag}",
                        dedup_key=ca,
                        title=f"${symbol} · {evm_apex_lbl}",
                        body_lines=evm_apex_lines,
                        ca=ca,
                        chain=chain,
                        entry_mcap=mcap_val,
                        liq_usd=liq_usd,
                        age_min=age_min,
                        dossier_handle=handle,
                        markup=markup,
                        photo_bytes=chart_png,
                    )
                )
    finally:
        if lock_held:
            t_lock.release()


def _is_valid_sol_ws_pubkey(pk: str) -> bool:
    s = str(pk or "").strip()
    if not _VALID_SOL_MINT_RE.match(s):
        return False
    # Reject lowercased base58 pubkeys (Helius logsSubscribe rejects them with -32602)
    if s == s.lower() and any(c.isalpha() for c in s):
        return False
    return True


def _is_d1_insider_pruned(wallet: str) -> bool:
    w_s = str(wallet or "").strip()
    if not w_s:
        return False
    sol_ws_ih = getattr(_CALLOUTS, "insider_hunter", None) if _CALLOUTS is not None else None
    ins_map = getattr(sol_ws_ih, "insiders", None) if sol_ws_ih is not None else None
    if not isinstance(ins_map, dict):
        return False
    w_low = w_s.lower()
    rec = ins_map.get(w_s) or ins_map.get(w_low)
    if rec is None:
        for ik, iv in ins_map.items():
            if str(ik).lower() == w_low and isinstance(iv, dict):
                rec = iv
                break
    return bool(isinstance(rec, dict) and rec.get("status") == "pruned")


def _is_sol_insider_pruned(wallet: str) -> bool:
    w_s = str(wallet or "").strip()
    if not w_s:
        return False
    if _ALPHA_HUNTER is not None and hasattr(_ALPHA_HUNTER, "is_shadow_pruned") and _ALPHA_HUNTER.is_shadow_pruned(w_s):
        return True
    return _is_d1_insider_pruned(w_s)


def _get_watched_sol_wallets(limit: int = 320) -> dict[str, dict[str, Any]]:
    """
    Golden Core Solana watchlist (capped at 250):
    excludes cross-chain fades/toxic farmers; prioritizes winner_devs (<=10 badge context),
    pinned_vips, clean swing traders (n>=3, WR>=35%, rugs<=25%), promoted insiders,
    verified positive-PnL FOMO profiles (including balance_usd=None), and <=20 early candidates.
    """
    cap = max(1, int(limit))
    watched: dict[str, dict[str, Any]] = {}
    if _ALPHA_HUNTER is not None:
        # 0) Winner-девы (badge context only in v10/v11) — capped at 5 WS slots
        wd_added = 0
        for pk_low, meta in (_ALPHA_HUNTER.sol_winner_dev_wallets() or {}).items():
            if wd_added >= 5:
                break
            raw_pk = str((meta or {}).get("raw_wallet") or (meta or {}).get("raw_address") or pk_low).strip()
            if _is_valid_sol_ws_pubkey(raw_pk) and raw_pk not in watched:
                watched[raw_pk] = {
                    "label": f"🏆 Dev ${str((meta or {}).get('symbol') or '')[:8]}",
                    "handle": "",
                    "is_shadow": False,
                    "role": "winner_dev",
                    "track_hop": True,
                    "hop_depth": 0,
                    "prev_symbol": str((meta or {}).get("symbol") or ""),
                    "prev_token": str((meta or {}).get("token_address") or ""),
                    "prev_mult": float((meta or {}).get("peak_mult") or 0.0),
                    "prev_mcap": float((meta or {}).get("peak_mcap") or 0.0),
                }
                wd_added += 1
            if len(watched) >= cap:
                return watched

    # 0.5) Гарантированно включаем Solana-кошельки всех Pinned VIP
    if _CALLOUTS is not None and _FOMO_DIR is not None:
        for h_vip in sorted(getattr(_CALLOUTS, "pinned_vips", None) or set()):
            hl = str(h_vip or "").strip().lower().lstrip("@")
            if not hl or _is_sol_muted_handle(hl):
                continue
            prof = (_FOMO_DIR.by_handle or {}).get(hl)
            if not isinstance(prof, dict):
                continue
            sol_pk = str(prof.get("solana") or "").strip()
            disp = str(prof.get("handle") or hl).strip().lstrip("@")
            if _is_valid_sol_ws_pubkey(sol_pk) and sol_pk not in watched:
                watched[sol_pk] = {"label": f"★ @{disp}", "handle": disp, "is_shadow": False, "track_hop": True, "hop_depth": 0}
            if len(watched) >= cap:
                return watched

    # 0.6) Clean swing Solana traders (n>=3, WR>=35%, rugs<=25%, non-fade) right after pinned VIPs
    if _TRADER_STATS is not None and _FOMO_DIR is not None and len(watched) < cap:
        sol_swing_rows: list[tuple[tuple[int, int, int], str, str]] = []
        for h_low_sw, rec_sw in (getattr(_TRADER_STATS, "sol_traders", None) or {}).items():
            if not isinstance(rec_sw, dict):
                continue
            n_sw = int(rec_sw.get("total_calls") or 0)
            w2_sw = int(rec_sw.get("wins_2x") or 0)
            rg_sw = int(rec_sw.get("rugs") or 0)
            if n_sw < 3 or (w2_sw / n_sw) < 0.35 or (rg_sw / n_sw) > 0.25:
                continue
            if _is_sol_muted_handle(h_low_sw) or (hasattr(_TRADER_STATS, "is_cross_chain_fade") and _TRADER_STATS.is_cross_chain_fade(h_low_sw)):
                continue
            prof_sw = (_FOMO_DIR.by_handle or {}).get(h_low_sw)
            pk_sw = str((prof_sw or {}).get("solana") or "").strip()
            disp_sw = str((prof_sw or {}).get("handle") or h_low_sw).strip().lstrip("@")
            if _is_valid_sol_ws_pubkey(pk_sw) and disp_sw:
                sol_swing_rows.append(((w2_sw, -rg_sw, n_sw), pk_sw, disp_sw))
        sol_swing_rows.sort(reverse=True)
        for _rk, pk_sw, disp_sw in sol_swing_rows:
            if len(watched) >= cap:
                return watched
            if pk_sw not in watched:
                watched[pk_sw] = {"label": f"@{disp_sw}", "handle": disp_sw, "is_shadow": False}

    # 0.7) High-WR FOMO leaderboard & proven clean-swing traders BEFORE 1-win shadow candidates
    if _TRADER_STATS is not None and _FOMO_DIR is not None:
        sol_top, _ = _TRADER_STATS.get_leaderboard(min_calls=3, chain_id="solana")
        for row in sol_top:
            h = str(row.get("handle") or "").strip().lstrip("@")
            if not h or _is_sol_muted_handle(h):
                continue
            prof = _FOMO_DIR.by_handle.get(h.lower()) if h else None
            sol_pk = str((prof or {}).get("solana") or "").strip()
            if _is_valid_sol_ws_pubkey(sol_pk) and sol_pk not in watched:
                watched[sol_pk] = {"label": f"@{h}", "handle": h, "is_shadow": False}
            if len(watched) >= cap:
                return watched

    if _FOMO_DIR is not None and len(watched) < cap:
        vip_sol_profs = [
            p
            for p in (_FOMO_DIR.by_solana or {}).values()
            if isinstance(p, dict)
            and str(p.get("solana") or "").strip()
            and str(p.get("handle") or "").strip()
            and _get_sol_tier(str(p.get("handle") or "")) in ("ultra", "ultra_boot", "vip")
        ]
        vip_sol_profs.sort(
            key=lambda p: abs(float(p.get("pnl_24h") or 0.0)) * 3.0 + max(0.0, float(p.get("pnl_7d") or 0.0)) + float(p.get("balance_usd") or 0.0) * 0.2,
            reverse=True,
        )
        for prof in vip_sol_profs:
            sol_pk = str(prof.get("solana") or "").strip()
            h = str(prof.get("handle") or "").strip().lstrip("@")
            if _is_valid_sol_ws_pubkey(sol_pk) and sol_pk not in watched and h:
                watched[sol_pk] = {"label": f"@{h}", "handle": h, "is_shadow": False}
            if len(watched) >= cap:
                return watched

    # 0.8) Промоутированные Solana-инсайдеры и подтверждённые альты из PrivateInsiderHunter
    sol_ws_ih = getattr(_CALLOUTS, "insider_hunter", None) if _CALLOUTS is not None else None
    if sol_ws_ih is not None and hasattr(sol_ws_ih, "get_promoted_wallets"):
        for w_pk, meta in (sol_ws_ih.get_promoted_wallets("solana") or {}).items():
            if _is_sol_insider_pruned(w_pk):
                continue
            if _is_valid_sol_ws_pubkey(w_pk) and w_pk not in watched:
                vip_ref = str((meta or {}).get("matched_vip") or "").strip()
                is_alt_p = bool((meta or {}).get("is_confirmed_alt") and vip_ref)
                lbl = f"🕵️ Alt @{vip_ref}" if is_alt_p else f"🕵️ Insider {w_pk[:5]}..{w_pk[-4:]}"
                p_wins = len((meta or {}).get("runner_wins") or [])
                p_badge = f"Alt @{vip_ref}" if is_alt_p else (f"{p_wins} Runners" if p_wins >= 2 else "Promoted")
                watched[w_pk] = {
                    "label": lbl,
                    "handle": "",
                    "is_shadow": True,
                    "insider_tier": "confirmed_alt" if is_alt_p else "promoted",
                    "insider_badge": p_badge,
                    "track_hop": True,
                    "hop_depth": 0,
                }
            if len(watched) >= cap:
                return watched

    if _ALPHA_HUNTER is not None:
        for pk_low, meta in (_ALPHA_HUNTER.sol_shadow_wallets or {}).items():
            raw_pk = str((meta or {}).get("raw_wallet") or (meta or {}).get("raw_address") or (meta or {}).get("address") or pk_low).strip()
            if _is_sol_insider_pruned(raw_pk):
                continue
            if _is_valid_sol_ws_pubkey(raw_pk) and raw_pk not in watched:
                sw_wins = len((meta or {}).get("wins") or [])
                is_sw_proven = sw_wins >= 2 or bool((meta or {}).get("label") in ("pre_dexpaid", "conv_auto"))
                watched[raw_pk] = {
                    "label": f"Shadow {raw_pk[:5]}..{raw_pk[-4:]}",
                    "handle": "",
                    "is_shadow": True,
                    "insider_tier": "shadow_2plus" if is_sw_proven else "candidate_1win",
                    "insider_badge": f"{max(2, sw_wins)} Runners" if is_sw_proven else "Candidate (1 win)",
                    "track_hop": is_sw_proven,
                    "hop_depth": 0,
                }
            if len(watched) >= cap:
                return watched

    # 0.9) Тихие Funding-Hop кошельки (TTL 72h, A -> B переезд winner_dev / VIP / инсайдеров)
    if sol_ws_ih is not None and hasattr(sol_ws_ih, "get_active_funding_hops"):
        for c_pk, h_meta in (sol_ws_ih.get_active_funding_hops("solana") or {}).items():
            if not _is_valid_sol_ws_pubkey(c_pk) or c_pk in watched:
                continue
            if _is_sol_insider_pruned(c_pk):
                continue
            p_raw = str((h_meta or {}).get("parent") or "").strip()
            p_low = p_raw.lower()
            if p_low:
                if _is_sol_insider_pruned(p_raw) or (
                    _ALPHA_HUNTER is not None and p_low in (_ALPHA_HUNTER.rugger_devs or {})
                ):
                    continue
            p_role = str((h_meta or {}).get("parent_role") or "insider")
            h_depth = int((h_meta or {}).get("hop_depth") or 1)
            if p_role == "winner_dev":
                watched[c_pk] = {
                    "label": f"🏆 DevHop ${str((h_meta or {}).get('prev_symbol') or '')[:8]}",
                    "handle": "",
                    "is_shadow": False,
                    "role": "winner_dev",
                    "track_hop": h_depth < 2,
                    "hop_depth": h_depth,
                    "prev_symbol": str((h_meta or {}).get("prev_symbol") or ""),
                    "prev_token": str((h_meta or {}).get("prev_token") or ""),
                    "prev_mult": float((h_meta or {}).get("prev_mult") or 0.0),
                    "prev_mcap": float((h_meta or {}).get("prev_mcap") or 0.0),
                }
            else:
                watched[c_pk] = {
                    "label": f"🕵️ Hop {c_pk[:5]}..{c_pk[-4:]}",
                    "handle": "",
                    "is_shadow": True,
                    "role": "hop_alt",
                    "insider_tier": "hop_alt",
                    "insider_badge": "Funding Hop",
                    "track_hop": h_depth < 2,
                    "hop_depth": h_depth,
                }
            if len(watched) >= cap:
                return watched

    # 3.5) Positive-track-record active Solana traders (calls>=3, WR>=35%, rugs<=20%)
    if _TRADER_STATS is not None and _FOMO_DIR is not None and len(watched) < cap:
        for h_low_t, rec_t in (getattr(_TRADER_STATS, "sol_traders", None) or {}).items():
            if len(watched) >= cap:
                return watched
            if not isinstance(rec_t, dict):
                continue
            n_t = int(rec_t.get("total_calls") or 0)
            w2_t = int(rec_t.get("wins_2x") or 0)
            rg_t = int(rec_t.get("rugs") or 0)
            if n_t < 3 or (w2_t / n_t) < 0.35 or (rg_t / n_t) > 0.20:
                continue
            if _is_sol_muted_handle(h_low_t) or (hasattr(_TRADER_STATS, "is_cross_chain_fade") and _TRADER_STATS.is_cross_chain_fade(h_low_t)):
                continue
            prof_t = (_FOMO_DIR.by_handle or {}).get(h_low_t)
            sol_pk_t = str((prof_t or {}).get("solana") or "").strip()
            disp_t = str((prof_t or {}).get("handle") or h_low_t).strip().lstrip("@")
            if _is_valid_sol_ws_pubkey(sol_pk_t) and sol_pk_t not in watched and disp_t:
                watched[sol_pk_t] = {"label": f"@{disp_t}", "handle": disp_t, "is_shadow": False}

    # 3.8) Live FOMO + Pump.fun social-trading leaders (<=60 slots, auto-demoted if blocked/fade/muted)
    if _FOMO_DIR is not None and len(watched) < cap:
        st_added = 0
        for prof_st in (getattr(_FOMO_DIR, "external_sol_kols", None) or []):
            if len(watched) >= cap or st_added >= 60:
                break
            if not isinstance(prof_st, dict):
                continue
            sol_pk_st = str(prof_st.get("solana") or "").strip()
            h_st = str(prof_st.get("handle") or "").strip().lstrip("@")
            if not h_st or _is_sol_muted_handle(h_st) or is_blocked_kol_wallet(sol_pk_st):
                continue
            if _TRADER_STATS is not None and hasattr(_TRADER_STATS, "is_cross_chain_fade") and _TRADER_STATS.is_cross_chain_fade(h_st):
                continue
            if _is_valid_sol_ws_pubkey(sol_pk_st) and sol_pk_st not in watched:
                watched[sol_pk_st] = {"label": f"@{h_st}", "handle": h_st, "is_shadow": False}
                st_added += 1

    # 4) Golden Core verified positive-PnL Solana FOMO traders (excludes cross-chain fades; allows balance_usd=None!)
    if _FOMO_DIR is not None and len(watched) < cap:
        reserve_for_cands = min(20, cap // 5) if (_ALPHA_HUNTER is not None and (_ALPHA_HUNTER.sol_early_candidates or {})) else 0
        fomo_cap = max(len(watched), cap - reserve_for_cands) if reserve_for_cands else cap
        sol_profs = sorted(
            (
                p
                for p in (_FOMO_DIR.by_solana or {}).values()
                if isinstance(p, dict)
                and str(p.get("solana") or "").strip()
                and bool(p.get("fomo_verified"))
                and (float(p.get("pnl_7d") or 0.0) > 0.0 or float(p.get("pnl_30d") or 0.0) > 0.0)
                and (p.get("balance_usd") is None or float(p.get("balance_usd") or 0.0) >= 5_000.0)
            ),
            key=lambda p: (
                1 if abs(float(p.get("pnl_24h") or 0.0)) > 0.0 else 0,
                abs(float(p.get("pnl_24h") or 0.0)),
                max(0.0, float(p.get("pnl_7d") or 0.0)),
                float(p.get("balance_usd") or 0.0),
            ),
            reverse=True,
        )
        for prof in sol_profs:
            if len(watched) >= fomo_cap:
                break
            sol_pk = str(prof.get("solana") or "").strip()
            h = str(prof.get("handle") or "").strip().lstrip("@")
            if not h or _is_sol_muted_handle(h):
                continue
            if _TRADER_STATS is not None and hasattr(_TRADER_STATS, "is_cross_chain_fade") and _TRADER_STATS.is_cross_chain_fade(h):
                continue
            if _is_valid_sol_ws_pubkey(sol_pk) and sol_pk not in watched:
                watched[sol_pk] = {"label": f"@{h}", "handle": h, "is_shadow": False}

    # 5) sol_early_candidates (тихий watchlist: <=20 слотов, стреляют ТОЛЬКО в консенсусе 2+, НИКОГДА соло!)
    if _ALPHA_HUNTER is not None and len(watched) < cap:
        cand_cap = min(cap, len(watched) + 20)
        cands = sorted(
            (_ALPHA_HUNTER.sol_early_candidates or {}).items(),
            key=lambda kv: len((kv[1] or {}).get("wins") or []),
            reverse=True,
        )
        for pk_low, meta in cands:
            if len(watched) >= cand_cap:
                break
            raw_pk = str((meta or {}).get("raw_wallet") or (meta or {}).get("raw_address") or (meta or {}).get("address") or pk_low).strip()
            if _is_sol_insider_pruned(raw_pk):
                continue
            if _is_valid_sol_ws_pubkey(raw_pk) and raw_pk not in watched:
                c_wins = len((meta or {}).get("wins") or [])
                watched[raw_pk] = {
                    "label": f"Shadow {raw_pk[:5]}..{raw_pk[-4:]}",
                    "handle": "",
                    "is_shadow": True,
                    "insider_tier": "candidate_1win",
                    "insider_badge": f"Candidate ({c_wins}w)" if c_wins >= 2 else "Candidate (1 win)",
                }

    return watched


async def _handle_solana_shadow_ws_buy(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
    ev: dict[str, Any],
) -> None:
    """Обрабатывает живую ончейн-покупку с Helius WS-радара (ранний вход до FOMO-толпы)."""
    _bump_telemetry("helius_ws", "buy")
    if stats.paused or not cfg.enable_fomo_radar:
        return
    if str(ev.get("role") or "") == "winner_dev":
        return
    mint = str(ev.get("mint") or "").strip()
    if not mint or mint.startswith("0x") or is_ignored_token(mint) or fomo_radar.is_token_muted(mint):
        return

    sig = str(ev.get("signature") or "").strip()
    if sig and not fomo_radar.mark_ws_event_seen(f"helws:{sig}"):
        return

    is_shadow = bool(ev.get("is_shadow"))
    handle = str(ev.get("handle") or "").strip().lstrip("@")
    usd_est = float(ev.get("usd_est") or 0.0)
    if not is_shadow and handle:
        # Известный снайпер из FOMO-базы: прокидываем напрямую в общий конвейер раньше FOMO WS
        hel_ev = {
            "chain": "solana",
            "event_id": f"helws:{sig or mint}:{handle.lower()}",
            "alert_type": "buy",
            "trader": handle,
            "token": "TOKEN",
            "token_address": mint,
            "usd_value": usd_est,
            "wallet": str(ev.get("wallet") or ""),
            "signature": sig,
            "thesis_text": "",
            "source": "helius_ws",
        }
        await _handle_solana_ws_event(
            client,
            cfg,
            fomo_radar,
            stats,
            hel_ev,
        )
        if _CALLOUTS is not None:
            _spawn_bg(_dispatch_callout_ws_event(client, cfg, fomo_radar, hel_ev))
        return

    wallet_pk = str(ev.get("wallet") or "").strip()
    if wallet_pk and _is_sol_insider_pruned(wallet_pk):
        return
    sh_label = str(ev.get("label") or f"Shadow {wallet_pk[:5]}..{wallet_pk[-4:]}")
    raw_tier = str(ev.get("insider_tier") or "").strip()
    sh_badge = str(ev.get("insider_badge") or "").strip()
    sol_ih_sh = getattr(_CALLOUTS, "insider_hunter", None) if _CALLOUTS is not None else None

    def _lookup_sol_map(m: Any, pk: str) -> dict[str, Any] | None:
        if not isinstance(m, dict) or not pk:
            return None
        hit = m.get(pk) or m.get(pk.lower())
        if isinstance(hit, dict):
            return hit
        pk_l = pk.lower()
        for k, v in m.items():
            if str(k).lower() == pk_l and isinstance(v, dict):
                return v
        return None

    def _record_shadow_private_obs(mc_v: float) -> None:
        if not wallet_pk or sol_ih_sh is None or not hasattr(sol_ih_sh, "observe_non_vip_buy"):
            return
        try:
            if hasattr(sol_ih_sh, "set_public_exclusions"):
                sol_ih_sh.set_public_exclusions(
                    fomo_dir=_FOMO_DIR,
                    pinned_vips=getattr(_CALLOUTS, "pinned_vips", None),
                )
            vip_w_set = (
                set(_CALLOUTS._vip_wallet_to_handle(_FOMO_DIR).keys())
                if (_CALLOUTS is not None and hasattr(_CALLOUTS, "_vip_wallet_to_handle"))
                else set()
            )
            sol_ih_sh.observe_non_vip_buy(
                chain="solana",
                ca=mint,
                wallet=wallet_pk,
                handle="",
                mcap_usd=mc_v,
                pinned_vips=getattr(_CALLOUTS, "pinned_vips", None),
                vip_wallets=vip_w_set,
                ts=time.time(),
            )
        except Exception:
            pass

    if not raw_tier:
        if str(ev.get("role") or "") == "hop_alt" or sh_label.startswith("🕵️ "):
            raw_tier = "hop_alt" if "Hop" in sh_label else "promoted"
            sh_badge = sh_badge or ("Funding Hop" if "Hop" in sh_label else "Promoted")
        elif sol_ih_sh is not None and hasattr(sol_ih_sh, "classify_insider_tier"):
            ok_cls, cls_b = sol_ih_sh.classify_insider_tier("solana", wallet_pk, _ALPHA_HUNTER)
            raw_tier = "promoted" if ok_cls else "candidate_1win"
            sh_badge = sh_badge or cls_b
        elif _ALPHA_HUNTER is not None and _lookup_sol_map(_ALPHA_HUNTER.sol_shadow_wallets, wallet_pk) is not None:
            sw_m = _lookup_sol_map(_ALPHA_HUNTER.sol_shadow_wallets, wallet_pk) or {}
            sw_n = len(sw_m.get("wins") or [])
            if sw_n >= 2 or sw_m.get("label") in ("pre_dexpaid", "conv_auto"):
                raw_tier = "shadow_2plus"
                sh_badge = sh_badge or f"{max(2, sw_n)} Runners"
            else:
                raw_tier = "candidate_1win"
        elif sol_ih_sh is not None and hasattr(sol_ih_sh, "is_tracked_insider"):
            tr_ins = sol_ih_sh.is_tracked_insider(wallet_pk)
            if _is_proven_insider_record(tr_ins):
                raw_tier = "promoted"
                sh_badge = sh_badge or "Promoted"
            elif tr_ins is not None:
                raw_tier = "candidate_1win"
        else:
            # Backward-compatible default when external caller omits insider_tier and wallet is not a watchlist candidate
            is_known_cand = bool(
                _ALPHA_HUNTER is not None
                and _lookup_sol_map(_ALPHA_HUNTER.sol_early_candidates, wallet_pk) is not None
                and _lookup_sol_map(_ALPHA_HUNTER.sol_shadow_wallets, wallet_pk) is None
            )
            raw_tier = "candidate_1win" if is_known_cand else "shadow_2plus"
    is_proven_sh = raw_tier != "candidate_1win"

    tdata = await fetch_dex_token_cached(client, mint, ttl_sec=10.0, timeout=8.0, max_retries=1)
    pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
    if not isinstance(pairs, list) or not pairs:
        _record_shadow_private_obs(0.0)
        return
    best_pair = select_best_pair(pairs, "solana", mint)
    if not best_pair:
        _record_shadow_private_obs(0.0)
        return
    sym_raw = str((best_pair.get("baseToken") or {}).get("symbol") or "TOKEN")
    if is_ignored_token(mint, sym_raw):
        return
    liq_usd = float((best_pair.get("liquidity") or {}).get("usd") or 0.0)
    mcap = best_pair.get("marketCap") or best_pair.get("fdv")
    mcap_val = float(mcap or 0.0)
    whale_entry_mcap_sh = mcap_val
    whale_entry_ts_sh = time.time()
    # Break Co-buy & Pre-DexPaid Catch-22: record anonymous shadow/insider buys into PrivateInsiderHunter buffer
    _record_shadow_private_obs(mcap_val)
    t_key = mint.lower()
    tracked_sol_pre = fomo_radar.tracked_alerts.get(t_key)
    if tracked_sol_pre is not None and tracked_sol_pre.get("targets"):
        async with _get_token_lock(t_key):
            if wallet_pk:
                fomo_radar.add_buyer_to_tracked(mint, wallet_pk, sh_label)
            await _maybe_send_backstage_insider_add(
                client,
                cfg,
                fomo_radar,
                tracked_sol_pre,
                chain="solana",
                ca=mint,
                wallet=wallet_pk,
                label=sh_label,
                usd_val=usd_est,
                cur_mcap=mcap_val,
                is_hop=(raw_tier == "hop_alt"),
                hop_parent=str(ev.get("hop_parent") or ""),
                is_proven=is_proven_sh,
            )
        return
    if not (60_000.0 <= mcap_val <= 2_500_000.0) or liq_usd < 22_000.0:
        return
    if fomo_radar.is_security_blocked("solana", mint):
        return

    created_ms = best_pair.get("pairCreatedAt")
    age_min = max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0) if created_ms else None
    needs_incubate = False
    incubated_ok = False

    async with _get_token_lock(t_key):
        tracked_sol = fomo_radar.tracked_alerts.get(t_key)
        has_card = bool(tracked_sol is not None and tracked_sol.get("targets"))
        now_ts = time.time()
        buyers_map = fomo_radar.token_buyers.setdefault(t_key, {})
        fomo_radar.token_updated_at[t_key] = now_ts
        if not buyers_map or t_key not in fomo_radar.token_first_buy_ts:
            fomo_radar.token_first_buy_ts[t_key] = now_ts
        buyers_map[sh_label] = buyers_map.get(sh_label, 0.0) + usd_est
        fomo_radar.record_buyer_ts(t_key, sh_label, now_ts)
        _PRE_CHART.record_event("solana", t_key, "insider_buy", "Insider", ts=now_ts)
        if is_proven_sh:
            if not hasattr(fomo_radar, "_proven_shadow_buyers"):
                fomo_radar._proven_shadow_buyers = {}
            fomo_radar._proven_shadow_buyers.setdefault(t_key, set()).add(sh_label)

        if has_card and tracked_sol is not None:
            if wallet_pk:
                fomo_radar.add_buyer_to_tracked(mint, wallet_pk, sh_label)
            await _maybe_send_backstage_insider_add(
                client,
                cfg,
                fomo_radar,
                tracked_sol,
                chain="solana",
                ca=mint,
                wallet=wallet_pk,
                label=sh_label,
                usd_val=usd_est,
                cur_mcap=mcap_val,
                is_hop=(raw_tier == "hop_alt"),
                hop_parent=str(ev.get("hop_parent") or ""),
                is_proven=is_proven_sh,
            )
            return
        sent_ms = fomo_radar.alerted_milestones.setdefault(t_key, set())
        if sent_ms:
            return

        recent_b = fomo_radar.get_recent_buyers(t_key, window_sec=1500.0)
        shadow_buyers = {h: u for h, u in recent_b.items() if h.startswith("Shadow ") or h.startswith("🕵️ ")}
        proven_in_token = set(getattr(fomo_radar, "_proven_shadow_buyers", {}).get(t_key) or set()) & set(shadow_buyers.keys())
        fomo_whales_in_token = {h for h in recent_b if not h.startswith("Shadow ") and not h.startswith("🕵️ ")}
        # v9 Anti-Scam Gate: solo insider_onchain DISABLED (77% rug rate!) — require 2+ proven insiders OR proven insider + FOMO whale!
        if len(proven_in_token) < 2 and not (bool(proven_in_token) and bool(fomo_whales_in_token)):
            logger.debug("🛡 Solana solo INSIDER ENTRY disabled (require 2+ proven or FOMO anchor): %s -> $%s", wallet_pk[:8], sym_raw)
            return
        min_entry_mc = 60_000.0
        if mcap_val < min_entry_mc or mcap_val > 2_500_000.0 or liq_usd < 22_000.0:
            logger.debug(
                "🛡 Solana INSIDER ENTRY skipped (MC %s / Liq %s below $60K/$20K floor): $%s",
                format_usd(mcap_val),
                format_usd(liq_usd),
                sym_raw,
            )
            return
        if len(proven_in_token) < 2 and age_min is not None and age_min > 360.0:
            return
        is_cc_sh, cc_orig_ca = _is_recent_copycat_ticker(fomo_radar, "solana", mint, sym_raw)
        if is_cc_sh:
            logger.info("🛡 Solana INSIDER ENTRY blocked copycat ticker $%s (%s ~ %s)", sym_raw, mint[:8], cc_orig_ca[:8])
            return
        chase_blocked, _ = _check_anti_chase(best_pair, age_min, is_solo=(len(proven_in_token) < 2))
        if chase_blocked:
            return
        if len(proven_in_token) < 2 and usd_est < 350.0:
            return
        if len(proven_in_token) < 2 and _INSIDER_CONFIRM_WAIT_SEC > 0.0:
            if t_key in _PENDING_INSIDER_INCUBATOR:
                return
            _PENDING_INSIDER_INCUBATOR[t_key] = {"wallet": wallet_pk, "label": sh_label, "ts": now_ts}
            needs_incubate = True

    if needs_incubate:
        try:
            await asyncio.sleep(_INSIDER_CONFIRM_WAIT_SEC)
        finally:
            _PENDING_INSIDER_INCUBATOR.pop(t_key, None)
        if stats.paused or not cfg.enable_fomo_radar or fomo_radar.is_token_muted(mint):
            return
        ex_map_sh = (getattr(fomo_radar, "token_exited_pre_alert", None) or {}).get(t_key) or {}
        if sh_label.lower() in ex_map_sh or (wallet_pk and wallet_pk.lower() in ex_map_sh):
            logger.info("🛡 Solana INSIDER ENTRY aborted (lead fast-exit during 90s hold): %s -> $%s", wallet_pk[:8], sym_raw)
            if _ALPHA_HUNTER is not None and wallet_pk:
                did_pr = _ALPHA_HUNTER.record_shadow_signal_outcome(wallet_pk, fast_exit=True)
                if did_pr and sol_ih_sh is not None and hasattr(sol_ih_sh, "prune_wallet"):
                    sol_ih_sh.prune_wallet(wallet_pk, reason="fast_exit")
            return
        fresh_td = await fetch_dex_token_cached(client, mint, ttl_sec=0.0, timeout=8.0, max_retries=1)
        fresh_pairs = (fresh_td or {}).get("pairs") if isinstance(fresh_td, dict) else None
        if not isinstance(fresh_pairs, list) or not fresh_pairs:
            return
        fresh_bp = select_best_pair(fresh_pairs, "solana", mint)
        if not fresh_bp:
            return
        cur_liq = float((fresh_bp.get("liquidity") or {}).get("usd") or 0.0)
        cur_mc_raw = fresh_bp.get("marketCap") or fresh_bp.get("fdv")
        cur_mc = float(cur_mc_raw or 0.0)
        tx_m5 = (fresh_bp.get("txns") or {}).get("m5") or {}
        m5_buys = int(tx_m5.get("buys") or 0)
        m5_sells = int(tx_m5.get("sells") or 0)
        vol_m5_hold = float((fresh_bp.get("volume") or {}).get("m5") or 0.0)
        if (
            cur_mc < mcap_val * 0.90
            or not (50_000.0 <= cur_mc <= 2_500_000.0)
            or cur_liq < 22_000.0
            or m5_buys < 8
            or (m5_buys / max(1, m5_buys + m5_sells)) < 0.52
            or (vol_m5_hold < 2_500.0 and m5_buys < 10)
        ):
            logger.info(
                "🛡 Solana INSIDER ENTRY aborted after 90s hold: $%s mc=%s (entry %s) liq=%s m5=%d/%d",
                sym_raw,
                format_usd(cur_mc),
                format_usd(mcap_val),
                format_usd(cur_liq),
                m5_buys,
                m5_sells,
            )
            return
        pairs = fresh_pairs
        best_pair = fresh_bp
        mcap = cur_mc_raw
        mcap_val = cur_mc
        liq_usd = cur_liq
        created_ms = best_pair.get("pairCreatedAt")
        age_min = max(0.0, (time.time() * 1000.0 - float(created_ms)) / 60_000.0) if created_ms else age_min
        incubated_ok = True

    async with _get_token_lock(t_key):
        tracked_sol = fomo_radar.tracked_alerts.get(t_key)
        if tracked_sol is not None and tracked_sol.get("targets"):
            if wallet_pk:
                fomo_radar.add_buyer_to_tracked(mint, wallet_pk, sh_label)
            return
        if fomo_radar.alerted_milestones.get(t_key):
            return
        recent_b = fomo_radar.get_recent_buyers(t_key, window_sec=1500.0)
        shadow_buyers = {h: u for h, u in recent_b.items() if h.startswith("Shadow ") or h.startswith("🕵️ ")}
        proven_in_token = set(getattr(fomo_radar, "_proven_shadow_buyers", {}).get(t_key) or set()) & set(shadow_buyers.keys())
        fomo_whales_in_token = {h for h in recent_b if not h.startswith("Shadow ") and not h.startswith("🕵️ ")}
        if len(proven_in_token) < 2 and not (bool(proven_in_token) and bool(fomo_whales_in_token)):
            return
        min_entry_mc_post = 60_000.0
        if mcap_val < min_entry_mc_post or mcap_val > 2_500_000.0 or liq_usd < 22_000.0:
            return
        if fomo_radar.is_security_blocked("solana", mint):
            return
        is_cc_sh2, _ = _is_recent_copycat_ticker(fomo_radar, "solana", mint, sym_raw)
        if is_cc_sh2:
            return
        if len(proven_in_token) < 2 and usd_est < 350.0:
            return
        vq_sh_ok, vq_sh_reason = check_entry_volume_quality(
            best_pair, mcap_val, liq_usd, age_min=age_min, pairs=pairs,
            whale_count=max(len(proven_in_token) + len(fomo_whales_in_token), 2),
            chain="solana",
        )
        if not vq_sh_ok:
            logger.info("🛡 Solana SHADOW SWING blocked (volume quality): $%s (%s)", sym_raw, vq_sh_reason)
            return
        sh_setup = (
            "shadow_swing_combo"
            if (len(proven_in_token) >= 2 or (bool(proven_in_token) and bool(fomo_whales_in_token)))
            else "insider_onchain"
        )
        cb_sh = _CIRCUIT_BREAKER.evaluate_setup("solana", sh_setup, "solana", _LEARNING_LEDGER, now_ts=time.time())
        if cb_sh.get("shadow_only"):
            logger.info("⚡ CircuitBreaker shadow-only solana/%s: $%s (%s)", sh_setup, sym_raw, cb_sh.get("reason"))
            _record_learning_alert(
                chain="solana", ca=mint, symbol=sym_raw, source="solana", setup=sh_setup,
                entry_mcap=mcap_val, liq_usd=liq_usd, whales=max(1, len(shadow_buyers)), lead=sh_label,
                lead_wallet=wallet_pk, shadow_only=True,
            )
            return

        pair_addrs = {
            str(p.get("pairAddress") or "").strip()
            for p in pairs
            if isinstance(p, dict) and p.get("pairAddress")
        }
        _, _, buys_pct_sh = extract_buys_sells(best_pair, age_min)
        snap, dp_info = await asyncio.gather(
            fetch_solana_deep_snapshot(
                client,
                mint,
                pair_addrs,
                cfg.helius_api_key,
                _FOMO_DIR,
                sol_shadow_wallets=(_ALPHA_HUNTER.sol_shadow_wallets if _ALPHA_HUNTER is not None else None),
            ),
            check_chain_dex_paid(client, "solana", mint, fomo_radar.sol_dex_paid_cache),
        )
        is_paid_sh = bool(isinstance(dp_info, dict) and dp_info.get("is_paid"))
        if not snap.get("ok"):
            logger.info("🛡 Solana INSIDER ENTRY fail-closed (snapshot unavailable): $%s", sym_raw)
            return
        bundle, chart_png = await asyncio.gather(
            detect_solana_bundles(
                client, mint, snap, cfg.helius_api_key, created_ms, early_stop_pct=16.0
            ),
            _render_live_chart_for_pair(
                client, best_pair, age_min, entry_mcap=mcap_val, buys_pct=buys_pct_sh, network="solana",
                whale_entry_ts=whale_entry_ts_sh, whale_entry_mcap=whale_entry_mcap_sh,
            ),
        )
        snap["bundle"] = bundle
        fw_sh_ok, fw_sh_reason = evaluate_solana_firewall(
            snap, bundle, best_pair, mcap_val, liq_usd,
            alpha_hunter=_ALPHA_HUNTER, helius_api_key=cfg.helius_api_key,
            max_top10_pct=26.0, max_top1_pct=8.0, max_bundle_pct=16.0,
        )
        if not fw_sh_ok:
            if _should_cache_security_block(fw_sh_reason):
                fomo_radar.mark_security_blocked("solana", mint, fw_sh_reason)
            logger.info("🛡 Solana INSIDER firewall blocked $%s: %s", sym_raw, fw_sh_reason)
            return

        alpha_sh = compute_alpha_score(
            whale_count=len(shadow_buyers),
            total_buy_usd=sum(shadow_buyers.values()),
            top10_pct=float(snap.get("people_top10_pct") or 0.0),
            bundle_pct=float(bundle.get("pct") or 0.0),
            dev_pct=float(snap.get("creator_pct") or 0.0),
            buys_pct=buys_pct_sh,
            has_breakout=_has_volume_breakout(best_pair, liq_usd),
            is_dex_paid=is_paid_sh,
            shadow_hits=max(1, len(shadow_buyers)),
        )
        raw_sh_tags = ["ON-CHAIN"]
        if incubated_ok:
            raw_sh_tags.append("🛡 90s HOLD")
        if is_paid_sh:
            raw_sh_tags.append("💎 DEX PAID")
        tags = cap_header_tags("SOL", raw_sh_tags, max_extra=2)
        extra_sh_tags = tags[1:]
        extra_sh_s = f" <i>({' · '.join(extra_sh_tags)})</i>" if extra_sh_tags else ""
        title_line = f"🕵️ <b>INSIDER · ${html.escape(sym_raw)}</b> · <code>SOL</code>{extra_sh_s}"
        w_url = html.escape(explorer_address_url("solana", wallet_pk), quote=True)
        sh_disp = sh_label.replace("🕵️", "").strip() or sh_label
        badge_s = f" <i>({html.escape(sh_badge)})</i>" if (sh_badge and sh_badge != "Candidate (1 win)") else (
            " <i>(2+ Cluster)</i>" if len(shadow_buyers) >= 2 else ""
        )
        track_s = _ALPHA_HUNTER.format_shadow_track_record(wallet_pk) if _ALPHA_HUNTER is not None else ""
        track_html = f" · <i>{html.escape(track_s)}</i>" if track_s else ""
        sub_line = f'↳ <a href="{w_url}"><b>{html.escape(sh_disp)}</b></a>{badge_s}{track_html} · <b>~{format_usd(usd_est)}</b>'
        sh_conv_ev = evaluate_conviction_entry_badge(
            setup=sh_setup,
            mcap_val=mcap_val,
            liq_usd=liq_usd,
            best_pair=best_pair,
            whale_entry_mcap=whale_entry_mcap_sh,
            hold_60s_confirmed=bool(incubated_ok),
            whale_count=max(1, len(shadow_buyers)),
            proven_count=len(proven_in_token),
            top10_pct=float(snap.get("people_top10_pct") or 0.0),
            bundle_pct=float(bundle.get("pct") or 0.0),
            dev_pct=float(snap.get("creator_pct") or 0.0),
        )
        sh_conv_line = format_conviction_entry_line(sh_conv_ev)
        sh_targets = await _send_solana_alert_card(
            client,
            cfg,
            fomo_radar,
            stats,
            mint=mint,
            best_pair=best_pair,
            sym_raw=sym_raw,
            mcap=mcap,
            mcap_val=mcap_val,
            liq_usd=liq_usd,
            age_min=age_min,
            snap=snap,
            title_line=title_line,
            subtitle_line=sub_line,
            buyers_items=(shadow_buyers if len(shadow_buyers) >= 2 else None),
            lead_handle=sh_label,
            disable_notification=(len(shadow_buyers) < 2 and usd_est < 500.0),
            milestone_code=(2 if len(shadow_buyers) >= 2 else 1),
            pre_rendered_chart=chart_png,
            alpha_score=alpha_sh,
            setup=sh_setup,
            source="solana",
            lead_wallet=wallet_pk,
            is_solo_entry=(len(shadow_buyers) < 2),
            conviction_line=sh_conv_line,
            whale_entry_mcap=whale_entry_mcap_sh,
            whale_entry_ts=whale_entry_ts_sh,
        )
        if sh_targets:
            _record_learning_alert(
                chain="solana",
                ca=mint,
                symbol=sym_raw,
                source="solana",
                setup=sh_setup,
                entry_mcap=mcap_val,
                liq_usd=liq_usd,
                alpha_score=alpha_sh,
                whales=max(1, len(shadow_buyers)),
                lead=sh_label,
                lead_wallet=wallet_pk,
                msg_id=int(sh_targets[0][1]),
                thread_id=sh_targets[0][2],
            )
            _spawn_bg(_paper_try_open_meme(
                client, cfg, chain="solana", ca=mint, symbol=sym_raw, setup=sh_setup,
                entry_mcap=mcap_val, liq_usd=liq_usd,
                conviction_tier=str((sh_conv_ev or {}).get("tier") or "buy_05x"),
                lead=sh_label, whales=max(1, len(shadow_buyers)),
                signal_url=_build_group_signal_url(sh_targets[0][0], int(sh_targets[0][1]), sh_targets[0][2]),
            ))
        if sh_targets and passes_apex_midcap_conviction_gate(
            mcap_val=mcap_val,
            liq_usd=liq_usd,
            age_min=age_min,
            wallet_count=max(len(shadow_buyers), 1),
            proven_count=len(proven_in_token),
            total_buy_usd=sum(shadow_buyers.values()),
            single_buy_usd=usd_est,
            sec_ok=True,
            top10_pct=float(snap.get("people_top10_pct") or 0.0),
            creator_pct=float(snap.get("creator_pct") or 0.0),
            bundle_pct=float(bundle.get("pct") or 0.0),
        ) and _passes_apex_volume_gate(best_pair, liq_usd, whale_count=max(len(shadow_buyers), 1), mcap_val=mcap_val, age_min=age_min):
            sh_apex_lines = [
                f"<b>Entry:</b> ~{format_usd(usd_est)} ({len(shadow_buyers)} insider{'s' if len(shadow_buyers) != 1 else ''})",
                build_metrics_blockquote(mcap_val, liq_usd, age_min=age_min, sec_text=format_sec_compact(snap)).replace("<blockquote>", "").replace("</blockquote>", ""),
            ]
            _spawn_bg(
                _mirror_apex_signal(
                    client,
                    cfg,
                    source="SOL INSIDER",
                    dedup_key=t_key,
                    title=f"${html.escape(sym_raw)} · {html.escape(sh_disp)}",
                    body_lines=sh_apex_lines,
                    ca=mint,
                    chain="solana",
                    entry_mcap=mcap_val,
                    liq_usd=liq_usd,
                    age_min=age_min,
                    markup=build_pro_keyboard(cfg=cfg, token_address=mint, dex_url=str(best_pair.get("url") or f"https://dexscreener.com/solana/{mint}"), tx_url=f"https://solscan.io/token/{mint}", cur_mcap=mcap, entry_mcap=mcap_val, topic_slot="solana", handle="", tx_label="Solscan", chain="solana"),
                    photo_bytes=chart_png,
                )
            )
        logger.info("🕵️ Helius WS INSIDER ENTRY: $%s (MC %s, %d shadow)", sym_raw, format_usd(mcap_val), len(shadow_buyers))


async def _handle_solana_shadow_ws_sell(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
    ev: dict[str, Any],
) -> None:
    """Обрабатывает живую ончейн-продажу с Helius WS-радара для MASS EXIT без зависимости от FOMO WS."""
    _bump_telemetry("helius_ws", "sell")
    if stats.paused or not cfg.enable_fomo_radar:
        return
    if str(ev.get("role") or "") == "winner_dev":
        return
    mint = str(ev.get("mint") or "").strip()
    if not mint or mint.startswith("0x") or is_ignored_token(mint) or fomo_radar.is_token_muted(mint):
        return
    is_xfer_out = str(ev.get("side") or "") == "transfer_out"
    ev_prefix = "helws_xfer" if is_xfer_out else "helws_sell"
    sig = str(ev.get("signature") or "").strip()
    if sig and not fomo_radar.mark_ws_event_seen(f"{ev_prefix}:{sig}"):
        return
    t_key = mint.lower()
    handle = str(ev.get("handle") or "").strip().lstrip("@")
    if not handle:
        if t_key not in fomo_radar.tracked_alerts and t_key not in fomo_radar.token_buyers:
            return
        handle = str(ev.get("label") or "").strip()
    if not handle:
        return
    usd_est = float(ev.get("usd_est") or 0.0)
    ev_payload: dict[str, Any] = {
        "chain": "solana",
        "event_id": f"{ev_prefix}:{sig or mint}:{handle.lower()}",
        "alert_type": "sell",
        "trader": handle,
        "token": "TOKEN",
        "token_address": mint,
        "usd_value": usd_est,
        "wallet": str(ev.get("wallet") or ""),
        "signature": sig,
        "thesis_text": "",
        "source": "helius_ws",
    }
    if is_xfer_out:
        ev_payload["transfer_out"] = True
        ev_payload["moved_pct"] = float(ev.get("moved_pct") or 0.0)
    else:
        if ev.get("sold_pct") is not None:
            ev_payload["sold_pct"] = float(ev.get("sold_pct"))
            ev_payload["has_balance"] = True
        if ev.get("remaining_pct") is not None:
            ev_payload["remaining_pct"] = float(ev.get("remaining_pct"))
    await _handle_solana_ws_event(
        client,
        cfg,
        fomo_radar,
        stats,
        ev_payload,
    )




async def _handle_solana_funding_hop(ev: dict[str, Any]) -> dict[str, Any] | None:
    """
    Тихо регистрирует переезд winner_dev / VIP / инсайдера на свежий кошелёк (A -> B).
    НИКОГДА не отправляет сообщения в публичные ветки; возвращает watch_meta для мгновенной подписки WS.
    """
    _bump_telemetry("helius_ws", "funding_hop")
    if _CALLOUTS is None or not hasattr(_CALLOUTS, "insider_hunter"):
        return None
    child_pk = str(ev.get("child") or "").strip()
    parent_pk = str(ev.get("parent") or "").strip()
    if not _is_valid_sol_ws_pubkey(child_pk) or not parent_pk:
        return None
    parent_role = str(ev.get("parent_role") or "insider")
    rec = _CALLOUTS.insider_hunter.record_funding_hop(
        chain="solana",
        parent_wallet=parent_pk,
        child_wallet=child_pk,
        parent_role=parent_role,
        parent_label=str(ev.get("parent_label") or ""),
        sol_amount=float(ev.get("sol_amount") or 0.0),
        prev_symbol=str(ev.get("prev_symbol") or ""),
        prev_token=str(ev.get("prev_token") or ""),
        prev_mult=float(ev.get("prev_mult") or 0.0),
        prev_mcap=float(ev.get("prev_mcap") or 0.0),
        hop_depth=int(ev.get("hop_depth") or 0),
    )
    if not rec:
        return None
    h_depth = int(rec.get("hop_depth") or 1)
    if parent_role == "winner_dev":
        watch_meta: dict[str, Any] = {
            "label": f"🏆 DevHop ${str(rec.get('prev_symbol') or '')[:8]}",
            "handle": "",
            "is_shadow": False,
            "role": "winner_dev",
            "track_hop": h_depth < 2,
            "hop_depth": h_depth,
            "prev_symbol": str(rec.get("prev_symbol") or ""),
            "prev_token": str(rec.get("prev_token") or ""),
            "prev_mult": float(rec.get("prev_mult") or 0.0),
            "prev_mcap": float(rec.get("prev_mcap") or 0.0),
        }
    else:
        watch_meta = {
            "label": f"🕵️ Hop {child_pk[:5]}..{child_pk[-4:]}",
            "handle": "",
            "is_shadow": True,
            "role": "hop_alt",
            "insider_tier": "hop_alt",
            "insider_badge": "Funding Hop",
            "track_hop": h_depth < 2,
            "hop_depth": h_depth,
        }
    logger.info(
        "🕵️ Silent SOL Funding Hop (d=%d, %s): %s -> %s (%.2f SOL)",
        h_depth,
        parent_role,
        parent_pk[:8],
        child_pk[:8],
        float(rec.get("sol_amount") or 0.0),
    )
    return {"child": child_pk, "watch_meta": watch_meta}


async def _handle_pumpportal_migration(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    stats: BotRuntimeStats,
    ev: dict[str, Any],
) -> None:
    """Регистрирует свежую PumpPortal миграцию как фоновый тег для GOD CONFLUENCE (слепые standalone CLEAN MIGRATION карточки отключены)."""
    if stats.paused or not cfg.enable_fomo_radar:
        return
    mint = str(ev.get("mint") or "").strip()
    if not mint or mint.startswith("0x") or is_ignored_token(mint) or fomo_radar.is_token_muted(mint):
        return
    t_key = mint.lower()
    if t_key in fomo_radar.recent_sol_migrations:
        return
    fomo_radar.recent_sol_migrations[t_key] = {
        "raw_mint": mint,
        "ts": time.time(),
        "pool": str(ev.get("pool") or ""),
        "sig": str(ev.get("signature") or ""),
        "evaluated": False,
    }
    _PRE_CHART.record_event("solana", t_key, "migration", "Migration")
    fomo_radar.save_state()




async def process_solana_dev_dumps(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
) -> None:
    """Раз в 45с проверяет баланс дева по активным Solana-алертам (где дев держал >=1%) и бьёт тревогу DEV DUMP."""
    global _LAST_SOL_DEV_DUMP_MONO
    if not cfg.helius_api_key or not fomo_radar.tracked_alerts:
        return
    now_m = time.monotonic()
    if (now_m - _LAST_SOL_DEV_DUMP_MONO) < 90.0:
        return
    _LAST_SOL_DEV_DUMP_MONO = now_m

    now_ts = time.time()
    dirty = False
    check_items: list[tuple[str, dict[str, Any], str, str, float, int]] = []
    for t_key, rec in list(fomo_radar.tracked_alerts.items()):
        if str(rec.get("chain") or "") != "solana" or rec.get("sol_dev_dumped"):
            continue
        if fomo_radar.is_token_muted(t_key) or not rec.get("targets"):
            continue
        if (now_ts - float(rec.get("alerted_at_ts") or now_ts)) > 3 * 3600.0:
            continue
        raw_cw = str(rec.get("raw_creator_wallet") or "").strip()
        raw_mint = str(rec.get("raw_address") or "").strip()
        init_pct = float(rec.get("initial_creator_pct") or 0.0)
        supply_raw = int(rec.get("total_supply_raw") or 0)
        if not raw_cw or not raw_mint or init_pct < 1.0 or supply_raw <= 0:
            continue
        check_items.append((t_key, rec, raw_cw, raw_mint, init_pct, supply_raw))

    if not check_items:
        return
    rpc_sem = asyncio.Semaphore(4)

    async def _chk_one(it: tuple[str, dict[str, Any], str, str, float, int]) -> float | None:
        _, _, cw_i, mint_i, _, sup_i = it
        async with rpc_sem:
            return await check_solana_creator_balance_pct(client, mint_i, cw_i, sup_i, cfg.helius_api_key)

    pct_results = await asyncio.gather(*(_chk_one(it) for it in check_items), return_exceptions=True)
    for (t_key, rec, raw_cw, raw_mint, init_pct, _supply_raw), cur_pct_raw in zip(check_items, pct_results):
        if isinstance(cur_pct_raw, Exception) or cur_pct_raw is None:
            continue
        cur_pct = float(cur_pct_raw)
        dropped_pct = init_pct - cur_pct
        if dropped_pct < 1.0:
            continue
        ref_mc = float(rec.get("peak_mcap") or rec.get("entry_mcap") or 0.0)
        dumped_usd = (dropped_pct / 100.0) * ref_mc
        if dropped_pct >= 1.5 or dumped_usd >= 300.0:
            rec["sol_dev_dumped"] = True
            dirty = True
            sym_raw = str(rec.get("symbol") or "TOKEN")
            if _ALPHA_HUNTER is not None:
                _ALPHA_HUNTER.record_rugger_dev(raw_cw, raw_mint, sym_raw, reason=f"DEV DUMP -{dropped_pct:.0f}%")
            gmgn_dev_u = html.escape(format_gmgn_token_url("solana", raw_mint), quote=True)
            msg_txt = (
                f'🚨 <b>DEV DUMP</b> · <a href="{gmgn_dev_u}"><b>${html.escape(sym_raw)}</b></a> · '
                f'<code>-{dropped_pct:.1f}% (~{format_usd(dumped_usd)}) · {cur_pct:.1f}% left</code> · '
                f'MC <code>~{format_usd(ref_mc)}</code>'
            )
            dev_card_age = now_ts - float(rec.get("alerted_at_ts") or now_ts)
            if dev_card_age > 12 * 3600.0:
                continue
            for t_chat, t_reply_id, t_thread_id in _reply_targets_for(fomo_radar, raw_mint, rec.get("targets")):
                await send_telegram_message(
                    client,
                    cfg,
                    msg_txt,
                    chat_id=t_chat,
                    reply_to_message_id=t_reply_id,
                    message_thread_id=t_thread_id,
                    disable_notification=(dev_card_age > 4 * 3600.0),
                )
            _spawn_bg(_notify_position_guards_event(
                client, cfg, chain="solana", ca=raw_mint, kind="dev_dump",
                detail=f"Dev dumped -{dropped_pct:.1f}% (~{format_usd(dumped_usd)})",
                cur_mcap=ref_mc,
            ))
            logger.info("🚨 SOL DEV DUMP: $%s дев %s -%.1f%%", sym_raw, raw_cw[:8], dropped_pct)
    if dirty:
        fomo_radar.save_state()


async def _dispatch_callout_ws_event(
    client: httpx.AsyncClient,
    cfg: Config,
    fomo_radar: ElysiumFomoRadar,
    ev: dict[str, Any],
) -> None:
    if _CALLOUTS is None or _GROUP_UI is None:
        return
    try:
        ch = str(ev.get("chain") or "elysium").lower()
        if ch == "elysium" and "elysium" not in cfg.chains:
            return
        ca = str(ev.get("token_address") or "").strip()
        sym_h = str(ev.get("token") or "TOKEN").strip().lstrip("$")
        handle = str(ev.get("trader") or "").strip().lstrip("@")
        alert_type = str(ev.get("alert_type") or "")
        usd_val = float(ev.get("usd_value") or 0.0)
        thesis_text = str(ev.get("thesis_text") or "").strip()
        if not ca or not handle or alert_type not in ("buy", "sell", "thesis"):
            return
        if is_ignored_token(ca, sym_h) or fomo_radar.is_token_muted(ca):
            return
        prof = _FOMO_DIR.by_handle.get(handle.lower()) if _FOMO_DIR is not None else None
        wallet = str(ev.get("wallet") or (prof or {}).get("solana" if ch == "solana" else "evm") or "")
        is_muted = _GROUP_UI.is_trader_muted(handle)

        # Fetch fresh DexScreener pair (and live candlestick chart for VIP, >=$800, or consensus co-buys)
        mcap_v = float(ev.get("mcap") or 0.0)
        liq_v = 0.0
        bp: dict[str, Any] | None = None
        pairs_co: list[dict[str, Any]] = []
        candlestick_png: bytes | None = None
        pair_key_co = (ch, ca.lower())
        active_co_map = getattr(_CALLOUTS, "active_callouts", None) or {}
        is_new_co_card = pair_key_co not in active_co_map
        if sym_h.upper() in ("", "TOKEN", "UNKNOWN"):
            sym_fb_co = str((active_co_map.get(pair_key_co) or {}).get("symbol") or (fomo_radar.tracked_alerts.get(ca.lower()) or {}).get("symbol") or "").strip().lstrip("$")
            if sym_fb_co and sym_fb_co.upper() not in ("TOKEN", "UNKNOWN"):
                sym_h = sym_fb_co
        if is_new_co_card and alert_type in ("buy", "thesis"):
            blk_r_co = fomo_radar.is_security_blocked(ch, ca)
            if blk_r_co:
                logger.info("🛡 CALLOUTS blocked (cached security block %s): $%s (%s)", blk_r_co, sym_h, ca[:8])
                return
            if _TRADER_STATS is not None and hasattr(_TRADER_STATS, "is_cross_chain_fade"):
                is_cf = _TRADER_STATS.is_cross_chain_fade(handle, is_manual_muted=is_muted)
                if alert_type == "buy" and is_cf:
                    logger.info("🛡 CALLOUTS blocked cross-chain fade @%s -> $%s", handle, sym_h)
                    return
                if alert_type == "thesis" and (is_muted or float(getattr(_TRADER_STATS, "rug_cooldown_until", {}).get(handle.lower()) or 0.0) > time.time()):
                    return
        if is_new_co_card and alert_type == "buy":
            is_cc_co, _ = _is_recent_copycat_ticker(fomo_radar, ch, ca, sym_h)
            if is_cc_co:
                logger.info("🛡 CALLOUTS blocked copycat ticker $%s (%s)", sym_h, ca[:8])
                return
        is_vip_co = handle.lower() in _CALLOUTS.pinned_vips
        is_clean_swing_co = _is_clean_swing_trader(handle, ch)
        is_repeat_co = (
            alert_type == "buy"
            and not is_muted
            and hasattr(_CALLOUTS, "is_repeat_accum_buy")
            and _CALLOUTS.is_repeat_accum_buy(ch, ca, handle, usd_val=usd_val, mcap_usd=mcap_v)
        )
        rot_co = (
            _CALLOUTS.get_recent_rotation(handle, exclude_ca=ca)
            if (alert_type == "buy" and not is_muted and hasattr(_CALLOUTS, "get_recent_rotation"))
            else None
        )
        is_eligible_co = is_vip_co or is_clean_swing_co or bool(is_repeat_co or rot_co)
        has_prior_co_buyer = bool(_CALLOUTS.recent_buys.get(pair_key_co))
        age_m_co: float | None = None
        if alert_type == "thesis" or is_eligible_co or usd_val >= 800.0 or has_prior_co_buyer or not is_new_co_card:
            tdata = await fetch_dex_token_cached(client, ca, ttl_sec=20.0, timeout=7.0, max_retries=1, chain=ch)
            pairs_raw_co = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
            if isinstance(pairs_raw_co, list) and pairs_raw_co:
                pairs_co = pairs_raw_co
                bp = select_best_pair(pairs_co, ch, ca)
                if bp:
                    sym_h = str((bp.get("baseToken") or {}).get("symbol") or sym_h)
                    mcap_v = float(bp.get("marketCap") or bp.get("fdv") or mcap_v or 0.0)
                    liq_v = float((bp.get("liquidity") or {}).get("usd") or 0.0)
                    age_m_co = _extract_pair_age_min(bp, pairs_co)
            if alert_type == "buy" and not is_muted and not is_vip_co and not is_clean_swing_co:
                is_repeat_co = bool(
                    hasattr(_CALLOUTS, "is_repeat_accum_buy")
                    and _CALLOUTS.is_repeat_accum_buy(ch, ca, handle, usd_val=usd_val, mcap_usd=mcap_v)
                )
                is_eligible_co = bool(is_repeat_co or rot_co)

        # v9 Anti-Scam Firewall for ALL NEW CALLOUTS cards (zero bypass for pinned_vips, clean_swing, or thesis!)
        fw_creator_co = ""
        fw_sec_text_co = ""
        vol_h1_co = float(((bp or {}).get("volume") or {}).get("h1") or 0.0) if isinstance(bp, dict) else 0.0
        if is_new_co_card and bp is not None and alert_type == "thesis" and (mcap_v > 1_500_000.0 or (isinstance(bp.get("volume"), dict) and vol_h1_co < 50_000.0)):
            logger.info("🛡 CALLOUTS thesis filtered (flat/mega $%s MC %s, 1h Vol %s)", sym_h, format_usd(mcap_v), format_usd(vol_h1_co))
            return
        whale_entry_mcap_co = mcap_v
        whale_entry_ts_co = time.time()
        hold_60s_co = False
        is_l2_co_m = ch in _L2_ALPHA_CHAINS
        min_co_mc_m = 35_000.0 if is_l2_co_m else 55_000.0
        min_co_liq_m = 15_000.0 if is_l2_co_m else 25_000.0
        if is_new_co_card and bp is not None and (
            (alert_type == "buy" and is_eligible_co and mcap_v >= min_co_mc_m and liq_v >= min_co_liq_m)
            or (alert_type == "thesis" and thesis_text.strip() and not _is_low_effort_thesis(thesis_text) and liq_v >= 15_000.0)
        ):
            if alert_type == "buy" and is_eligible_co:
                vq_ok_co, vq_r_co = check_entry_volume_quality(
                    bp, mcap_v, liq_v, age_min=age_m_co, pairs=pairs_co, whale_count=1, chain=ch,
                )
                if not vq_ok_co:
                    logger.info("🛡 CALLOUTS volume gate blocked @%s $%s: %s", handle, sym_h, vq_r_co)
                    return
                chase_blk_co, chase_r_co = _check_anti_chase(bp, age_m_co, is_solo=True)
                if chase_blk_co:
                    logger.info("🛑 CALLOUTS Anti-Chase blocked @%s $%s: %s", handle, sym_h, chase_r_co)
                    return
                if _EARLY_HOLD_CONFIRM_SEC > 0.0 and (mcap_v < 250_000.0 or (age_m_co is not None and age_m_co < 180.0)):
                    ok_h_co, fresh_bp_co, fresh_pairs_co = await _incubate_early_token(
                        client, cfg, fomo_radar, None,
                        chain=ch, ca=ca, sym_raw=sym_h,
                        entry_mcap=mcap_v, entry_liq=liq_v, min_liq=min_co_liq_m,
                        watch_handles=[handle], watch_wallets=([wallet] if wallet else None),
                        min_mc_ratio=0.90, min_buys_ratio=0.50,
                    )
                    if not ok_h_co:
                        return
                    hold_60s_co = True
                    if fresh_bp_co is not None:
                        bp = fresh_bp_co
                        pairs_co = fresh_pairs_co
                        mcap_v = float(bp.get("marketCap") or bp.get("fdv") or mcap_v)
                        liq_v = float((bp.get("liquidity") or {}).get("usd") or liq_v)
                        age_m_co = _extract_pair_age_min(bp, pairs_co)
            if ch == "solana":
                p_addrs_co = {str(p.get("pairAddress") or "").strip() for p in pairs_co if isinstance(p, dict) and p.get("pairAddress")}
                snap_co = await fetch_solana_deep_snapshot(client, ca, p_addrs_co, cfg.helius_api_key, _FOMO_DIR)
                max_t10_co = 30.0 if (alert_type == "thesis" and mcap_v >= 300_000.0) else 26.0
                max_b_co = 18.0 if (alert_type == "thesis" and mcap_v >= 300_000.0) else 16.0
                max_t1_co = 8.0
                bundle_co = await detect_solana_bundles(client, ca, snap_co, cfg.helius_api_key, bp.get("pairCreatedAt"), early_stop_pct=max_b_co)
                snap_co["bundle"] = bundle_co
                ok_fw_co, fw_r_co = evaluate_solana_firewall(
                    snap_co, bundle_co, bp, mcap_v, liq_v,
                    alpha_hunter=_ALPHA_HUNTER, helius_api_key=cfg.helius_api_key,
                    max_top10_pct=max_t10_co, max_top1_pct=max_t1_co, max_bundle_pct=max_b_co,
                )
                if not ok_fw_co:
                    if _should_cache_security_block(fw_r_co):
                        fomo_radar.mark_security_blocked(ch, ca, fw_r_co)
                    logger.info("🛡 CALLOUTS Solana firewall blocked (%s) $%s: %s", alert_type, sym_h, fw_r_co)
                    return
                fw_creator_co = str(snap_co.get("creator") or "")
                fw_sec_text_co = str(snap_co.get("sec_text") or "")
            elif ch in _EVM_ALL_CHAINS:
                ok_fw_co, fw_r_co, mc_sec_co = await evaluate_evm_firewall(
                    client, ch, ca, bp, age_m_co,
                    alpha_hunter=_ALPHA_HUNTER, mcap_val=mcap_v, liq_usd=liq_v,
                )
                if not ok_fw_co:
                    if _should_cache_security_block(fw_r_co):
                        fomo_radar.mark_security_blocked(ch, ca, fw_r_co)
                    logger.info("🛡 CALLOUTS EVM firewall blocked (%s/%s) $%s: %s", ch, alert_type, sym_h, fw_r_co)
                    return
                fw_creator_co = str(mc_sec_co.get("creator_address") or "")
                fw_sec_text_co = str(mc_sec_co.get("sec_text") or "")

            expected_setup_co = (
                ("vip_thesis" if is_vip_co else "thesis")
                if alert_type == "thesis"
                else (
                    "pinned_vip_solo"
                    if is_vip_co
                    else (
                        "clean_swing_solo"
                        if is_clean_swing_co
                        else ("whale_rotation" if rot_co else "smart_accum")
                    )
                )
            )
            cb_co = _CIRCUIT_BREAKER.evaluate_setup("callouts", expected_setup_co, ch, _LEARNING_LEDGER)
            if cb_co.get("shadow_only"):
                logger.info("⚡ CircuitBreaker shadow-only callouts/%s (%s): $%s (%s)", expected_setup_co, ch, sym_h, cb_co.get("reason"))
                _record_learning_alert(
                    chain=ch, ca=ca, symbol=sym_h, source="callouts", setup=expected_setup_co,
                    entry_mcap=mcap_v, liq_usd=liq_v, whales=1, lead=handle, shadow_only=True,
                )
                return

        if bp is not None and (
            (alert_type == "thesis" and thesis_text.strip() and not _is_low_effort_thesis(thesis_text) and liq_v >= 15_000.0)
            or (alert_type == "buy" and is_eligible_co and liq_v >= 20_000.0)
        ):
            _, _, bpct = extract_buys_sells(bp, age_m_co)
            candlestick_png = await _render_live_chart_for_pair(
                client, bp, age_m_co, entry_mcap=mcap_v, buys_pct=bpct, network=ch, allow_fallback=False,
                whale_entry_ts=whale_entry_ts_co, whale_entry_mcap=whale_entry_mcap_co,
            )

        trader_class = (
            _TRADER_STATS.get_trader_entry_class(
                handle,
                pinned_vips=_CALLOUTS.pinned_vips,
                fomo_profile=prof,
            )
            if _TRADER_STATS is not None
            else "normal"
        )
        tracked_rec_co = fomo_radar.tracked_alerts.get(ca.lower())
        existing_tracked_mcap = float((tracked_rec_co or {}).get("entry_mcap") or 0.0)
        existing_reply_target: tuple[str, int, int | None] | None = None
        if tracked_rec_co and tracked_rec_co.get("targets"):
            r_targets = _reply_targets_for(fomo_radar, ca, tracked_rec_co.get("targets"))
            if r_targets:
                existing_reply_target = r_targets[0]
        ins_hunter_co = getattr(_CALLOUTS, "insider_hunter", None)
        is_confirmed_insider_co = bool(
            wallet and ins_hunter_co is not None and ins_hunter_co.is_tracked_insider(wallet)
        )

        res = await _CALLOUTS.process_event(
            client=client,
            cfg=cfg,
            group_ui=_GROUP_UI,
            fomo_dir=_FOMO_DIR,
            trader_stats=_TRADER_STATS,
            alpha_hunter=_ALPHA_HUNTER,
            send_photo_fn=send_telegram_photo,
            send_text_fn=send_telegram_message,
            chain=ch,
            ca=ca,
            symbol=sym_h,
            handle=handle,
            alert_type=alert_type,
            usd_val=usd_val,
            mcap_val=mcap_v,
            liq_usd=liq_v,
            thesis_text=thesis_text,
            wallet=wallet,
            tx_hash=str(ev.get("tx_hash") or ev.get("signature") or ""),
            pair=bp,
            is_migration=(ch == "solana" and ca.lower() in fomo_radar.recent_sol_migrations),
            is_muted=is_muted,
            candlestick_png=candlestick_png,
            trader_class=trader_class,
            existing_tracked_mcap=existing_tracked_mcap,
            existing_reply_target=existing_reply_target,
            creator_wallet=fw_creator_co or str((tracked_rec_co or {}).get("creator_wallet") or ""),
            already_alerted_in_main_feed=bool(tracked_rec_co and tracked_rec_co.get("targets")),
            is_confirmed_insider=is_confirmed_insider_co,
            sec_text=fw_sec_text_co or str((tracked_rec_co or {}).get("sec_text") or ""),
            author_exited=bool(handle.lower() in {str(x).lower() for x in ((tracked_rec_co or {}).get("exited_handles") or set())}),
            is_clean_swing=is_clean_swing_co,
            whale_entry_mcap=whale_entry_mcap_co,
            hold_60s_confirmed=hold_60s_co,
        )
        # Items #8 & #9: CROWD TOP & unverified vip_thesis NEVER mirror to APEX.
        # GROWING INTEREST only mirrors when midcap + liquidity + age floors pass.
        if isinstance(res, dict) and int(res.get("growing_milestone") or 0) >= 100_000:
            gm_k = int(int(res.get("growing_milestone") or 100_000) // 1000)
            gi_age_m = _extract_pair_age_min(bp) if isinstance(bp, dict) else None
            gi_mc = float(res.get("cur_mcap") or mcap_v or 0.0)
            gi_tot = float(res.get("total_loaded") or 0.0)
            gi_sym = str(res.get("symbol") or sym_h or "").strip().lstrip("$")
            if (
                gi_sym
                and gi_sym.upper() not in ("TOKEN", "UNKNOWN")
                and 0.0 < gi_tot <= max(500_000.0, liq_v * 2.5)
                and gi_mc >= 300_000.0
                and liq_v >= 50_000.0
                and (gi_age_m is None or gi_age_m >= 30.0)
            ):
                _spawn_bg(
                    _mirror_apex_signal(
                        client,
                        cfg,
                        source="GROWING INTEREST",
                        dedup_key=f"gi:{ca.lower()}:{gm_k}k",
                        title=f"${html.escape(gi_sym)} · ${gm_k}K+ LOADED",
                        body_lines=[
                            f"<b>Total:</b> <code>{format_usd(res.get('total_loaded') or 0)}</code> ({int(res.get('whales_count') or 0)} wallets)",
                            build_metrics_blockquote(gi_mc, liq_v, age_min=gi_age_m).replace("<blockquote>", "").replace("</blockquote>", ""),
                        ],
                        ca=ca,
                        chain=ch,
                        entry_mcap=gi_mc,
                        liq_usd=liq_v,
                        age_min=gi_age_m,
                    )
                )
        if isinstance(res, dict) and res.get("action") == "card" and res.get("msg_id"):
            r_reason = str(res.get("reason") or "")
            _bump_telemetry("alerts_sent", "callouts")
            _record_learning_alert(
                chain=ch,
                ca=ca,
                symbol=sym_h,
                source="callouts",
                setup=r_reason or "callout",
                entry_mcap=mcap_v,
                liq_usd=liq_v,
                whales=max(int(res.get("co_cnt") or 1), 1),
                lead=handle,
                msg_id=int(res["msg_id"]),
                thread_id=res.get("thread_id"),
            )
            if alert_type == "buy" and (r_reason or "").strip().lower() in _PAPER_MEME_SETUPS:
                _co_conv_ev = evaluate_conviction_entry_badge(
                    setup=r_reason,
                    mcap_val=mcap_v,
                    liq_usd=liq_v,
                    best_pair=bp,
                    whale_entry_mcap=(whale_entry_mcap_co if whale_entry_mcap_co > 0.0 else mcap_v),
                    hold_60s_confirmed=hold_60s_co,
                    whale_count=max(int(res.get("co_cnt") or 1), 1),
                    proven_count=(1 if (is_vip_co or is_clean_swing_co) else 0),
                )
                _spawn_bg(_paper_try_open_meme(
                    client, cfg, chain=ch, ca=ca, symbol=sym_h, setup=r_reason,
                    entry_mcap=mcap_v, liq_usd=liq_v,
                    conviction_tier=str((_co_conv_ev or {}).get("tier") or "buy_05x"),
                    lead=handle, whales=max(int(res.get("co_cnt") or 1), 1),
                    signal_url=_build_group_signal_url(str(res["chat_id"]), int(res["msg_id"]), res.get("thread_id")),
                ))
            cid_s = str(res["chat_id"])
            mid_i = int(res["msg_id"])
            ca_norm = str(res.get("ca") or ca)
            ca_db = ca_norm.lower()
            h_low_r = str(res.get("handle") or handle.lower())
            cap_r = str(res.get("caption") or "")
            mk_r = res.get("markup")
            is_photo_co = bool(res.get("is_photo", False))
            _cache_alert_html(
                cid_s,
                mid_i,
                cap_r,
                mk_r,
                is_photo=is_photo_co,
                active_tab="overview",
                meta={"entry_mcap": mcap_v, "ca": ca_norm, "chain": ch, "dossier_handle": h_low_r},
            )
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                _spawn_bg(
                    _CLOUD_BRIDGE.push_sync(
                        client,
                        cards=[
                            {
                                "card_key": f"{cid_s}:{mid_i}",
                                "ca": ca_db,
                                "chat_id": cid_s,
                                "msg_id": mid_i,
                                "thread_id": res.get("thread_id"),
                                "is_photo": is_photo_co,
                                "entry_mcap": mcap_v,
                                "overview_html": cap_r,
                                "markup": mk_r,
                                "active_tab": "overview",
                            }
                        ],
                    )
                )
                if res.get("dossier_html"):
                    _spawn_bg(
                        _CLOUD_BRIDGE.push_private_sync(
                            client,
                            trader_dossiers={h_low_r: str(res["dossier_html"])},
                        )
                    )
                cached_co_snap = _SNAP_CACHE.get(ca_db)
                if cached_co_snap and isinstance(cached_co_snap[1], dict) and cached_co_snap[1].get("ok"):
                    co_hld_bq = (
                        build_holders_blockquote(cached_co_snap[1], ca_norm, chain=ch)
                        if ch == "solana"
                        else _build_multichain_holders_blockquote(ch, ca_db, sec_data=cached_co_snap[1])
                    )
                    _spawn_bg(_CLOUD_BRIDGE.push_sync(client, snapshots=[{"ca": ca_db, "holders_html": co_hld_bq}]))
    except Exception as exc:
        logger.debug("CALLOUTS ws dispatch error: %s", _redact_secrets(exc))


async def poll_once(
    client: httpx.AsyncClient,
    cfg: Config,
    stats: BotRuntimeStats,
    fomo_radar: ElysiumFomoRadar | None = None,
) -> None:
    """Горячий цикл милстоунов 2x/3x/5x/10x и pullback для всех активных сетей."""
    stats.cycles += 1
    if stats.paused:
        return

    if fomo_radar is not None:
        try:
            await process_fomo_radar_milestones(client, cfg, fomo_radar, stats)
        except Exception as exc:
            logger.warning("Ошибка в цикле милстоунов: %s", _redact_secrets(exc))
        fomo_radar.flush_state_if_dirty()


async def _maintenance_loop(
    client: httpx.AsyncClient,
    cfg: Config,
    stats: BotRuntimeStats,
    fomo_radar: ElysiumFomoRadar,
    stop_event: asyncio.Event,
) -> None:
    """Фоновый цикл обслуживания (каждые 10с): DexPaid, SOL dev dumps, AlphaHunter, оценка сделок, дайджест и D1-синк."""
    while not stop_event.is_set():
        try:
            if not stats.paused:
                try:
                    await process_dexscreener_paid_boosts(client, cfg, fomo_radar, stats)
                    await process_volume_breakout_radar(client, cfg, fomo_radar, stats)
                    await process_solana_dev_dumps(client, cfg, fomo_radar)
                    await process_alpha_hunter(client, cfg, stats)
                    if _ALPHA_HUNTER is not None and _FOMO_DIR is not None:
                        _on_winner_cb = _make_on_winner_cb(client, cfg)
                        now_gt_m = time.monotonic()
                        evm_chains_gt = tuple(c for c in _EVM_ALL_CHAINS if c in cfg.chains)
                        if evm_chains_gt and (now_gt_m - _ALPHA_HUNTER._last_evm_gt_trending_mono) >= 900.0:
                            _ALPHA_HUNTER._last_evm_gt_trending_mono = now_gt_m
                            _spawn_bg(
                                _ALPHA_HUNTER.discover_evm_from_geckoterminal_trending(
                                    client,
                                    chains=evm_chains_gt,
                                    fomo_dir=_FOMO_DIR,
                                    min_interval_sec=0.0,
                                    on_winner_analyzed=_on_winner_cb,
                                )
                            )
                        if cfg.helius_api_key and (now_gt_m - _ALPHA_HUNTER._last_sol_gt_trending_mono) >= 1800.0:
                            _ALPHA_HUNTER._last_sol_gt_trending_mono = now_gt_m
                            _spawn_bg(
                                _ALPHA_HUNTER.discover_solana_from_geckoterminal_trending(
                                    client, cfg.helius_api_key, _FOMO_DIR, min_interval_sec=0.0, on_winner_analyzed=_on_winner_cb
                                )
                            )
                    if _MACRO_RADARS is not None and _GROUP_UI is not None:
                        pulse_kw: dict[str, Any] = {
                            "client": client,
                            "cfg": cfg,
                            "group_ui": _GROUP_UI,
                            "macro_radars": _MACRO_RADARS,
                            "send_text_fn": send_telegram_message,
                            "send_photo_fn": send_telegram_photo,
                            "delete_msg_fn": delete_telegram_message,
                            "trader_stats": _TRADER_STATS,
                            "scanner_stats": {
                                "ws_events": len(fomo_radar.seen_ws_events),
                                "tokens_seen": len(fomo_radar.token_buyers),
                                "alerts_sent": int(getattr(stats, "alerts_sent", 0)),
                            },
                        }
                        if "learning_ledger" in maybe_send_market_pulse.__code__.co_varnames:
                            pulse_kw["learning_ledger"] = _LEARNING_LEDGER
                        if "active_callouts" in maybe_send_market_pulse.__code__.co_varnames:
                            pulse_kw["active_callouts"] = (_CALLOUTS.active_callouts if _CALLOUTS is not None else None)
                        _spawn_bg(maybe_send_market_pulse(**pulse_kw))
                    # FOMO API removed in v8 — 100% autonomous on-chain radars (EVM WSS + Helius WS + PumpPortal)
                    await _check_stream_watchdogs(client, cfg)
                except Exception as exc:
                    logger.debug("Ошибка в maintenance radar step: %s", _redact_secrets(exc))

                if _TRADER_STATS is not None:
                    try:
                        await _TRADER_STATS.evaluate_active_trades(client)
                        if _ALPHA_HUNTER is not None:
                            for cl in (_TRADER_STATS.recent_closed or [])[-25:]:
                                if not isinstance(cl, dict) or not cl.get("is_rug"):
                                    continue
                                cl_ca = str(cl.get("raw_address") or cl.get("token_address") or "")
                                tr_rec = fomo_radar.tracked_alerts.get(cl_ca.lower())
                                cw = str((tr_rec or {}).get("raw_creator_wallet") or (tr_rec or {}).get("creator_wallet") or "")
                                if cw:
                                    _ALPHA_HUNTER.record_rugger_dev(cw, cl_ca, str(cl.get("symbol") or "TOKEN"), reason="closed_rug")
                        _today_dig_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                        if _today_dig_utc not in _DIGEST_SENT_DAYS_MEM and _TRADER_STATS.should_send_daily_digest(target_utc_hour=6):
                            alerted_set = {k for k, v in fomo_radar.alerted_milestones.items() if v}
                            digest_data = _TRADER_STATS.get_daily_digest_data(24.0, alerted_addrs=alerted_set)
                            sent = await post_and_pin_digest(client, cfg, digest_data)
                            if sent:
                                _TRADER_STATS.mark_digest_sent()
                                await _TRADER_STATS.sync_to_github(client)
                                logger.info("📰 Ежедневный PNG-дайджест FOMO (09:00 МСК) отправлен, закреплён и сохранён!")
                    except Exception as exc:
                        logger.warning("Ошибка авто-оценки статистики / дайджеста: %s", _redact_secrets(exc), exc_info=True)

                try:
                    global _DEDUP_PUSH_URGENT
                    if _PAPER_TRADER.should_send_morning_brief(target_msk_hour=9, max_msk_hour=12):
                        brief_html = _PAPER_TRADER.build_morning_brief_html(stream_health=_STREAM_HEALTH)
                        brief_kb = {"inline_keyboard": [[
                            {"text": "📊 Portfolio", "callback_data": "pp:dash"},
                            {"text": "🩺 Status", "callback_data": "wd:status"},
                        ]]}
                        if await _paper_send_owner_dm(client, cfg, brief_html, reply_markup=brief_kb, disable_notification=True):
                            _PAPER_TRADER.mark_morning_brief_sent()
                            _DEDUP_PUSH_URGENT = True
                    ready_html = _PAPER_TRADER.check_arena_ready_alert(min_trades=30)
                    if ready_html:
                        _DEDUP_PUSH_URGENT = True
                        await _paper_send_owner_dm(
                            client, cfg, ready_html,
                            reply_markup={"inline_keyboard": [[{"text": "⚔️ Arena", "callback_data": "pp:tab:arena"}]]},
                            disable_notification=False,
                        )
                except Exception as exc:
                    logger.warning("Ошибка Morning Brief / Arena Ready: %s", _redact_secrets(exc))

                _spawn_bg(_sync_social_trading_rosters(client, cfg))

                if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                    now_m = time.monotonic()
                    if (now_m - _CLOUD_BRIDGE.last_state_pull_mono) >= 60.0:
                        _CLOUD_BRIDGE.last_state_pull_mono = now_m
                        _maybe_log_telemetry()
                        _spawn_bg(_CLOUD_BRIDGE.sync_edge_mutes_into_local(client, fomo_radar, _GROUP_UI, callouts_engine=_CALLOUTS, macro_radars=_MACRO_RADARS, watchdog_state=_WATCHDOG_PERSIST, on_learning_ledger=_merge_learning_ledger, on_apex_seen=_merge_apex_seen, on_pre_chart=_PRE_CHART.merge_state, on_paper_trader=_PAPER_TRADER.merge_state, on_digest_day=_merge_last_digest_day))
                    dedup_elapsed = now_m - _CLOUD_BRIDGE.last_dedup_push_mono
                    if dedup_elapsed >= 300.0 or (_DEDUP_PUSH_URGENT and dedup_elapsed >= 15.0):
                        _CLOUD_BRIDGE.last_dedup_push_mono = now_m
                        _DEDUP_PUSH_URGENT = False
                        dedup_kv = _build_dedup_kv_payload(fomo_radar)
                        hb_kv = {
                            "last_block": getattr(fomo_radar, "last_block", None) if fomo_radar else None,
                            "cycles": int(getattr(stats, "cycles", 0) or 0),
                            "alerts_sent": int(getattr(stats, "alerts_sent", 0) or 0),
                            "paused": bool(getattr(stats, "paused", False)),
                            "fomo_db_count": len(_FOMO_DIR.by_handle) if _FOMO_DIR is not None else 0,
                            "ts": int(time.time()),
                        }
                        if dedup_kv:
                            _spawn_bg(_CLOUD_BRIDGE.push_sync(client, kv={"dedup_state": dedup_kv, "bot_heartbeat": hb_kv}))
                    if (now_m - _CLOUD_BRIDGE.last_sync_mono) >= 600.0:
                        _CLOUD_BRIDGE.last_sync_mono = now_m
                        sync_payload = build_full_sync_payload(
                            fomo_radar=fomo_radar,
                            trader_stats=_TRADER_STATS,
                            alpha_hunter=_ALPHA_HUNTER,
                            fomo_dir=_FOMO_DIR,
                            group_ui=_GROUP_UI,
                            stats=stats,
                            vip_set=VIP_FOMO_TRADERS,
                            muted_set=MUTED_SOLO_TRADERS,
                        )
                        _spawn_bg(_CLOUD_BRIDGE.push_sync(client, **sync_payload))

                if _CALLOUTS is not None:
                    try:
                        await _CALLOUTS.maintenance_tick(
                            client=client,
                            cfg=cfg,
                            group_ui=_GROUP_UI,
                            fomo_dir=_FOMO_DIR,
                            trader_stats=_TRADER_STATS,
                            alpha_hunter=_ALPHA_HUNTER,
                            cloud_bridge=_CLOUD_BRIDGE,
                            send_photo_fn=send_telegram_photo,
                            send_doc_fn=send_telegram_document,
                        )
                        for (_, _ca_k), _crec in list(_CALLOUTS.active_callouts.items()):
                            _cm_c = float(_crec.get("cur_mcap") or 0.0)
                            if _cm_c > 0.0:
                                _liq_c = 0.0 if _crec.get("bp_is_dead_side_pool") else float(_crec.get("liq_usd") or 0.0)
                                _pk_c = float(_crec.get("peak_mcap") or _cm_c)
                                if _liq_c > 0.0 and not is_sane_mcap_for_liq(_pk_c, _liq_c):
                                    _pk_c = _cm_c
                                _update_learning_outcome(
                                    str(_crec.get("chain") or ""),
                                    str(_crec.get("ca") or _ca_k),
                                    _cm_c,
                                    peak_mcap=_pk_c,
                                    liq_usd=_liq_c,
                                    source="callouts",
                                )
                    except Exception as exc:
                        logger.debug("Ошибка CALLOUTS maintenance: %s", _redact_secrets(exc))

                fomo_radar.flush_state_if_dirty()
                if _ALPHA_HUNTER is not None and hasattr(_ALPHA_HUNTER, "flush_if_dirty"):
                    _ALPHA_HUNTER.flush_if_dirty()
                if _TRADER_STATS is not None:
                    _TRADER_STATS.flush_if_dirty()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("Ошибка в _maintenance_loop: %s", _redact_secrets(exc))
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=10.0)
        except asyncio.TimeoutError:
            pass


def _parse_usd_token_val(num_s: str, suf: str) -> float:
    val_u = float(num_s)
    s_up = str(suf or "").upper()
    if s_up == "B":
        return val_u * 1_000_000_000.0
    if s_up == "M":
        return val_u * 1_000_000.0
    if s_up == "K":
        return val_u * 1_000.0
    return val_u


def _extract_macro_trade_usd(topic_slot: str, plain: str) -> float:
    """Extracts ACTUAL position/bet size (never 30d PnL, wallet equity, whales bias, or PM profit)."""
    txt = str(plain or "")
    if topic_slot == "hyperliquid":
        best_hl = 0.0
        for m_hl in re.finditer(r"\b(?:Size|Notional|Total)\s+\$([0-9]+(?:\.[0-9]+)?)\s*([KMB])", txt, re.IGNORECASE):
            val = _parse_usd_token_val(m_hl.group(1), m_hl.group(2))
            if val > best_hl:
                best_hl = val
        return best_hl
    if topic_slot == "polymarket":
        bet_matches = re.findall(r"\$([0-9]+(?:\.[0-9]+)?)\s*([KMB])\s*@\s*\d+¢", txt)
        if bet_matches:
            return max(_parse_usd_token_val(n, s) for n, s in bet_matches)
        best_pm = 0.0
        skip_markers = ("profit", "pnl", "top-#", "wallet", "mkt 24h", "fill ", "thin book", "book (", "ends ")
        for ln in txt.splitlines():
            ln_l = ln.lower()
            if any(mk in ln_l for mk in skip_markers):
                continue
            for m_pm in re.finditer(r"\$([0-9]+(?:\.[0-9]+)?)\s*([KMB])", ln):
                val = _parse_usd_token_val(m_pm.group(1), m_pm.group(2))
                if val > best_pm:
                    best_pm = val
        return best_pm
    return 0.0


def _build_macro_apex_dedup_key(
    topic_slot: str,
    plain: str,
    reply_markup: dict[str, Any] | None = None,
) -> str:
    """Builds canonical 12h APEX dedup key per (coin, side) on HL or per market slug/question on PM."""
    lines = [ln.strip() for ln in str(plain or "").splitlines() if ln.strip()]
    head_plain = lines[0] if lines else topic_slot.upper()
    if topic_slot == "hyperliquid":
        m_coin = re.search(r"\$([A-Za-z0-9_.\-]{1,16})\b", head_plain)
        m_side = re.search(r"\b(LONG|SHORT)\b", head_plain, re.IGNORECASE)
        if m_coin and m_side:
            return f"hl:{m_coin.group(1).lower()}:{m_side.group(1).lower()}"
        if m_coin and "FUNDING ARB" in head_plain.upper():
            return f"hl:arb:{m_coin.group(1).lower()}"
        return head_plain[:40].lower()
    if topic_slot == "polymarket":
        if isinstance(reply_markup, dict):
            for row in reply_markup.get("inline_keyboard") or []:
                if not isinstance(row, list):
                    continue
                for btn in row:
                    u = str((btn or {}).get("url") or "")
                    m_sl = re.search(r"polymarket\.com/event/([^/?#]+)", u, re.IGNORECASE)
                    if m_sl:
                        return f"pm:{m_sl.group(1).lower()[:56]}"
        if len(lines) >= 2:
            q_norm = re.sub(r"\s+", " ", lines[1].lower()).strip()
            if q_norm:
                return f"pm:{q_norm[:56]}"
        return f"pm:{head_plain[:40].lower()}"
    return head_plain[:40].lower()


async def _macro_send_with_apex(
    client: httpx.AsyncClient,
    cfg: Config,
    topic_slot: str,
    text: str,
    reply_markup: dict[str, Any] | None = None,
    disable_notification: bool = False,
    reply_to_message_id: int | None = None,
    photo_bytes: bytes | None = None,
) -> list[tuple[str, int, int | None]]:
    eff_text = _trim_caption_html(text, limit=1000) if photo_bytes else text
    targets = await broadcast_alert(
        client,
        cfg,
        topic_slot,
        eff_text,
        reply_markup=reply_markup,
        photo_bytes=photo_bytes,
        disable_notification=disable_notification,
        reply_to_message_id=reply_to_message_id,
    )
    if targets:
        global _DEDUP_PUSH_URGENT
        _DEDUP_PUSH_URGENT = True
    if targets and not reply_to_message_id:
        plain = html.unescape(re.sub(r"<[^>]+>", "", text))
        max_usd = _extract_macro_trade_usd(topic_slot, plain)
        apr_m = re.search(r"(\d+(?:\.\d+)?)%\s*APR", plain, re.IGNORECASE)
        max_apr = float(apr_m.group(1)) if apr_m else 0.0
        oi_m = re.search(r"(\d+(?:\.\d+)?)%\s*OI", plain, re.IGNORECASE)
        max_oi_pct = float(oi_m.group(1)) if oi_m else 0.0
        hdr_first = plain.splitlines()[0] if plain else ""
        is_hl_major_hdr = bool(re.search(r"\$(?:BTC|ETH|SOL)\b", hdr_first))
        is_hl_apex = topic_slot == "hyperliquid" and (
            "WHALE CLUSTER" in plain
            or "FRESH INSIDER CLUSTER" in plain
            or "PRIME SQUEEZE SETUP" in plain
            or "PRIME DUMP SETUP" in plain
            or ("FUNDING ARB" in plain and max_apr >= 80.0)
            or (("WHALE OPEN" in plain) and max_usd >= 3_000_000.0)
            or (
                any(tag in plain for tag in ("FRESH INSIDER", "DORMANT INSIDER", "ARMED FRESH"))
                and not is_hl_major_hdr
                and (max_usd >= 150_000.0 or max_oi_pct >= 0.50)
            )
        )
        is_pm_apex = topic_slot == "polymarket" and (
            "RESONANCE" in plain
            or ("NICHE SNIPER" in plain and max_usd >= 15_000.0)
            or ("INSIDER ALERT" in plain and max_usd >= 25_000.0)
            or ("WHALE CLUSTER" in plain and max_usd >= 50_000.0)
            or ("TOP SHARK" in plain and max_usd >= 50_000.0)
            or ("BIG POSITION" in plain and max_usd >= 50_000.0)
            or ("ALL-IN" in plain and max_usd >= 50_000.0)
        )
        if is_hl_apex or is_pm_apex:
            raw_lines = [
                ln.strip().replace("<blockquote>", "").replace("</blockquote>", "")
                for ln in text.splitlines()
                if ln.strip()
            ]
            head = raw_lines[0] if raw_lines else topic_slot.upper()
            b_lines: list[str] = []
            for ln in raw_lines[1:]:
                if "Takeaway:" in ln or not ln:
                    continue
                if len(b_lines) < 3:
                    b_lines.append(ln)
            _spawn_bg(
                _mirror_apex_signal(
                    client,
                    cfg,
                    source=topic_slot.upper(),
                    dedup_key=_build_macro_apex_dedup_key(topic_slot, plain, reply_markup),
                    title=head,
                    body_lines=b_lines,
                    markup=reply_markup,
                    photo_bytes=photo_bytes,
                )
            )
    return targets


async def _macro_radars_loop(
    client: httpx.AsyncClient,
    cfg: Config,
    stats: BotRuntimeStats,
    stop_event: asyncio.Event,
) -> None:
    """Независимый цикл Hyperliquid & Polymarket Macro-радаров (каждые 15с)."""
    while not stop_event.is_set():
        try:
            if not stats.paused and cfg.enable_macro_radars and _MACRO_RADARS is not None:
                await _MACRO_RADARS.poll_once(client, cfg, _GROUP_UI, _macro_send_with_apex)
                _MACRO_RADARS.flush_if_dirty()
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("Ошибка в цикле Macro-радаров: %s", _redact_secrets(exc))
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=15.0)
        except asyncio.TimeoutError:
            pass


def _extract_dm_solana_mint(text: str) -> str | None:
    t = str(text or "").strip()
    if not t:
        return None
    if _VALID_SOL_MINT_RE.fullmatch(t):
        return t
    m = re.search(
        r"(?:gmgn\.ai/sol/token|dexscreener\.com/solana|solscan\.io/token|pump\.fun(?:/coin)?|birdeye\.so/token)/([1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#\s]|$)",
        t,
        re.I,
    )
    return m.group(1) if m else None


async def telegram_commands_loop(
    client: httpx.AsyncClient,
    cfg: Config,
    stats: BotRuntimeStats,
    stop_event: asyncio.Event,
) -> None:
    """
    Полностью автономный цикл обработки интерактивных кнопок карточек (callback_query)
    и пассивной проверки голого контракта 0x... в личке владельца.
    Все slash-команды удалены; бот работает 100% автоматически.
    """
    offset = 0
    base_tg = f"https://api.telegram.org/bot{cfg.telegram_bot_token}"

    # Очищаем меню slash-команд в Telegram во всех скоупах (никакого мусора в UI)
    for scope_body in (
        {},
        {"scope": {"type": "all_private_chats"}},
        {"scope": {"type": "all_group_chats"}},
        {"scope": {"type": "all_chat_administrators"}},
    ):
        await request_json_safe(
            client,
            "POST",
            f"{base_tg}/deleteMyCommands",
            json_body=scope_body,
        )

    async def _exec_edge_cmd_and_ack(cid: int, coro: Any) -> None:
        if cid:
            if cid in _INFLIGHT_EDGE_CMD_IDS:
                return
            _INFLIGHT_EDGE_CMD_IDS.add(cid)
        try:
            await coro
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Ошибка выполнения Edge-команды #%d: %s", cid, _redact_secrets(exc))
        finally:
            if cid:
                _INFLIGHT_EDGE_CMD_IDS.discard(cid)
        if cid and _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
            await _CLOUD_BRIDGE.ack_commands(client, [cid])

    last_edge_activity_mono = time.monotonic()
    while not stop_event.is_set():
        try:
            updates_batch: list[tuple[int, dict[str, Any]]] = []
            if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                # Edge Webhook режим (Cloudflare Worker принимает нажатия кнопок 24/7 без 409 Conflict)
                cmds = await _CLOUD_BRIDGE.poll_commands(client)
                immediate_ack_ids: list[int] = []
                for item in cmds:
                    cid = int(item.get("id") or 0)
                    if cid and cid in _INFLIGHT_EDGE_CMD_IDS:
                        continue
                    kind = str(item.get("kind") or "")
                    payload = item.get("payload") if isinstance(item.get("payload"), dict) else {}
                    if kind == "refresh_card":
                        _spawn_bg(_exec_edge_cmd_and_ack(cid, _handle_edge_refresh_card(client, cfg, payload)))
                        last_edge_activity_mono = time.monotonic()
                    elif kind == "sync_pinned_vip" and _CALLOUTS is not None:
                        p_list = payload.get("pinned_vips")
                        if isinstance(p_list, list):
                            _CALLOUTS.set_pinned_vips(p_list)
                        if cid:
                            immediate_ack_ids.append(cid)
                        last_edge_activity_mono = time.monotonic()
                    elif kind == "export_private_csv":
                        # Retired in v8: ACK cleanly without sending broken CSV DM
                        if cid:
                            immediate_ack_ids.append(cid)
                    elif kind in ("message", "callback_query") and payload:
                        updates_batch.append((cid, payload))
                        last_edge_activity_mono = time.monotonic()
                    elif cid:
                        immediate_ack_ids.append(cid)
                if immediate_ack_ids:
                    await _CLOUD_BRIDGE.ack_commands(client, immediate_ack_ids)
                if not updates_batch:
                    idle_s = time.monotonic() - last_edge_activity_mono
                    await asyncio.sleep(5.0 if idle_s >= 60.0 else 1.5)
                    continue
            else:
                resp = await client.get(
                    f"{base_tg}/getUpdates",
                    params={
                        "offset": offset,
                        "timeout": 20,
                        "allowed_updates": '["message","callback_query"]',
                    },
                    timeout=28.0,
                )
                if resp.status_code != 200:
                    if resp.status_code == 409:
                        logger.warning("Telegram getUpdates 409 Conflict (идёт ротация воркера), пауза 5с")
                    await asyncio.sleep(5.0)
                    continue
                data = resp.json()
                updates_batch = [(0, u) for u in (data.get("result") or [])]

            ack_noop_ids: list[int] = []
            for cid, upd in updates_batch:
                if "update_id" in upd:
                    offset = max(offset, int(upd["update_id"]) + 1)
                if upd.get("callback_query"):
                    cb_obj = upd["callback_query"]
                    cb_data = str(cb_obj.get("data") or "")
                    cb_pre_answered = bool(cid) and cb_data.startswith(("pp:", "hld:", "ref:"))
                    cb_coro = handle_callback_query(client, cfg, cb_obj, edge_answered=cb_pre_answered)
                    _spawn_bg(_exec_edge_cmd_and_ack(cid, cb_coro) if cid else cb_coro)
                    continue
                # Пассивная проверка голого адреса 0x... в личке владельца (без slash-команд)
                msg = upd.get("message") or {}
                chat_id = str((msg.get("chat") or {}).get("id") or "")
                from_user_id = str((msg.get("from") or {}).get("id") or "")
                text = str(msg.get("text") or "").strip()
                if text and not text.startswith("/") and from_user_id == cfg.telegram_chat_id and chat_id == cfg.telegram_chat_id:
                    msg_id = int(msg.get("message_id") or 0) or None
                    thread_id_raw = msg.get("message_thread_id")
                    thread_id = int(thread_id_raw) if thread_id_raw else None
                    ca_match = re.search(r"\b(0x[0-9a-fA-F]{40})\b", text)
                    if ca_match:
                        target_ca = ca_match.group(1)
                        lc_coro = run_and_reply_launch_check(
                            client=client,
                            cfg=cfg,
                            chain_id="",
                            token_address=target_ca,
                            reply_to_message_id=msg_id,
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                            manual=True,
                            deep=False,
                        )
                        _spawn_bg(_exec_edge_cmd_and_ack(cid, lc_coro) if cid else lc_coro)
                        continue
                    sol_mint_dm = _extract_dm_solana_mint(text)
                    if sol_mint_dm:
                        sol_coro = run_and_reply_solana_dm_check(
                            client=client,
                            cfg=cfg,
                            mint=sol_mint_dm,
                            reply_to_message_id=msg_id,
                            chat_id=chat_id,
                            message_thread_id=thread_id,
                        )
                        _spawn_bg(_exec_edge_cmd_and_ack(cid, sol_coro) if cid else sol_coro)
                        continue
                if cid:
                    ack_noop_ids.append(cid)
            if ack_noop_ids and _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
                await _CLOUD_BRIDGE.ack_commands(client, ack_noop_ids)

        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.debug("Ошибка в цикле Telegram updates: %s", _redact_secrets(exc))
            await asyncio.sleep(5.0)

async def start_health_server(port: int, stats: BotRuntimeStats) -> asyncio.AbstractServer | None:
    """Лёгкий встроенный HTTP health-check сервер для бесплатных облаков (Koyeb / Render + UptimeRobot)."""
    if port <= 0:
        return None

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await asyncio.wait_for(reader.read(1024), timeout=2.0)
            body = json.dumps(
                {
                    "ok": True,
                    "uptime_sec": int(time.time() - stats.started_at),
                    "cycles": stats.cycles,
                    "alerts_sent": stats.alerts_sent,
                }
            ).encode("utf-8")
            response = (
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: application/json\r\n"
                + f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
                + body
            )
            writer.write(response)
            await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(handle_client, "0.0.0.0", port)
    logger.info("Health-check сервер запущен на порту %d", port)
    return server


async def main() -> None:
    global _FOMO_DIR, _FOMO_RADAR, _FOMO_RADAR_REF, _ALPHA_HUNTER, _TRADER_STATS, _GROUP_UI, _CLOUD_BRIDGE, _MACRO_RADARS, _CALLOUTS, _LAST_TELEMETRY_LOG_MONO, _TELEMETRY_STARTED_AT, _DEDUP_PUSH_URGENT
    _TELEMETRY_STARTED_AT = int(time.time())
    _LAST_TELEMETRY_LOG_MONO = time.monotonic()
    try:
        cfg = Config.from_env()
        cfg.validate()
    except Exception as exc:
        logger.critical("Ошибка конфигурации: %s", exc)
        sys.exit(1)

    stats = BotRuntimeStats()
    _FOMO_DIR = FomoDirectory(cfg.fomo_kols_file)
    _TRADER_STATS = TraderStatsEngine(cfg.trader_stats_file)
    _GROUP_UI = GroupUIConfig(cfg.group_config_file)
    set_emoji_provider(_ui_emoji)
    def _lookup_trader_wallet(handle_raw: str, chain_hint: str) -> tuple[str, str]:
        if _FOMO_DIR is None:
            return "", chain_hint
        prof = _FOMO_DIR.by_handle.get(str(handle_raw or "").strip().lower().lstrip("@"))
        if not isinstance(prof, dict):
            return "", chain_hint
        ch_l = str(chain_hint or "").strip().lower()
        w_sol = str(prof.get("solana") or "").strip()
        w_evm = str(prof.get("evm") or "").strip()
        if ch_l in ("sol", "solana"):
            if w_sol and not w_sol.startswith("0x") and len(w_sol) >= 32:
                return w_sol, "solana"
            if w_evm and w_evm.lower().startswith("0x") and len(w_evm) == 42:
                return w_evm, "base"
        else:
            if w_evm and w_evm.lower().startswith("0x") and len(w_evm) == 42:
                return w_evm, (ch_l if ch_l in ("base", "bsc", "ethereum", "eth", "xlayer", "ink") else "base")
            if w_sol and not w_sol.startswith("0x") and len(w_sol) >= 32:
                return w_sol, "solana"
        return "", chain_hint

    bind_digest_ui_providers(_ui_emoji, _fomo_token_url, _fomo_profile_url, _lookup_trader_wallet)
    _ALPHA_HUNTER = AlphaHunter(cfg.alpha_wallets_file)
    _MACRO_RADARS = MacroRadarsEngine(cfg.macro_radar_state_file)
    _CALLOUTS = CalloutsEngine(pump_api_key=cfg.pump_api_key)
    _CLOUD_BRIDGE = CloudBridge(cfg.cloud_bridge_url, cfg.cloud_bridge_secret) if (cfg.cloud_bridge_url and cfg.cloud_bridge_secret) else None
    fomo_radar = ElysiumFomoRadar(
        _FOMO_DIR,
        min_buy_usd=cfg.min_fomo_buy_usd,
        state_path=cfg.fomo_state_file,
    )
    _FOMO_RADAR = fomo_radar
    _FOMO_RADAR_REF = fomo_radar
    bind_fomo_radar(fomo_radar)

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    active_evm_wss_chains = tuple(c for c in _EVM_ALL_CHAINS if c in cfg.chains)
    sol_ultra_cnt = sum(1 for h in _FOMO_DIR.by_handle if _is_sol_ultra_handle(h))
    logger.info(
        "Старт HEX // ORACLE | Сеть: %s | Elysium RPC: %s | EVM WSS: %s | Интервал: %d сек | AI: %s (primary=%s, fallback=%s) | FOMO: %d EVM / %d SOL (%d ULTRA) | Shadow: %d EVM / %d SOL | Devs: %d",
        ", ".join(sorted(cfg.chains)),
        "ВКЛ" if cfg.enable_elysium_rpc else "ВЫКЛ",
        ("/".join(c.upper() for c in active_evm_wss_chains) or "ВЫКЛ") if (cfg.enable_evm_wss_radar and cfg.enable_fomo_radar) else "ВЫКЛ",
        cfg.poll_interval_seconds,
        "ВКЛ" if cfg.enable_ai_audit else "ВЫКЛ",
        cfg.openai_model,
        cfg.openai_fallback_model,
        len(_FOMO_DIR.by_evm),
        len(_FOMO_DIR.by_solana),
        sol_ultra_cnt,
        len(_ALPHA_HUNTER.shadow_wallets),
        len(_ALPHA_HUNTER.sol_shadow_wallets),
        len(_ALPHA_HUNTER.winner_devs),
    )

    health_server = await start_health_server(cfg.health_port, stats)

    limits = httpx.Limits(max_keepalive_connections=60, max_connections=120)
    async with httpx.AsyncClient(
        limits=limits,
        headers={"Accept": "application/json", "User-Agent": "HexOracle/8.0 (+https://github.com/vampyrials/hex-oracle)"},
    ) as client:
        if _GROUP_UI is not None and _GROUP_UI.group_chat_id:
            if not _GROUP_UI.topics.get("digest"):
                dtid = await _GROUP_UI.ensure_topic(client, cfg.telegram_bot_token, "digest", "PULSE & DIGEST")
                if dtid:
                    try:
                        await _GROUP_UI.sync_to_github(client)
                    except Exception:
                        pass
            if (cfg.chains & _L2_ALPHA_CHAINS) and not _GROUP_UI.topics.get("xlayer_ink"):
                l2_tid_boot = await _GROUP_UI.ensure_topic(
                    client, cfg.telegram_bot_token, "xlayer_ink", _topic_title_for_slot("xlayer_ink")
                )
                if l2_tid_boot:
                    try:
                        await _GROUP_UI.sync_to_github(client)
                    except Exception:
                        pass
            combo_tid_boot = _GROUP_UI.topics.get("combo")
            if combo_tid_boot:
                del_ok = await _GROUP_UI.delete_forum_topic(
                    client, cfg.telegram_bot_token, int(combo_tid_boot)
                )
                if del_ok:
                    _GROUP_UI.topics.pop("combo", None)
                    _GROUP_UI.save()
                    try:
                        await _GROUP_UI.sync_to_github(client)
                    except Exception:
                        pass
        if cfg.enable_macro_radars and _MACRO_RADARS is not None and _GROUP_UI is not None and _GROUP_UI.group_chat_id:
            await _MACRO_RADARS.ensure_topics(client, cfg, _GROUP_UI)
        if _CALLOUTS is not None:
            await _CALLOUTS.bootstrap_from_cloud(client, _CLOUD_BRIDGE, _FOMO_DIR)
            if _GROUP_UI is not None and _GROUP_UI.group_chat_id:
                await _CALLOUTS.ensure_topic(client, cfg, _GROUP_UI)
        if _CLOUD_BRIDGE is not None and _CLOUD_BRIDGE.is_enabled:
            logger.info("☁️ Cloudflare Edge + D1 Bridge активен (%s) — Webhook-очередь включена", _CLOUD_BRIDGE.base_url)
            await _CLOUD_BRIDGE.sync_edge_mutes_into_local(client, fomo_radar, _GROUP_UI, callouts_engine=_CALLOUTS, macro_radars=_MACRO_RADARS, watchdog_state=_WATCHDOG_PERSIST, on_learning_ledger=_merge_learning_ledger, on_apex_seen=_merge_apex_seen, on_pre_chart=_PRE_CHART.merge_state, on_paper_trader=_PAPER_TRADER.merge_state, on_digest_day=_merge_last_digest_day)
            if _MACRO_RADARS is not None:
                _MACRO_RADARS.on_paper_event = lambda ev: _spawn_bg(_handle_macro_paper_event(client, cfg, ev))
            if not _PAPER_TRADER.welcomed and cfg.telegram_chat_id and not str(cfg.telegram_chat_id).startswith("-"):
                _PAPER_TRADER.mark_welcomed()
                _DEDUP_PUSH_URGENT = True
                _spawn_bg(_paper_send_owner_dm(
                    client, cfg,
                    _PAPER_TRADER.format_dashboard_html(),
                    reply_markup=_PAPER_TRADER.build_dashboard_keyboard(),
                    disable_notification=True,
                ))
            if _CALLOUTS is not None and _TRADER_STATS is not None and hasattr(_CALLOUTS, "prune_fade_pinned_vips"):
                evicted_boot = _CALLOUTS.prune_fade_pinned_vips(_TRADER_STATS)
                if evicted_boot:
                    _spawn_bg(_CLOUD_BRIDGE.push_private_sync(client, pinned_vips=sorted(_CALLOUTS.pinned_vips)))
            if _CALLOUTS is not None and _FOMO_DIR is not None and hasattr(_CALLOUTS, "insider_hunter"):
                purged_n = _CALLOUTS.insider_hunter.purge_public_insiders(fomo_dir=_FOMO_DIR, pinned_vips=_CALLOUTS.pinned_vips)
                if purged_n:
                    logger.info("🧹 Purged %d public FOMO traders from PrivateInsiderHunter", purged_n)
                pruned_shadow_keys = {
                    str(pk).lower()
                    for pk, st in (getattr(_ALPHA_HUNTER, "sol_shadow_stats", None) or {}).items()
                    if isinstance(st, dict) and st.get("pruned")
                }
                if hasattr(_CALLOUTS.insider_hunter, "purge_stale_and_legacy_insiders"):
                    hyg = _CALLOUTS.insider_hunter.purge_stale_and_legacy_insiders(pruned_wallets=pruned_shadow_keys)
                    if hyg.get("total_removed", 0) > 0 or hyg.get("hops_removed", 0) > 0:
                        logger.info(
                            "🧹 Insiders hygiene: removed=%d (broken=%d, pruned=%d, legacy=%d, hops=%d)",
                            hyg.get("total_removed", 0),
                            hyg.get("broken_lower", 0),
                            hyg.get("pruned", 0),
                            hyg.get("legacy_noise", 0),
                            hyg.get("hops_removed", 0),
                        )
            restored_tr = _restore_missing_tracked_alerts_from_edge(fomo_radar, _CLOUD_BRIDGE.last_recent_cards)
            if restored_tr:
                logger.info("♻️ Restored %d active tracked_alerts from Edge ledger + alert_cards", restored_tr)
            restored_n = _backfill_learning_ledger_from_tracked(fomo_radar)
            if restored_n:
                logger.info("📚 Learning ledger backfill from tracked_alerts: %d", restored_n)
            reconciled_n = _reconcile_learning_ledger_outcomes()
            if reconciled_n:
                logger.info("🧹 Reconciled %d stale learning_ledger outcomes", reconciled_n)
                _DEDUP_PUSH_URGENT = True
            _spawn_bg(
                _CLOUD_BRIDGE.push_sync(
                    client,
                    **build_full_sync_payload(
                        fomo_radar=fomo_radar,
                        trader_stats=_TRADER_STATS,
                        alpha_hunter=_ALPHA_HUNTER,
                        fomo_dir=_FOMO_DIR,
                        group_ui=_GROUP_UI,
                        stats=stats,
                        vip_set=VIP_FOMO_TRADERS,
                        muted_set=MUTED_SOLO_TRADERS,
                    ),
                )
            )
            # Warm EDGE_KV hot keys on boot so Daily Report / LIVE TRADERS / Dossier switch in <150ms even during D1 quota limits.
            warm_kv: dict[str, Any] = {}
            pinned_dig_id = int(getattr(_GROUP_UI, "last_digest_pin_msg_id", 0) or 0)
            boot_snap = (
                (fomo_radar.get_digest_snapshot(pinned_dig_id) if (pinned_dig_id and hasattr(fomo_radar, "get_digest_snapshot")) else None)
                or fomo_radar.last_digest_snapshot
            )
            if isinstance(boot_snap, dict) and boot_snap:
                b_date = str(boot_snap.get("date_str") or "")
                b_tabs = {
                    "coins": format_digest_tab_caption("coins", boot_snap, _ALPHA_HUNTER),
                    "traders": format_digest_tab_caption("traders", boot_snap, _ALPHA_HUNTER),
                    "macro": format_digest_tab_caption("macro", boot_snap, _ALPHA_HUNTER),
                }
                warm_kv["digest_latest"] = {
                    "date_str": b_date,
                    "msg_ids": [pinned_dig_id] if pinned_dig_id else [],
                    "tabs": b_tabs,
                }
                if pinned_dig_id:
                    warm_kv[f"digest_msg:{pinned_dig_id}"] = {"date_str": b_date, "tabs": b_tabs}
            if warm_kv:
                _spawn_bg(_CLOUD_BRIDGE.push_sync(client, kv=warm_kv))
            if _CALLOUTS is not None:
                try:
                    _, boot_board_tabs = _CALLOUTS.build_board_views(_FOMO_DIR, _TRADER_STATS, _ALPHA_HUNTER)
                    _dossiers_boot = dict(list(_CALLOUTS._dossiers_cache.items())[:120])
                    _spawn_bg(
                        _CLOUD_BRIDGE.push_private_sync(
                            client,
                            live_traders_board={
                                "msg_id": int(getattr(_GROUP_UI, "live_traders_msg_id", 0) or 0),
                                "tabs": boot_board_tabs,
                                "updated_at": int(time.time()),
                            },
                            trader_dossiers=_dossiers_boot if _dossiers_boot else None,
                            pinned_vips=sorted(_CALLOUTS.pinned_vips),
                        )
                    )
                except Exception as exc:
                    logger.debug("Warm EDGE_KV board/dossiers error: %s", _redact_secrets(exc))
        else:
            restored_n = _backfill_learning_ledger_from_tracked(fomo_radar)
            if restored_n:
                logger.info("📚 Learning ledger backfill from tracked_alerts: %d", restored_n)
        def _get_evm_wallets_map(cap: int = 600) -> dict[str, str]:
            """v10 EVM watchlist (capped at 600, 2×300 WSS chunks): real active EVM traders prioritized ahead of generic SOL PnL."""
            out: dict[str, str] = {}
            pinned_evm = {str(x).strip().lower().lstrip("@") for x in (getattr(_CALLOUTS, "pinned_vips", None) or set())}

            def _is_blocked_evm_h(handle_s: str) -> bool:
                hl = handle_s.strip().lower().lstrip("@")
                if not hl or is_blocked_kol_handle(hl):
                    return True
                if _GROUP_UI is not None and _GROUP_UI.is_trader_muted(hl):
                    return True
                if _CALLOUTS is not None and hasattr(_CALLOUTS, "is_auto_kicked") and _CALLOUTS.is_auto_kicked(hl):
                    return True
                if _TRADER_STATS is not None and hasattr(_TRADER_STATS, "is_cross_chain_fade") and _TRADER_STATS.is_cross_chain_fade(hl):
                    return True
                return False

            # 1) Pinned VIPs (non-muted/non-fade)
            if _FOMO_DIR is not None:
                for h_vip in sorted(pinned_evm):
                    if len(out) >= cap:
                        return out
                    if _is_blocked_evm_h(h_vip):
                        continue
                    prof = (_FOMO_DIR.by_handle or {}).get(h_vip)
                    w_addr = str((prof or {}).get("evm") or "").strip().lower()
                    disp = str((prof or {}).get("handle") or h_vip).strip().lstrip("@")
                    if w_addr.startswith("0x") and len(w_addr) == 42 and disp:
                        out[w_addr] = disp

            # 2) Proven traders across EVM
            if _TRADER_STATS is not None and _FOMO_DIR is not None and len(out) < cap:
                for w_addr, prof in (_FOMO_DIR.by_evm or {}).items():
                    if len(out) >= cap:
                        return out
                    if not isinstance(prof, dict):
                        continue
                    h = str(prof.get("handle") or "").strip().lstrip("@")
                    wl = str(w_addr or "").strip().lower()
                    if not (wl.startswith("0x") and len(wl) == 42) or wl in out or _is_blocked_evm_h(h):
                        continue
                    if any(_TRADER_STATS.get_edge_tier(h, chain_id=ch_e) == "proven" for ch_e in _EVM_ALL_CHAINS):
                        out[wl] = h

            # 2.5) Live FOMO v2 leaderboard EVM wallets (precedes static fomo_kols.json so active Base/BSC traders always fit in 600 slots)
            if _FOMO_DIR is not None and len(out) < cap:
                live_evm_rows: list[tuple[tuple[float, int], str, str]] = []
                for w_addr, prof in (_FOMO_DIR.by_evm or {}).items():
                    if not isinstance(prof, dict):
                        continue
                    live_rk = int(prof.get("fomo_live_rank") or 0)
                    if prof.get("external_source") != "fomo_live" and live_rk <= 0:
                        continue
                    wl = str(w_addr or "").strip().lower()
                    h = str(prof.get("handle") or "").strip().lstrip("@")
                    if not (wl.startswith("0x") and len(wl) == 42) or wl in out or is_blocked_kol_wallet(wl) or _is_blocked_evm_h(h):
                        continue
                    pnl_s = max(0.0, float(prof.get("pnl_7d") or 0.0)) + max(0.0, float(prof.get("pnl_24h") or 0.0))
                    live_evm_rows.append(((pnl_s, -live_rk if live_rk > 0 else -9999), wl, h))
                live_evm_rows.sort(reverse=True)
                for _rk, wl, h in live_evm_rows:
                    if len(out) >= cap:
                        return out
                    if wl not in out:
                        out[wl] = h

            # 3) Active non-fade EVM traders from evm_chain_traders (total_calls>=1, rug_rate<=0.30), sorted by (wins_2x, -rugs, total_calls)
            if _TRADER_STATS is not None and _FOMO_DIR is not None and len(out) < cap:
                evm_seen_h: set[str] = set()
                for ch_m in (getattr(_TRADER_STATS, "evm_chain_traders", None) or {}).values():
                    if isinstance(ch_m, dict):
                        evm_seen_h.update(ch_m.keys())
                active_evm_rows: list[tuple[tuple[int, int, int], str, str]] = []
                for h_low_e in evm_seen_h:
                    if _is_blocked_evm_h(h_low_e):
                        continue
                    n_e = 0
                    w2_e = 0
                    rg_e = 0
                    for ch_k in _EVM_ALL_CHAINS:
                        rec_c = ((getattr(_TRADER_STATS, "evm_chain_traders", None) or {}).get(ch_k) or {}).get(h_low_e)
                        if isinstance(rec_c, dict):
                            n_e += int(rec_c.get("total_calls") or 0)
                            w2_e += int(rec_c.get("wins_2x") or 0)
                            rg_e += int(rec_c.get("rugs") or 0)
                    if n_e < 1 or (rg_e / max(1, n_e)) > 0.30:
                        continue
                    prof_e = (_FOMO_DIR.by_handle or {}).get(h_low_e)
                    wl_e = str((prof_e or {}).get("evm") or "").strip().lower()
                    disp_e = str((prof_e or {}).get("handle") or h_low_e).strip().lstrip("@")
                    if wl_e.startswith("0x") and len(wl_e) == 42 and disp_e:
                        active_evm_rows.append(((w2_e, -rg_e, n_e), wl_e, disp_e))
                active_evm_rows.sort(reverse=True)
                for _rk, wl_e, disp_e in active_evm_rows:
                    if len(out) >= cap:
                        return out
                    if wl_e not in out:
                        out[wl_e] = disp_e

            # 4) Promoted / shadow EVM insiders (L2 first, then active EVM chains ahead of legacy chain=None)
            if _ALPHA_HUNTER is not None and len(out) < cap:
                def _sw_sort_key(kv: tuple[str, Any]) -> int:
                    ch_sw = str((kv[1] or {}).get("chain") or "").lower()
                    if ch_sw in _L2_ALPHA_CHAINS:
                        return 0
                    if ch_sw in _EVM_ALL_CHAINS:
                        return 1
                    return 2

                shadow_items = sorted(
                    (_ALPHA_HUNTER.shadow_wallets or {}).items(),
                    key=_sw_sort_key,
                )
                for w_addr, _sw_meta in shadow_items:
                    if len(out) >= cap:
                        return out
                    wl = str(w_addr or "").strip().lower()
                    if wl.startswith("0x") and len(wl) == 42 and wl not in out:
                        if _ALPHA_HUNTER.is_shadow_pruned(wl) or _is_d1_insider_pruned(wl):
                            continue
                        out[wl] = f"Insider_{wl[2:6]}"
            evm_ws_ih = getattr(_CALLOUTS, "insider_hunter", None) if _CALLOUTS is not None else None
            if evm_ws_ih is not None and hasattr(evm_ws_ih, "get_promoted_wallets") and len(out) < cap:
                for w_addr, meta in (evm_ws_ih.get_promoted_wallets("evm") or {}).items():
                    if len(out) >= cap:
                        return out
                    wl = str(w_addr or "").strip().lower()
                    if wl.startswith("0x") and len(wl) == 42 and wl not in out:
                        if (_ALPHA_HUNTER is not None and _ALPHA_HUNTER.is_shadow_pruned(wl)) or _is_d1_insider_pruned(wl):
                            continue
                        vref = str((meta or {}).get("matched_vip") or "").strip()
                        out[wl] = f"Alt_{vref}" if (meta or {}).get("is_confirmed_alt") and vref else f"Insider_{wl[2:6]}"

            # 4.5) Fresh non-pruned EVM evm_early_candidates (<=80 slots, L2 first, 2+ confluence / pre_chart ONLY)
            if _ALPHA_HUNTER is not None and len(out) < cap:
                def _cand_sort_key(kv: tuple[str, Any]) -> tuple[int, float, int]:
                    meta_c = kv[1] or {}
                    ch_c = str(meta_c.get("chain") or "").lower()
                    wins_c = [w for w in (meta_c.get("wins") or []) if isinstance(w, dict)]
                    max_ts = max((float(w.get("ts") or 0.0) for w in wins_c), default=float(meta_c.get("updated_at") or 0.0))
                    is_l2_rank = 1 if ch_c in _L2_ALPHA_CHAINS else 0
                    return (is_l2_rank, max_ts, len(wins_c))

                cand_items = sorted(
                    (getattr(_ALPHA_HUNTER, "evm_early_candidates", None) or {}).items(),
                    key=_cand_sort_key,
                    reverse=True,
                )
                added_cands = 0
                for w_addr, _cw_meta in cand_items:
                    if len(out) >= cap or added_cands >= 80:
                        break
                    wl = str(w_addr or "").strip().lower()
                    if wl.startswith("0x") and len(wl) == 42 and wl not in out:
                        if _ALPHA_HUNTER.is_shadow_pruned(wl) or _is_d1_insider_pruned(wl):
                            continue
                        out[wl] = f"Cand_{wl[2:6]}"
                        added_cands += 1

            # 5) Remaining fomo_verified positive-PnL wallets (allows balance_usd=None!)
            if _FOMO_DIR is not None and len(out) < cap:
                evm_cands = sorted(
                    (
                        (str(w_addr).strip().lower(), prof)
                        for w_addr, prof in (_FOMO_DIR.by_evm or {}).items()
                        if isinstance(prof, dict)
                        and bool(prof.get("fomo_verified"))
                        and (float(prof.get("pnl_7d") or 0.0) > 0.0 or float(prof.get("pnl_30d") or 0.0) > 0.0)
                        and (prof.get("balance_usd") is None or float(prof.get("balance_usd") or 0.0) >= 5_000.0)
                    ),
                    key=lambda kv: (
                        max(0.0, float(kv[1].get("pnl_7d") or 0.0)) + max(0.0, float(kv[1].get("pnl_30d") or 0.0)),
                        float(kv[1].get("balance_usd") or 0.0),
                    ),
                    reverse=True,
                )
                for wl, prof in evm_cands:
                    if len(out) >= cap:
                        break
                    if not (wl.startswith("0x") and len(wl) == 42) or wl in out or is_blocked_kol_wallet(wl):
                        continue
                    h = str(prof.get("handle") or "").strip().lstrip("@")
                    if _is_blocked_evm_h(h):
                        continue
                    out[wl] = h
            return out

        def _is_evm_sell_tracked(token_addr: str) -> bool:
            ca_l = str(token_addr or "").lower()
            if ca_l in fomo_radar.tracked_alerts or ca_l in fomo_radar.token_buyers:
                return True
            if _CALLOUTS is not None:
                for ch_k in _EVM_ALL_CHAINS:
                    if (ch_k, ca_l) in _CALLOUTS.active_callouts or (ch_k, ca_l) in _CALLOUTS.recent_buys:
                        return True
            return False

        async def _fetch_evm_price_and_symbol(chain_id: str, token_addr: str) -> tuple[float, str]:
            tdata = await fetch_dex_token_cached(client, token_addr, ttl_sec=12.0, timeout=8.0, max_retries=1, chain=chain_id)
            pairs = (tdata or {}).get("pairs") if isinstance(tdata, dict) else None
            if not isinstance(pairs, list) or not pairs:
                return 0.0, ""
            bp = select_best_pair(pairs, chain_id, token_addr)
            if not bp:
                return 0.0, ""
            price = float(bp.get("priceUsd") or 0.0)
            sym = str((bp.get("baseToken") or {}).get("symbol") or "").strip()
            return price, sym

        async def _handle_evm_wss_event(ev: dict[str, Any]) -> None:
            if stats.paused or not cfg.enable_fomo_radar:
                return
            event_id = str(ev.get("event_id") or "")
            if event_id and not fomo_radar.mark_ws_event_seen(event_id):
                return
            _bump_telemetry("evm_wss_ev", f"{str(ev.get('chain') or '').lower()}:{str(ev.get('alert_type') or '').lower()}")
            await _handle_multichain_evm_ws_event(client, cfg, fomo_radar, stats, ev)
            if _CALLOUTS is not None:
                _spawn_bg(_dispatch_callout_ws_event(client, cfg, fomo_radar, ev))

        tg_task = asyncio.create_task(
            telegram_commands_loop(client, cfg, stats, stop_event)
        )
        evm_wss_tasks = (
            run_evm_multichain_wss_loops(
                client=client,
                get_wallets=_get_evm_wallets_map,
                is_sell_tracked=_is_evm_sell_tracked,
                fetch_token_price=_fetch_evm_price_and_symbol,
                stop_event=stop_event,
                on_event=_handle_evm_wss_event,
                on_health=_update_stream_health,
                chains=active_evm_wss_chains,
                on_raw_log=lambda ch, side: _bump_telemetry("evm_wss_raw", f"{ch}:{side}"),
                on_drop=lambda ch, reason: _bump_telemetry("evm_wss_drop", f"{ch}:{reason}"),
            )
            if (cfg.enable_evm_wss_radar and cfg.enable_fomo_radar)
            else []
        )
        pump_ws_task = asyncio.create_task(
            run_pumpportal_ws_loop(
                stop_event,
                lambda ev: _handle_pumpportal_migration(client, cfg, fomo_radar, stats, ev),
            )
        )
        def _get_tracked_sol_exit_targets() -> tuple[set[str], set[str]]:
            tr_mints: set[str] = set()
            tr_wallets: set[str] = set()
            now_t = time.time()
            for ca_k, rec in (fomo_radar.tracked_alerts or {}).items():
                if not isinstance(rec, dict) or str(rec.get("chain") or "").lower() != "solana":
                    continue
                if not rec.get("targets"):
                    continue
                raw_ca = str(rec.get("raw_address") or ca_k or "").strip()
                if not raw_ca or fomo_radar.is_token_muted(raw_ca):
                    continue
                al_ts = float(rec.get("alerted_at_ts") or 0.0)
                if al_ts > 0.0 and (now_t - al_ts) > 7 * 86400.0:
                    continue
                tr_mints.add(raw_ca.lower())
                for wk in (rec.get("buyers_wallets") or {}).keys():
                    if wk:
                        tr_wallets.add(str(wk).strip().lower())
            return (tr_mints, tr_wallets)

        try:
            await _sync_social_trading_rosters(client, cfg, force=True)
        except Exception as exc:
            logger.debug("Initial social-trading roster sync error: %s", _redact_secrets(exc))

        sol_shadow_ws_task = (
            asyncio.create_task(
                run_solana_shadow_ws_loop(
                    client,
                    cfg.helius_api_key,
                    stop_event,
                    _get_watched_sol_wallets,
                    lambda ev: _handle_solana_shadow_ws_buy(client, cfg, fomo_radar, stats, ev),
                    max_wallets=320,
                    on_sell=lambda ev: _handle_solana_shadow_ws_sell(client, cfg, fomo_radar, stats, ev),
                    on_dev_launch=None,
                    on_funding_hop=_handle_solana_funding_hop,
                    on_health=_update_stream_health,
                    on_raw_log=lambda kind: _bump_telemetry("helius_ws", f"raw_{kind}"),
                    get_tracked_sol_exit_targets=_get_tracked_sol_exit_targets,
                )
            )
            if cfg.helius_api_key
            else None
        )
        maint_task = asyncio.create_task(
            _maintenance_loop(client, cfg, stats, fomo_radar, stop_event)
        )
        macro_task = asyncio.create_task(
            _macro_radars_loop(client, cfg, stats, stop_event)
        )

        try:
            while not stop_event.is_set():
                # Поддержка плановой ротации для бесплатного 24/7 воркера GitHub Actions
                if cfg.max_runtime_minutes > 0:
                    elapsed_min = (time.time() - stats.started_at) / 60.0
                    if elapsed_min >= cfg.max_runtime_minutes:
                        logger.info(
                            "Достигнут плановый лимит сессии (%.1f мин). Сохраняем базу для бесшовного перезапуска...",
                            elapsed_min,
                        )
                        break

                cycle_start = time.monotonic()
                try:
                    await poll_once(client, cfg, stats, fomo_radar)
                except Exception as exc:
                    logger.exception("Непредвиденная ошибка в цикле опроса: %s", _redact_secrets(exc))

                elapsed = time.monotonic() - cycle_start
                target_poll_s = max(15.0, float(cfg.poll_interval_seconds))
                sleep_for = max(1.0, target_poll_s - elapsed)
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=sleep_for)
                except asyncio.TimeoutError:
                    pass
        finally:
            stop_event.set()
            try:
                fomo_radar.save_state(force=True)
                if _TRADER_STATS is not None:
                    _TRADER_STATS.save(force=True)
                if _ALPHA_HUNTER is not None:
                    _ALPHA_HUNTER.save()
                if _MACRO_RADARS is not None:
                    _MACRO_RADARS.save(force=True)
            except Exception:
                pass
            try:
                await _persist_dedup_state_now(client, fomo_radar)
            except Exception:
                pass
            tg_task.cancel()
            for ew_task in evm_wss_tasks:
                ew_task.cancel()
            pump_ws_task.cancel()
            if sol_shadow_ws_task is not None:
                sol_shadow_ws_task.cancel()
            maint_task.cancel()
            macro_task.cancel()
            pending_bg = list(_BACKGROUND_TASKS)
            for t in pending_bg:
                t.cancel()
            await asyncio.gather(
                tg_task,
                *evm_wss_tasks,
                pump_ws_task,
                *( [sol_shadow_ws_task] if sol_shadow_ws_task is not None else [] ),
                maint_task,
                macro_task,
                *pending_bg,
                return_exceptions=True,
            )
            if health_server:
                health_server.close()
                await health_server.wait_closed()

    logger.info("Скринер корректно остановлен.")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
