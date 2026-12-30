from __future__ import annotations

import asyncio
import csv
import html
import io
import json
import logging
import math
import os
import re
import statistics
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx

from chart_renderer import (
    _fmt_compact_usd,
    render_callout_quote_card,
    render_live_traders_table,
)
from formatting_ui import (
    _extract_pair_age_min,
    _trim_caption_html,
    apply_jupiter_price_overlay,
    build_metrics_blockquote,
    cap_header_tags,
    confirm_peak_mcap_tick,
    crossed_x_milestones,
    detect_onchain_catalyst,
    evaluate_conviction_entry_badge,
    evaluate_fading_peak_signal,
    evaluate_lp_drain_signal,
    evaluate_revival_signal,
    evaluate_weak_5m_signal,
    extract_buys_sells,
    extract_links,
    extract_risk_flags,
    format_buyer_links_html,
    format_conviction_entry_line,
    format_fading_peak_reply,
    format_fomo_token_url,
    format_gmgn_token_url,
    format_lp_drain_reply,
    format_revival_reply,
    format_socials_inline,
    format_thesis_quote_block,
    format_weak_5m_reply,
    is_one_sided_dex_pair,
    is_sane_mcap_for_liq,
    resolve_trader_links,
    patch_metrics_blockquote_live,
    select_best_pair,
)

from web_intel import (
    fetch_jupiter_v3_prices,
    get_cached_live_pair,
    put_cached_live_pair,
    verify_twitter_url,
)

logger = logging.getLogger("hex-oracle")

_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]+")
_KEY_QS_RE = re.compile(r"([?&](?:key|api_key|api-key|apikey|token)=)[^&\s'\"]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)
_CALLOUT_SHILL_SPAM_RE = re.compile(
    r"(?:^(?:gm|gn|lfg|send it|aping|aped|wagmi|bullish|moon|huge|early|bought|in|we are so back|dont fade|don'?t fade|lets go|let'?s go|keep building|stay patient|generational|free money|easy \d+x|next \d+x|cook(?:ing)?|chad|banger|based)[\s!?.]*$|\bcan we see \d+(?:\.\d+)?[kmb]?\b|\bhappy (?:sunday|monday|tuesday|wednesday|thursday|friday|saturday|weekend)\b|#happy(?:sunday|monday|tuesday|wednesday|thursday|friday|saturday)\b|#keepbuilding\b|#gm\b)",
    re.IGNORECASE,
)


def _redact_err(exc: Any, secret: str = "") -> str:
    s = _BOT_TOKEN_RE.sub("bot<REDACTED>", str(exc or ""))
    s = _KEY_QS_RE.sub(r"\1<REDACTED>", s)
    s = _BEARER_RE.sub(r"\1<REDACTED>", s)
    if secret and len(secret) >= 6:
        s = s.replace(secret, "<REDACTED>")
    for env_k in ("TELEGRAM_BOT_TOKEN", "PUMP_API_KEY", "HELIUS_API_KEY", "CLOUD_BRIDGE_SECRET", "PUBLICNODE_TOKEN", "OPENAI_API_KEY", "GH_PAT", "GITHUB_TOKEN"):
        val = os.getenv(env_k, "").strip()
        if len(val) >= 8 and val in s:
            s = s.replace(val, "<REDACTED>")
    return s


def _is_low_effort_callout_thesis(text: str, is_vip: bool = False) -> bool:
    raw = str(text or "").strip()
    if not raw:
        return True
    if "x.com/i/chat/group_join" in raw.lower() or "twitter.com/i/chat/group_join" in raw.lower():
        return True
    cleaned = re.sub(r"https?://\S+", "", raw)
    cleaned = re.sub(r"\$[A-Za-z0-9_.\-]{1,20}", "", cleaned)
    cleaned = re.sub(r"#[A-Za-z0-9_]+", "", cleaned)
    cleaned_alpha = re.sub(r"[^\w\sа-яА-ЯёЁ]", " ", cleaned)
    cleaned_alpha = re.sub(r"\s+", " ", cleaned_alpha).strip()
    min_len = 12 if is_vip else 22
    if len(cleaned_alpha) < min_len:
        return True
    if _CALLOUT_SHILL_SPAM_RE.search(raw if not is_vip else cleaned_alpha):
        if not is_vip or len(cleaned_alpha) < 40:
            return True
    return False

CALLOUTS_TOPIC_SLOT = "callouts"
CALLOUTS_TOPIC_TITLE = "CALLOUTS"

CHAIN_BADGES: dict[str, str] = {
    "elysium": "ELY",
    "solana": "SOL",
    "base": "BASE",
    "ethereum": "ETH",
    "bsc": "BSC",
    "xlayer": "XLAYER",
    "x-layer": "XLAYER",
    "ink": "INK",
}

GMGN_CHAIN_SLUGS: dict[str, str] = {
    "elysium": "hyperevm",
    "solana": "sol",
    "base": "base",
    "ethereum": "eth",
    "bsc": "bsc",
    "xlayer": "xlayer",
    "x-layer": "xlayer",
    "ink": "ink",
}

DEX_EXPLORER_TX: dict[str, str] = {
    "elysium": "https://elysium.kinetiq.xyz/tx/{tx}",
    "solana": "https://solscan.io/tx/{tx}",
    "base": "https://basescan.org/tx/{tx}",
    "ethereum": "https://etherscan.io/tx/{tx}",
    "bsc": "https://bscscan.com/tx/{tx}",
    "xlayer": "https://www.oklink.com/xlayer/tx/{tx}",
    "x-layer": "https://www.oklink.com/xlayer/tx/{tx}",
    "ink": "https://explorer.inkonchain.com/tx/{tx}",
}

SEED_PINNED_VIPS_FALLBACK: tuple[str, ...] = (
    "unipcs",
    "thedazzlenovak",
    "inyourwalls",
    "notarandomuser",
    "technologically",
    "bystevenr",
    "trenches_eth",
    "dumbcrayoneater",
    "surveillor",
    "brrrgrrrz",
)


def _norm_handle(h: Any) -> str:
    return str(h or "").strip().lstrip("@").lower()


def _norm_ca(ca: Any) -> str:
    s = str(ca or "").strip()
    return s.lower() if s.startswith(("0x", "0X")) else s


def _fmt_usd(val: float) -> str:
    return _fmt_compact_usd(float(val or 0.0))


_PLACEHOLDER_SYMBOLS: frozenset[str] = frozenset({"", "TOKEN", "UNKNOWN", "N/A", "NULL", "NONE"})


def _resolve_symbol(
    incoming: Any = "",
    active_rec: dict[str, Any] | None = None,
    pair: dict[str, Any] | None = None,
) -> str:
    pair_sym = (pair.get("baseToken") or {}).get("symbol") if isinstance(pair, dict) else ""
    active_sym = (active_rec or {}).get("symbol") if isinstance(active_rec, dict) else ""
    for raw in (pair_sym, incoming, active_sym):
        cand = str(raw or "").strip().lstrip("$")
        if cand and cand.upper() not in _PLACEHOLDER_SYMBOLS:
            return cand
    return ""


def _sanitize_buy_usd(usd_val: Any, *, mcap_val: float = 0.0, liq_usd: float = 0.0) -> float:
    try:
        v = float(usd_val or 0.0)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(v) or v <= 0.0:
        return 0.0
    if v > 500_000.0:
        return 0.0
    if liq_usd > 0.0 and v > max(25_000.0, liq_usd * 0.80):
        return 0.0
    if mcap_val > 0.0 and v > max(25_000.0, mcap_val * 0.25):
        return 0.0
    return v


def _sanitize_buyers_usd_map(
    raw_map: Any,
    *,
    mcap_val: float = 0.0,
    liq_usd: float = 0.0,
) -> dict[str, float]:
    if not isinstance(raw_map, dict):
        return {}
    out: dict[str, float] = {}
    for bh, bu in raw_map.items():
        clean_v = _sanitize_buy_usd(bu, mcap_val=mcap_val, liq_usd=liq_usd)
        if clean_v > 0.0:
            out[str(bh)] = clean_v
            if len(out) >= 25:
                break
    return out


def _chain_short_url_tx(chain: str, tx_hash: str, ca: str) -> str:
    ch = str(chain or "").lower()
    if tx_hash:
        tpl = DEX_EXPLORER_TX.get(ch)
        if tpl:
            return tpl.format(tx=tx_hash)
    if ch == "solana":
        return f"https://solscan.io/token/{ca}"
    if ch == "base":
        return f"https://basescan.org/token/{ca}"
    if ch == "ethereum":
        return f"https://etherscan.io/token/{ca}"
    if ch == "bsc":
        return f"https://bscscan.com/token/{ca}"
    if ch in ("xlayer", "x-layer"):
        return f"https://www.oklink.com/xlayer/token/{ca}"
    if ch == "ink":
        return f"https://explorer.inkonchain.com/token/{ca}"
    return f"https://elysium.kinetiq.xyz/token/{ca}"


def _gmgn_url(chain: str, ca: str) -> str:
    slug = GMGN_CHAIN_SLUGS.get(str(chain or "").lower(), "sol")
    return f"https://gmgn.ai/{slug}/token/{ca}"


def _dex_url(chain: str, ca: str) -> str:
    ch = str(chain or "").lower()
    if ch in ("xlayer", "x-layer"):
        return f"https://www.geckoterminal.com/x-layer/tokens/{ca}"
    return f"https://dexscreener.com/{ch}/{ca}"


def _normalize_board_tab(tab: str) -> str:
    t = str(tab or "").strip().lower()
    if t == "flippers":
        return "fade"
    if t == "pump":
        return "top"
    if t in ("top", "vip", "fade"):
        return t
    return "top"


def _is_synthetic_handle(h_low: str) -> bool:
    h = str(h_low or "").strip().lower().lstrip("@")
    if not h:
        return True
    if h.startswith(("_", "0x", "sol:", "cand_", "insider_", "alt_", "shadow ")):
        return True
    return h in {"unknown", "none", "null", "trader"}


def _lookup_fomo_profile(handle: str, fomo_dir: Any = None, wallet: str = "") -> dict[str, Any]:
    if fomo_dir is None:
        return {}
    h_low = str(handle or "").strip().lower().lstrip("@")
    if h_low:
        prof = (getattr(fomo_dir, "by_handle", None) or {}).get(h_low)
        if isinstance(prof, dict):
            return prof
    w = str(wallet or "").strip()
    if w and hasattr(fomo_dir, "lookup_wallet"):
        try:
            prof_w = fomo_dir.lookup_wallet(w)
            if isinstance(prof_w, dict):
                return prof_w
        except Exception:
            pass
    return {}


def _profile_url(handle: str, fomo_dir: Any = None, wallet: str = "", chain: str = "") -> str:
    """Zero fabricated FOMO or guessed X links. Uses smart chain/role router when verified wallet exists."""
    ch_l = str(chain or "").strip().lower()
    w = _resolve_buyer_wallet(handle, fomo_dir=fomo_dir, wallet=wallet, chain=chain)
    prof = _lookup_fomo_profile(handle, fomo_dir=fomo_dir, wallet=w)
    x_url = str(prof.get("x_url") or "")
    ext_src = str(prof.get("external_source") or "")
    if w:
        primary_u, _sec = resolve_trader_links(
            ch_l, w, handle=handle, verified_x_url=x_url, source=ext_src
        )
        if primary_u:
            return primary_u
    # Cross-chain fallback from fomo_dir so EVM-only traders in LIVE TRADERS never lose their profile link
    if prof:
        w_sol = str(prof.get("solana") or "").strip()
        w_evm = str(prof.get("evm") or "").strip()
        if w_sol and not w_sol.startswith("0x") and len(w_sol) >= 32:
            p_u, _s = resolve_trader_links(
                "solana", w_sol, handle=handle, verified_x_url=x_url, source=ext_src
            )
            if p_u:
                return p_u
        if w_evm and w_evm.lower().startswith("0x") and len(w_evm) == 42:
            p_u, _s = resolve_trader_links(
                "base", w_evm, handle=handle, verified_x_url=x_url, source=ext_src
            )
            if p_u:
                return p_u
    return ""


def _resolve_buyer_wallet(handle: str, fomo_dir: Any = None, wallet: str = "", chain: str = "") -> str:
    w = str(wallet or "").strip()
    if w:
        return w
    h_low = str(handle or "").strip().lower().lstrip("@")
    if h_low and fomo_dir is not None:
        prof = getattr(fomo_dir, "by_handle", {}).get(h_low)
        if isinstance(prof, dict):
            ch_l = str(chain or "").lower()
            return str(prof.get("solana" if ch_l == "solana" else "evm") or "").strip()
    return ""


def _buyer_links_html(
    handle: str,
    *,
    fomo_dir: Any = None,
    wallet: str = "",
    chain: str = "",
    bold_handle: bool = True,
    include_wallet_links: bool = True,
    role: str = "",
    token_ca: str = "",
) -> str:
    w = _resolve_buyer_wallet(handle, fomo_dir=fomo_dir, wallet=wallet, chain=chain)
    prof = _lookup_fomo_profile(handle, fomo_dir=fomo_dir, wallet=w)
    return format_buyer_links_html(
        handle,
        profile_url="",
        chain=chain,
        wallet=w,
        bold_handle=bold_handle,
        include_wallet_links=include_wallet_links,
        verified_x_url=str(prof.get("x_url") or ""),
        source=str(prof.get("external_source") or ""),
        role=role,
        token_ca=token_ca,
    )


def _is_pump_token(ca: str, pair: dict[str, Any] | None = None, is_migration: bool = False) -> bool:
    if is_migration:
        return True
    s = str(ca or "").strip()
    if s.endswith("pump"):
        return True
    if isinstance(pair, dict):
        dex_id = str(pair.get("dexId") or "").lower()
        if "pump" in dex_id:
            return True
    return False


class PumpOfficialProvider:
    """
    Адаптер для нативных коллаутов pump.fun:
    - Если задан PUMP_API_KEY (pf_live_...), обращается к официальному https://api.pump.fun/v1.
    - При отсутствии ключа ($0 режим) выполняет максимум 1 аккуратную read-only проверку
      публичных метаданных в 24ч (без обхода авторизации и антибот-защит).
      При 401/403/429/ошибке отключает пробы на 24ч и работает чисто на $0 ончейн-стеке.
    """

    OFFICIAL_BASE = "https://api.pump.fun/v1"
    PUBLIC_COIN_URL = "https://frontend-api-v3.pump.fun/coins/{mint}"

    def __init__(self, api_key: str = "") -> None:
        self.api_key = str(api_key or "").strip()
        self.public_probe_blocked_until: float = 0.0
        self.last_public_probe_ts: float = 0.0

    @property
    def has_official_key(self) -> bool:
        return bool(self.api_key)

    async def probe_public_coin(self, client: httpx.AsyncClient, mint: str) -> dict[str, Any] | None:
        clean_m = str(mint or "").strip()
        if not clean_m or clean_m.startswith("0x"):
            return None
        now = time.time()
        if self.has_official_key:
            try:
                r = await client.get(
                    f"{self.OFFICIAL_BASE}/coins/{clean_m}",
                    headers={"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"},
                    timeout=5.0,
                )
                if r.status_code == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else None
            except Exception as exc:
                logger.debug("PumpOfficialProvider official error: %s", _redact_err(exc, self.api_key))
            return None

        # Polite single read-only check per 24h on public endpoint (no bypass)
        if now < self.public_probe_blocked_until:
            return None
        if self.last_public_probe_ts > 0.0 and (now - self.last_public_probe_ts) < 86400.0:
            return None
        self.last_public_probe_ts = now
        try:
            r = await client.get(
                self.PUBLIC_COIN_URL.format(mint=clean_m),
                headers={"Accept": "application/json", "User-Agent": "hex-oracle-bot/1.0"},
                timeout=5.0,
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("mint"):
                    return data
            self.public_probe_blocked_until = now + 86400.0
            logger.info("Pump.fun public read-only probe HTTP %d — working on $0 on-chain stack for 24h", r.status_code)
        except Exception:
            self.public_probe_blocked_until = now + 86400.0
        return None

    @staticmethod
    def build_onchain_auto_thesis(
        *,
        symbol: str,
        chain: str,
        buy_usd: float,
        liq_usd: float,
        mcap_usd: float,
        co_buyers_cnt: int = 1,
        is_pump: bool = False,
        is_migration: bool = False,
        avg_mult: float = 0.0,
        calls_count: int = 0,
        is_pinned_vip: bool = False,
        dev_tag: str = "",
    ) -> str:
        """Generates a crisp 1-2 sentence on-chain auto-summary when a buy has no thesis text."""
        parts: list[str] = []
        lp_pct = (buy_usd / liq_usd * 100.0) if (liq_usd > 0.0 and buy_usd > 0.0) else 0.0
        src = "after pump.fun migration" if is_migration else ("on pump.fun" if is_pump else f"on {CHAIN_BADGES.get(chain, chain.upper())}")
        if is_pinned_vip:
            head = f"VIP entered {_fmt_usd(buy_usd)} {src}"
        elif co_buyers_cnt >= 2:
            head = f"{co_buyers_cnt}-trader consensus {src}"
        else:
            head = f"Large {_fmt_usd(buy_usd)} buy {src}"
        if lp_pct >= 0.8:
            head += f" ({lp_pct:.1f}% of LP)"
        parts.append(head + ".")

        tail: list[str] = []
        if mcap_usd > 0.0:
            tail.append(f"MC {_fmt_usd(mcap_usd)}")
        if calls_count >= 8 and avg_mult > 0.0:
            tail.append(f"hist avg ×{avg_mult:.1f}")
        if dev_tag:
            tail.append(dev_tag)
        if tail:
            parts.append(" · ".join(tail) + ".")
        return " ".join(parts)


class PrivateInsiderHunter:
    """
    Приватный 100% автономный охотник на инсайдеров и альт-кошельки @unipcs/топ-10:
    - Хранится ТОЛЬКО в приватном Cloudflare D1 kv_state (НИКАКИХ записей в публичный репо!).
    - Co-buy граф (±10 мин от покупок PINNED VIP).
    - Точечный funder trace (макс 5/час) только для горячих кандидатов (2+ co-buy или 2+ ранние ракеты).
    - Авто-промоушен в alpha_hunter shadow tracking и авто-прунинг флипперов.
    - DM владельцу только на подтверждённый альт / авто-промоушен монстра + тихий недельный CSV в памяти.
    """

    CO_BUY_WINDOW_SEC = 600.0
    MAX_TRACES_PER_HOUR = 5
    WEEKLY_CSV_INTERVAL_SEC = 7 * 86400.0

    def __init__(self) -> None:
        # wallet_key -> record dict
        self.insiders: dict[str, dict[str, Any]] = {}
        # "wallet:vip" -> { pair_key, wallet, vip_handle, chain, tokens, hits, last_seen }
        self.co_buy_graph: dict[str, dict[str, Any]] = {}
        self.dev_insider_graph: dict[str, dict[str, Any]] = {}
        self.pre_dexpaid_graph: dict[str, dict[str, Any]] = {}
        # Silent Funding Hop children: child_wallet -> { parent, child, chain, parent_role, ..., expires_at }
        self.funding_hops: dict[str, dict[str, Any]] = {}
        # Anti-disperser rate window: parent_low -> list of recent hop timestamps (1h)
        self._hop_parent_ts: dict[str, list[float]] = {}
        self._disperser_parents: set[str] = set()
        # (chain, ca_low) -> list of (ts, vip_handle, vip_wallet)
        self._recent_vip_buys: dict[tuple[str, str], list[tuple[float, str, str]]] = {}
        # (chain, ca_low) -> list of (ts, wallet, handle, mcap_usd) for strictly pre-VIP front-run detection
        self._recent_non_vip_buys: dict[tuple[str, str], list[tuple[float, str, str, float]]] = {}
        # Rate limiting funder traces
        self._trace_timestamps: list[float] = []
        self._traced_wallets: set[str] = set()
        self._public_handles: set[str] = set()
        self._public_wallets: set[str] = set()
        self._public_exclusions_sig: tuple[int, int] = (0, 0)
        self.last_csv_sent_ts: float = 0.0
        self.dirty: bool = False
        self._replace_next_sync: bool = False

    def set_public_exclusions(self, fomo_dir: Any = None, pinned_vips: set[str] | None = None) -> None:
        by_handle = getattr(fomo_dir, "by_handle", None) or {}
        pv = pinned_vips or set()
        sig = (len(by_handle), len(pv))
        if sig == self._public_exclusions_sig and (self._public_handles or self._public_wallets):
            return
        pub_h: set[str] = set()
        pub_w: set[str] = set()
        for h in pv:
            nh = _norm_handle(h)
            if nh:
                pub_h.add(nh)
        for h, prof in by_handle.items():
            nh = _norm_handle(h)
            if nh:
                pub_h.add(nh)
            if isinstance(prof, dict):
                for wk in ("solana", "evm"):
                    wv = str(prof.get(wk) or "").strip().lower()
                    if wv:
                        pub_w.add(wv)
        for idx_attr in ("by_solana", "by_evm"):
            idx_map = getattr(fomo_dir, idx_attr, None) or {}
            if isinstance(idx_map, dict):
                for wk in idx_map.keys():
                    wv = str(wk or "").strip().lower()
                    if wv:
                        pub_w.add(wv)
        self._public_handles = pub_h
        self._public_wallets = pub_w
        self._public_exclusions_sig = sig

    def is_public_trader(self, wallet: str = "", handle: str = "") -> bool:
        w_low = str(wallet or "").strip().lower()
        if w_low and w_low in self._public_wallets:
            return True
        nh = _norm_handle(handle)
        if nh and nh in self._public_handles:
            return True
        return False

    def purge_public_insiders(self, fomo_dir: Any = None, pinned_vips: set[str] | None = None) -> int:
        self.set_public_exclusions(fomo_dir=fomo_dir, pinned_vips=pinned_vips)
        removed = 0
        for w_key in list(self.insiders.keys()):
            rec = self.insiders.get(w_key) or {}
            if self.is_public_trader(wallet=w_key, handle=str(rec.get("label") or "")):
                self.insiders.pop(w_key, None)
                self.revoke_hops_for_parent(w_key)
                removed += 1
        for pk in list(self.co_buy_graph.keys()):
            gv = self.co_buy_graph.get(pk) or {}
            if self.is_public_trader(wallet=str(gv.get("wallet") or "")):
                self.co_buy_graph.pop(pk, None)
                removed += 1
        for pk in list(self.pre_dexpaid_graph.keys()):
            gv = self.pre_dexpaid_graph.get(pk) or {}
            if self.is_public_trader(wallet=str(gv.get("wallet") or ""), handle=str(gv.get("label") or "")):
                self.pre_dexpaid_graph.pop(pk, None)
                removed += 1
        if removed:
            self.dirty = True
            self._replace_next_sync = True
        return removed

    def purge_stale_and_legacy_insiders(
        self,
        pruned_wallets: set[str] | None = None,
    ) -> dict[str, int]:
        """Removes broken lowercased Solana keys, pruned bots, and legacy-only x4.00 noise records."""
        pruned_low = {str(w).strip().lower() for w in (pruned_wallets or set()) if w}
        counts = {
            "broken_lower": 0,
            "pruned": 0,
            "legacy_noise": 0,
            "hops_removed": 0,
            "total_removed": 0,
        }
        removed_low: set[str] = set()
        for w_key in list(self.insiders.keys()):
            rec = self.insiders.get(w_key) or {}
            w_s = str(w_key or "").strip()
            w_l = w_s.lower()
            reason = ""
            if not w_s.startswith("0x") and not w_s.startswith("0X") and w_s == w_l and any(c.isalpha() for c in w_s):
                reason = "broken_lower"
            elif w_l in pruned_low or str(rec.get("status") or "").strip().lower() == "pruned":
                reason = "pruned"
            elif (
                not rec.get("is_confirmed_alt")
                and len(self._real_runner_wins(rec)) == 0
                and len(rec.get("shadow_alert_wins") or []) == 0
                and int(rec.get("co_buy_hits") or 0) < 2
                and (
                    bool(rec.get("runner_wins"))
                    or str(rec.get("status") or "").strip().lower() == "promoted"
                )
            ):
                reason = "legacy_noise"
            if reason:
                self.insiders.pop(w_key, None)
                counts["hops_removed"] += int(self.revoke_hops_for_parent(w_key) or 0)
                removed_low.add(w_l)
                counts[reason] += 1
        bad_parents = pruned_low | removed_low
        if bad_parents:
            for c_key in list(self.funding_hops.keys()):
                fh = self.funding_hops.get(c_key) or {}
                if str(fh.get("parent") or "").strip().lower() in bad_parents:
                    self.funding_hops.pop(c_key, None)
                    counts["hops_removed"] += 1
        counts["total_removed"] = counts["broken_lower"] + counts["pruned"] + counts["legacy_noise"]
        if counts["total_removed"] > 0 or counts["hops_removed"] > 0:
            self.dirty = True
            self._replace_next_sync = True
        return counts

    def load_from_cloud_state(self, state: dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return
        for r in state.get("private_insiders") or []:
            if not isinstance(r, dict) or not r.get("wallet"):
                continue
            w = _norm_ca(r["wallet"])
            self.insiders[w] = dict(r)
            if r.get("funder"):
                self._traced_wallets.add(w)
        for g in state.get("co_buy_graph") or []:
            if not isinstance(g, dict) or not g.get("pair_key"):
                continue
            self.co_buy_graph[str(g["pair_key"])] = dict(g)
        for dg in state.get("dev_insider_graph") or []:
            if isinstance(dg, dict) and dg.get("key"):
                self.dev_insider_graph[str(dg["key"])] = dict(dg)
        for pg in state.get("pre_dexpaid_graph") or []:
            if isinstance(pg, dict) and pg.get("key"):
                self.pre_dexpaid_graph[str(pg["key"])] = dict(pg)
        now_ts = int(time.time())
        for fh in state.get("funding_hops") or []:
            if isinstance(fh, dict) and fh.get("child") and int(fh.get("expires_at") or 0) > now_ts:
                self.funding_hops[_norm_ca(fh["child"])] = dict(fh)
        self.last_csv_sent_ts = float(state.get("last_private_csv_ts") or 0.0)

    def _can_trace_now(self) -> bool:
        now = time.time()
        self._trace_timestamps = [t for t in self._trace_timestamps if (now - t) < 3600.0]
        return len(self._trace_timestamps) < self.MAX_TRACES_PER_HOUR

    def observe_non_vip_buy(
        self,
        *,
        chain: str,
        ca: str,
        wallet: str,
        handle: str = "",
        mcap_usd: float = 0.0,
        pinned_vips: set[str] | None = None,
        vip_wallets: set[str] | None = None,
        ts: float | None = None,
    ) -> None:
        w_raw = str(wallet or "").strip()
        if not w_raw:
            return
        w_key = _norm_ca(w_raw)
        h_low = _norm_handle(handle)
        if pinned_vips and h_low and h_low in pinned_vips:
            return
        if vip_wallets and w_key.lower() in vip_wallets:
            return
        if self.is_public_trader(wallet=w_key, handle=h_low):
            return
        now = float(ts or time.time())
        key = (str(chain or "").lower(), _norm_ca(ca).lower())
        lst = [(t, w, h, mc) for (t, w, h, mc) in (self._recent_non_vip_buys.get(key) or []) if (now - t) <= 3600.0]
        lst.append((now, w_key, h_low, float(mcap_usd or 0.0)))
        self._recent_non_vip_buys[key] = lst[-25:]
        if len(self._recent_non_vip_buys) > 500:
            oldest_k = next(iter(self._recent_non_vip_buys))
            self._recent_non_vip_buys.pop(oldest_k, None)

    def get_pre_dexpaid_candidates(
        self,
        chain: str,
        ca: str,
        *,
        now_ts: float | None = None,
    ) -> list[tuple[str, str]]:
        """Returns non-public (label, wallet) entries that bought 2-60m before DexScreener Paid."""
        now = float(now_ts or time.time())
        key = (str(chain or "").lower(), _norm_ca(ca).lower())
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for t, w_key, h_low, _mc in (self._recent_non_vip_buys.get(key) or []):
            dt = now - float(t or 0.0)
            if not (120.0 <= dt <= 3600.0):
                continue
            w_l = str(w_key or "").lower()
            if not w_l or w_l in seen:
                continue
            if self.is_public_trader(wallet=w_key, handle=h_low):
                continue
            seen.add(w_l)
            out.append((h_low or f"{w_key[:6]}..{w_key[-4:]}", w_key))
        return out

    @staticmethod
    def _is_legacy_4x_win(w: Any) -> bool:
        """True for pre-v3 synthetic $50K / x4.00 runner_wins stamps."""
        if not isinstance(w, dict):
            return True
        try:
            mult = float(w.get("mult") or w.get("peak_mult") or 0.0)
        except (TypeError, ValueError):
            mult = 0.0
        try:
            entry = float(w.get("entry_mcap") or w.get("entry_mc") or 0.0)
        except (TypeError, ValueError):
            entry = 0.0
        return abs(mult - 4.0) < 0.015 and (abs(entry) <= 500.0 or abs(entry - 50_000.0) <= 500.0)

    @classmethod
    def _real_runner_wins(cls, rec: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            w
            for w in (rec.get("runner_wins") or [])
            if isinstance(w, dict) and not cls._is_legacy_4x_win(w)
        ]

    @classmethod
    def _qualifies_as_promoted(cls, rec: dict[str, Any]) -> bool:
        """
        Item #4: Strict insider qualification — Pre-DexPaid hits alone NEVER auto-promote
        a wallet (only real >=2 non-legacy runners or verified VIP-alt/dev-graph/shadow wins!).
        """
        if not isinstance(rec, dict) or rec.get("status") == "pruned":
            return False
        real_wins = cls._real_runner_wins(rec)
        has_verified_graph = bool(
            rec.get("is_confirmed_alt")
            or (rec.get("is_dev_insider") and str(rec.get("status") or "").strip().lower() == "promoted")
            or rec.get("cluster_promoted")
            or int(rec.get("co_buy_hits") or 0) >= 2
            or len(rec.get("shadow_alert_wins") or []) >= 2
        )
        if has_verified_graph and (len(real_wins) >= 1 or rec.get("is_confirmed_alt")):
            return True
        if len(real_wins) >= 2:
            return True
        return False

    def is_tracked_insider(self, wallet: str) -> dict[str, Any] | None:
        """Returns insider record if wallet is a confirmed alt, promoted insider, or 2+ pre-VIP front-runner."""
        w_key = _norm_ca(wallet)
        if not w_key:
            return None
        rec = self.insiders.get(w_key) or self.insiders.get(w_key.lower())
        if not isinstance(rec, dict) or rec.get("status") == "pruned":
            return None
        if self.is_public_trader(wallet=w_key, handle=str(rec.get("label") or "")):
            return None
        if self._qualifies_as_promoted(rec):
            return rec
        return None

    def get_promoted_wallets(self, chain: str) -> dict[str, dict[str, Any]]:
        """Returns active promoted / confirmed-alt insider wallets for the given chain."""
        ch_l = str(chain or "").strip().lower()
        out: dict[str, dict[str, Any]] = {}
        for w_key, rec in self.insiders.items():
            if not isinstance(rec, dict) or rec.get("status") == "pruned":
                continue
            if self.is_public_trader(wallet=w_key, handle=str(rec.get("label") or "")):
                continue
            r_ch = str(rec.get("chain") or "").strip().lower()
            if ch_l == "evm":
                if r_ch not in ("base", "bsc", "ethereum", "eth", "xlayer", "x-layer", "ink", "evm"):
                    continue
            elif r_ch != ch_l:
                continue
            if self._qualifies_as_promoted(rec):
                out[w_key] = rec
        return out

    def classify_insider_tier(
        self,
        chain: str,
        wallet: str,
        alpha_hunter: Any = None,
    ) -> tuple[bool, str]:
        """Classifies an insider/shadow wallet into (is_proven, badge)."""
        w_key = _norm_ca(wallet)
        w_low = w_key.lower()
        raw_ch = str(chain or "").strip().lower()
        ch_l = "solana" if raw_ch in ("sol", "solana") else ("ethereum" if raw_ch == "eth" else raw_ch)
        if not w_key:
            return (False, "Candidate (1 win)")

        hop_chains = ("base", "bsc", "ethereum", "xlayer", "ink", "evm") if ch_l == "evm" else (ch_l,)
        if alpha_hunter is not None and hasattr(alpha_hunter, "is_shadow_pruned") and alpha_hunter.is_shadow_pruned(w_key):
            return (False, "Pruned")

        for h_ch in hop_chains:
            hops = self.get_active_funding_hops(h_ch)
            hop_rec = hops.get(w_key)
            if hop_rec is None:
                for hk, hv in hops.items():
                    if str(hk).lower() == w_low:
                        hop_rec = hv
                        break
            if isinstance(hop_rec, dict):
                p_w = str(hop_rec.get("parent") or "").strip()
                p_low = p_w.lower()
                p_rec = self.insiders.get(p_w) or self.insiders.get(p_low)
                if p_rec is None:
                    for ik, iv in self.insiders.items():
                        if str(ik).lower() == p_low and isinstance(iv, dict):
                            p_rec = iv
                            break
                parent_bad = bool(
                    (isinstance(p_rec, dict) and p_rec.get("status") == "pruned")
                    or (alpha_hunter is not None and hasattr(alpha_hunter, "is_shadow_pruned") and alpha_hunter.is_shadow_pruned(p_w))
                    or (alpha_hunter is not None and p_low in (getattr(alpha_hunter, "rugger_devs", None) or {}))
                )
                if parent_bad:
                    self.revoke_hops_for_parent(p_w)
                    return (False, "Pruned")
                return (True, "Funding Hop")

        rec = self.insiders.get(w_key) or self.insiders.get(w_low)
        if rec is None:
            for ik, iv in self.insiders.items():
                if str(ik).lower() == w_low and isinstance(iv, dict):
                    rec = iv
                    break
        if isinstance(rec, dict):
            if rec.get("status") == "pruned":
                return (False, "Pruned")
            if rec.get("is_confirmed_alt"):
                mv = str(rec.get("matched_vip") or "").strip().lstrip("@")
                return (True, f"Alt @{mv}" if mv else "Confirmed Alt")
            if rec.get("is_dev_insider") and str(rec.get("status") or "").strip().lower() == "promoted":
                return (True, "Dev Circle")
            rw = self._real_runner_wins(rec)
            if self._qualifies_as_promoted(rec):
                return (True, f"{max(2, len(rw))}x Runner Insider")

        if alpha_hunter is not None:
            s_map = (
                getattr(alpha_hunter, "sol_shadow_wallets", None)
                if ch_l == "solana"
                else getattr(alpha_hunter, "shadow_wallets", None)
            )
            if isinstance(s_map, dict):
                meta = s_map.get(w_low) or s_map.get(w_key)
                if meta is None:
                    for sk, sv in s_map.items():
                        if str(sk).lower() == w_low and isinstance(sv, dict):
                            meta = sv
                            break
                if isinstance(meta, dict):
                    wins = meta.get("wins") or []
                    if len(wins) >= 2:
                        return (True, f"{len(wins)} Runners")

        return (False, "Candidate (1 win)")

    def record_funding_hop(
        self,
        *,
        chain: str,
        parent_wallet: str,
        child_wallet: str,
        parent_role: str,
        parent_label: str = "",
        sol_amount: float = 0.0,
        prev_symbol: str = "",
        prev_token: str = "",
        prev_mult: float = 0.0,
        prev_mcap: float = 0.0,
        hop_depth: int = 0,
        ttl_sec: int = 72 * 3600,
    ) -> dict[str, Any] | None:
        """
        Silently registers a fresh wallet funded by a tracked winner_dev / VIP / promoted insider:
        - Max depth 2 (A -> B -> C), TTL 72h, max 2 active children per parent.
        - Anti-disperser: ignores parents funding >5 fresh wallets within 1h.
        """
        if int(hop_depth or 0) >= 2:
            return None
        sol_f = float(sol_amount or 0.0)
        if not (0.25 <= sol_f <= 25.0):
            return None
        p_raw = str(parent_wallet or "").strip()
        c_raw = str(child_wallet or "").strip()
        ch = str(chain or "solana").strip().lower()
        if not p_raw or not c_raw or p_raw.lower() == c_raw.lower():
            return None
        p_low = p_raw.lower()
        c_key = _norm_ca(c_raw)
        if p_low in self._disperser_parents:
            return None
        now_f = time.time()
        now_i = int(now_f)
        # Prune expired hops
        for k in [k for k, v in self.funding_hops.items() if int((v or {}).get("expires_at") or 0) <= now_i]:
            self.funding_hops.pop(k, None)
        if c_key in self.funding_hops:
            return None
        # Anti-disperser check (>5 hops in 1h from same parent)
        recent_p = [t for t in (self._hop_parent_ts.get(p_low) or []) if (now_f - t) < 3600.0]
        recent_p.append(now_f)
        self._hop_parent_ts[p_low] = recent_p
        if len(recent_p) > 5:
            self._disperser_parents.add(p_low)
            for k in [k for k, v in self.funding_hops.items() if str((v or {}).get("parent") or "").lower() == p_low]:
                self.funding_hops.pop(k, None)
            self.dirty = True
            return None
        # Enforce max 2 active children per parent (newest replaces oldest)
        same_parent = sorted(
            [
                (k, int((v or {}).get("created_at") or 0))
                for k, v in self.funding_hops.items()
                if str((v or {}).get("parent") or "").lower() == p_low
            ],
            key=lambda x: x[1],
        )
        while len(same_parent) >= 2:
            old_k, _ = same_parent.pop(0)
            self.funding_hops.pop(old_k, None)
        rec = {
            "chain": ch,
            "parent": p_raw,
            "child": c_key,
            "parent_role": str(parent_role or "insider"),
            "parent_label": str(parent_label or "")[:32],
            "sol_amount": round(float(sol_amount or 0.0), 3),
            "prev_symbol": str(prev_symbol or "")[:16],
            "prev_token": str(prev_token or ""),
            "prev_mult": round(float(prev_mult or 0.0), 2),
            "prev_mcap": round(float(prev_mcap or 0.0), 1),
            "hop_depth": int(hop_depth or 0) + 1,
            "created_at": now_i,
            "expires_at": now_i + int(ttl_sec),
        }
        self.funding_hops[c_key] = rec
        self.dirty = True
        return dict(rec)

    def get_active_funding_hops(self, chain: str = "solana") -> dict[str, dict[str, Any]]:
        ch_l = str(chain or "solana").strip().lower()
        now_i = int(time.time())
        expired = [k for k, v in self.funding_hops.items() if int((v or {}).get("expires_at") or 0) <= now_i]
        for k in expired:
            self.funding_hops.pop(k, None)
            self.dirty = True
        return {
            k: dict(v)
            for k, v in self.funding_hops.items()
            if isinstance(v, dict) and str(v.get("chain") or "").lower() == ch_l
        }

    def record_vip_buy(self, chain: str, ca: str, vip_handle: str, vip_wallet: str = "", ts: float | None = None) -> list[dict[str, Any]]:
        """
        Records a Pinned VIP buy/thesis and checks for wallets that bought 30s-30m BEFORE
        the VIP (true pre-VIP front-runners / alt wallets, excluding post-VIP copytraders).
        """
        now = float(ts or time.time())
        ch = str(chain or "").lower()
        ca_low = _norm_ca(ca).lower()
        vh = _norm_handle(vip_handle)
        key = (ch, ca_low)
        lst = self._recent_vip_buys.setdefault(key, [])
        lst = [(t, h, w) for (t, h, w) in lst if (now - t) <= 1800.0]
        lst.append((now, vh, str(vip_wallet or "").strip()))
        self._recent_vip_buys[key] = lst[-10:]
        if len(self._recent_vip_buys) > 400:
            oldest_k = next(iter(self._recent_vip_buys))
            self._recent_vip_buys.pop(oldest_k, None)

        matched: list[dict[str, Any]] = []
        if not vh:
            return matched
        seen_w: set[str] = set()
        for buy_ts, w_key, h_low, mc_u in (self._recent_non_vip_buys.get(key) or []):
            delta = now - buy_ts
            if not (30.0 <= delta <= 1800.0):
                continue
            if w_key.lower() in seen_w:
                continue
            seen_w.add(w_key.lower())
            pair_key = f"{w_key.lower()}:{vh}"
            g = self.co_buy_graph.get(pair_key)
            if g is None:
                g = {
                    "pair_key": pair_key,
                    "wallet": w_key,
                    "vip_handle": vh,
                    "chain": ch,
                    "tokens": [],
                    "hits": 0,
                    "direction": "pre_vip",
                    "last_seen": int(now),
                }
                self.co_buy_graph[pair_key] = g
            toks = list(g.get("tokens") or [])
            if ca_low in toks:
                continue
            toks.append(ca_low)
            g["tokens"] = toks[-20:]
            g["hits"] = len(g["tokens"])
            g["direction"] = "pre_vip"
            g["last_seen"] = int(now)

            rec = self.insiders.get(w_key)
            if rec is None:
                rec = {
                    "wallet": w_key,
                    "chain": ch,
                    "label": h_low or f"{w_key[:6]}..{w_key[-4:]}",
                    "source": "pre_vip_frontrun",
                    "co_buy_whales": [],
                    "co_buy_hits": 0,
                    "pre_vip_hits": 0,
                    "runner_wins": [],
                    "funder": "",
                    "matched_vip": "",
                    "conviction_score": 0.0,
                    "is_confirmed_alt": False,
                    "is_dev_insider": False,
                    "is_dexpaid_insider": False,
                    "status": "candidate",
                    "notified_at": 0,
                    "updated_at": int(now),
                }
                self.insiders[w_key] = rec
            whales_set = set(str(x).lower() for x in (rec.get("co_buy_whales") or []))
            whales_set.add(vh)
            rec["co_buy_whales"] = sorted(whales_set)
            rec["co_buy_hits"] = sum(
                int(gv.get("hits") or 0)
                for pk, gv in self.co_buy_graph.items()
                if pk.startswith(f"{w_key.lower()}:")
            )
            rec["pre_vip_hits"] = int(rec.get("pre_vip_hits") or 0) + 1
            rec["source"] = "pre_vip_frontrun"
            rec["conviction_score"] = round(
                float(rec.get("conviction_score") or 0.0) + (4.5 if (0.0 < mc_u < 100_000.0) else 3.5),
                2,
            )
            rec["updated_at"] = int(now)
            self.dirty = True
            matched.append(rec)
        return matched

    def record_dev_launch_buyers(
        self,
        *,
        chain: str,
        creator_wallet: str,
        ca: str,
        symbol: str,
        early_buyers: list[str],
        alpha_hunter: Any = None,
        on_trace_needed: Callable[[dict[str, Any]], Any] | None = None,
    ) -> list[dict[str, Any]]:
        """
        Dev <-> Early Buyer repeat co-occurrence graph:
        If the same wallet buys early across >= 2 distinct tokens launched by the same creator_wallet,
        promotes it to private insider + triggers funder trace hook when provided.
        Preserves exact Solana base58 case for both creator_wallet and buyer_wallet (lowercases 0x EVM only).
        """
        ch = str(chain or "").lower()
        dev_key = _norm_ca(creator_wallet)
        dev_low = dev_key.lower()
        ca_norm = _norm_ca(ca)
        ca_low = ca_norm.lower()
        if not ch or not dev_key or not ca_low or not early_buyers:
            return []
        now = int(time.time())
        newly_confirmed: list[dict[str, Any]] = []
        for w_raw in early_buyers:
            w_s = str(w_raw or "").strip()
            if not w_s:
                continue
            w_key = _norm_ca(w_s)
            w_low = w_key.lower()
            if w_low == dev_low:
                continue
            if self.is_public_trader(wallet=w_key):
                continue
            gkey = f"{ch}:{dev_key}:{w_key}"
            g = self.dev_insider_graph.get(gkey)
            if g is None:
                legacy_gkey = f"{ch}:{dev_low}:{w_low}"
                legacy_g = self.dev_insider_graph.pop(legacy_gkey, None) if legacy_gkey != gkey else None
                if isinstance(legacy_g, dict):
                    g = dict(legacy_g)
                    g["key"] = gkey
                    g["creator_wallet"] = dev_key
                    g["wallet"] = w_key
                else:
                    g = {
                        "key": gkey,
                        "chain": ch,
                        "creator_wallet": dev_key,
                        "wallet": w_key,
                        "tokens": [],
                        "hits": 0,
                        "last_symbol": str(symbol or "TOKEN")[:16],
                        "last_seen": now,
                    }
                self.dev_insider_graph[gkey] = g
            else:
                g["creator_wallet"] = dev_key
                g["wallet"] = w_key
            toks = list(g.get("tokens") or [])
            if any(str(t).lower() == ca_low for t in toks):
                continue
            toks.append(ca_norm)
            g["tokens"] = toks[-15:]
            g["hits"] = len(g["tokens"])
            g["last_symbol"] = str(symbol or "TOKEN")[:16]
            g["last_seen"] = now
            self.dirty = True

            if g["hits"] >= 2:
                rec = self.insiders.get(w_key)
                if rec is None:
                    rec = {
                        "wallet": w_key,
                        "chain": ch,
                        "label": f"dev_ins:{w_key[:6]}..{w_key[-4:]}",
                        "source": "dev_insider",
                        "co_buy_whales": [],
                        "co_buy_hits": 0,
                        "pre_vip_hits": 0,
                        "runner_wins": [],
                        "funder": "",
                        "matched_vip": "",
                        "matched_dev": dev_key,
                        "conviction_score": 0.0,
                        "is_confirmed_alt": False,
                        "is_dev_insider": True,
                        "is_dexpaid_insider": False,
                        "status": "promoted",
                        "notified_at": 0,
                        "updated_at": now,
                    }
                    self.insiders[w_key] = rec
                rec["is_dev_insider"] = True
                rec["matched_dev"] = dev_key
                rec["status"] = "promoted"
                rec["conviction_score"] = round(float(rec.get("conviction_score") or 0.0) + 8.0, 2)
                rec["updated_at"] = now
                if on_trace_needed is not None and not rec.get("funder") and w_key not in self._traced_wallets:
                    try:
                        on_trace_needed(dict(rec))
                    except Exception:
                        pass
                # Privacy invariant: NEVER mirror private D1 insiders into public alpha_wallets.json!
                if int(rec.get("notified_at") or 0) == 0:
                    rec["notified_at"] = now
                    newly_confirmed.append(dict(rec))
        return newly_confirmed

    def record_dexpaid_event(
        self,
        *,
        chain: str,
        ca: str,
        symbol: str,
        pre_buyers: list[tuple[str, str]],
        alpha_hunter: Any = None,
    ) -> list[dict[str, Any]]:
        """
        Pre-DEX-Paid sniper graph:
        Tracks (wallet_or_handle, wallet_addr) that entered 2-60m BEFORE DexScreener paid hit.
        At >= 2 distinct tokens, promotes as DEX-Paid insider.
        """
        ch = str(chain or "").lower()
        ca_low = _norm_ca(ca).lower()
        if not ch or not ca_low or not pre_buyers:
            return []
        now = int(time.time())
        newly_confirmed: list[dict[str, Any]] = []
        seen_keys: set[str] = set()
        for label_raw, w_raw in pre_buyers:
            w_clean = _norm_ca(w_raw) if w_raw else ""
            if self.is_public_trader(wallet=w_clean, handle=label_raw):
                continue
            id_tok = w_clean.lower() if w_clean else _norm_handle(label_raw)
            if not id_tok or id_tok in seen_keys:
                continue
            seen_keys.add(id_tok)
            pkey = f"{ch}:{id_tok}"
            g = self.pre_dexpaid_graph.get(pkey)
            if g is None:
                g = {
                    "key": pkey,
                    "chain": ch,
                    "wallet": w_clean,
                    "label": _norm_handle(label_raw) or id_tok[:16],
                    "tokens": [],
                    "hits": 0,
                    "last_symbol": str(symbol or "TOKEN")[:16],
                    "last_seen": now,
                }
                self.pre_dexpaid_graph[pkey] = g
            toks = list(g.get("tokens") or [])
            if ca_low in toks:
                continue
            toks.append(ca_low)
            g["tokens"] = toks[-15:]
            g["hits"] = len(g["tokens"])
            g["last_symbol"] = str(symbol or "TOKEN")[:16]
            g["last_seen"] = now
            self.dirty = True

            if g["hits"] >= 2 and w_clean:
                rec = self.insiders.get(w_clean)
                if rec is None:
                    rec = {
                        "wallet": w_clean,
                        "chain": ch,
                        "label": g["label"],
                        "source": "pre_dexpaid",
                        "co_buy_whales": [],
                        "co_buy_hits": 0,
                        "pre_vip_hits": 0,
                        "runner_wins": [],
                        "funder": "",
                        "matched_vip": "",
                        "matched_dev": "",
                        "conviction_score": 0.0,
                        "is_confirmed_alt": False,
                        "is_dev_insider": False,
                        "is_dexpaid_insider": True,
                        "status": "candidate",
                        "notified_at": 0,
                        "updated_at": now,
                    }
                    self.insiders[w_clean] = rec
                rec["is_dexpaid_insider"] = True
                # Item #4: Pre-DexPaid hits stay 'candidate' watchlist metadata ONLY — never auto-promote!
                if rec.get("status") not in ("promoted", "pruned"):
                    rec["status"] = "candidate"
                rec["conviction_score"] = round(float(rec.get("conviction_score") or 0.0) + 1.0, 2)
                rec["updated_at"] = now
                if int(rec.get("notified_at") or 0) == 0:
                    rec["notified_at"] = now
                    newly_confirmed.append(dict(rec))
        return newly_confirmed

    def observe_wallet_buy(
        self,
        *,
        chain: str,
        ca: str,
        wallet: str,
        handle: str = "",
        source: str = "onchain",
        mcap_usd: float = 0.0,
        pinned_vips: set[str] | None = None,
        vip_wallets: set[str] | None = None,
        ts: float | None = None,
    ) -> dict[str, Any] | None:
        """
        Отмечает покупку не-VIP кошелька. Если в пределах ±10 мин по этому токену заходил PINNED VIP —
        инкрементит приватный co_buy_graph. Возвращает запись кандидата при достижении порога трассировки.
        """
        w_raw = str(wallet or "").strip()
        if not w_raw:
            return None
        w_key = _norm_ca(w_raw)
        h_low = _norm_handle(handle)
        if pinned_vips and h_low and h_low in pinned_vips:
            return None
        if vip_wallets and w_key.lower() in vip_wallets:
            return None
        if self.is_public_trader(wallet=w_key, handle=h_low):
            return None

        now = float(ts or time.time())
        ch = str(chain or "").lower()
        ca_low = _norm_ca(ca).lower()
        matches = self._recent_vip_buys.get((ch, ca_low)) or []
        hot_hits = [(t, vh, vw) for (t, vh, vw) in matches if abs(now - t) <= self.CO_BUY_WINDOW_SEC]
        if not hot_hits:
            return None

        rec = self.insiders.get(w_key)
        if rec is None:
            rec = {
                "wallet": w_key,
                "chain": ch,
                "label": handle or f"{w_raw[:6]}..{w_raw[-4:]}",
                "source": source,
                "co_buy_whales": [],
                "co_buy_hits": 0,
                "runner_wins": [],
                "funder": "",
                "matched_vip": "",
                "conviction_score": 0.0,
                "is_confirmed_alt": False,
                "status": "candidate",
                "notified_at": 0,
                "updated_at": int(now),
            }
            self.insiders[w_key] = rec

        whales_set = set(str(x).lower() for x in (rec.get("co_buy_whales") or []))
        for _, vh, _ in hot_hits:
            if not vh:
                continue
            pair_key = f"{w_key.lower()}:{vh}"
            g = self.co_buy_graph.get(pair_key)
            if g is None:
                g = {
                    "pair_key": pair_key,
                    "wallet": w_key,
                    "vip_handle": vh,
                    "chain": ch,
                    "tokens": [],
                    "hits": 0,
                    "last_seen": int(now),
                }
                self.co_buy_graph[pair_key] = g
            toks = list(g.get("tokens") or [])
            if ca_low not in toks:
                toks.append(ca_low)
                g["tokens"] = toks[-20:]
                g["hits"] = len(g["tokens"])
                g["last_seen"] = int(now)
                whales_set.add(vh)
                rec["co_buy_whales"] = sorted(whales_set)[:20]
                rec["updated_at"] = int(now)
                self.dirty = True

        # Keep post-VIP buys strictly out of automatic promotion unless funder matches a VIP
        return None

    def observe_runner_win(
        self,
        *,
        chain: str,
        ca: str,
        symbol: str,
        wallet: str,
        entry_mcap: float,
        peak_mult: float,
        source: str = "alpha_hunter",
        label: str = "",
    ) -> dict[str, Any] | None:
        w_raw = str(wallet or "").strip()
        if not w_raw or peak_mult < 3.0:
            return None
        w_key = _norm_ca(w_raw)
        if self.is_public_trader(wallet=w_key, handle=label):
            return None
        now = int(time.time())
        rec = self.insiders.get(w_key)
        if rec is None:
            rec = {
                "wallet": w_key,
                "chain": str(chain or "").lower(),
                "label": label or f"{w_raw[:6]}..{w_raw[-4:]}",
                "source": source,
                "co_buy_whales": [],
                "co_buy_hits": 0,
                "runner_wins": [],
                "funder": "",
                "matched_vip": "",
                "conviction_score": 0.0,
                "is_confirmed_alt": False,
                "status": "candidate",
                "notified_at": 0,
                "updated_at": now,
            }
            self.insiders[w_key] = rec
        wins = [w for w in (rec.get("runner_wins") or []) if isinstance(w, dict)]
        ca_low = _norm_ca(ca).lower()
        if any(_norm_ca(w.get("ca") or "").lower() == ca_low for w in wins):
            return None
        is_early_10x = (0.0 < entry_mcap < 100_000.0) and (peak_mult >= 10.0)
        wins.append(
            {
                "ca": _norm_ca(ca),
                "symbol": str(symbol or "TOKEN")[:16],
                "entry_mcap": round(float(entry_mcap or 0.0), 1),
                "mult": round(float(peak_mult or 0.0), 2),
                "ts": now,
            }
        )
        rec["runner_wins"] = wins[-12:]
        rec["conviction_score"] = round(
            float(rec.get("conviction_score") or 0.0) + (5.0 if is_early_10x else (3.0 if peak_mult >= 5.0 else 1.5)),
            2,
        )
        rec["updated_at"] = now
        self.dirty = True
        return rec

    def revoke_hops_for_parent(self, parent_wallet: str) -> int:
        """Removes all active funding hops rooted at parent_wallet (transitively for depth 2)."""
        p_low = str(parent_wallet or "").strip().lower()
        if not p_low:
            return 0
        to_drop: set[str] = {p_low}
        removed = 0
        while True:
            newly_found: list[str] = []
            for k, v in list(self.funding_hops.items()):
                if not isinstance(v, dict):
                    continue
                if str(v.get("parent") or "").strip().lower() in to_drop:
                    newly_found.append(k)
            if not newly_found:
                break
            for k in newly_found:
                self.funding_hops.pop(k, None)
                to_drop.add(str(k).lower())
                removed += 1
        if removed:
            self.dirty = True
            self._replace_next_sync = True
        return removed

    def prune_wallet(self, wallet: str, reason: str = "flipper") -> bool:
        w_key = _norm_ca(wallet)
        w_low = w_key.lower()
        revoked = self.revoke_hops_for_parent(w_key)
        rec = self.insiders.get(w_key) or self.insiders.get(w_low)
        if rec is None:
            for ik, iv in self.insiders.items():
                if str(ik).lower() == w_low and isinstance(iv, dict):
                    rec = iv
                    break
        if not rec or rec.get("status") == "pruned":
            return revoked > 0
        rec["status"] = "pruned"
        rec["label"] = f"{rec.get('label') or ''} [{reason}]".strip()[:40]
        rec["updated_at"] = int(time.time())
        self.dirty = True
        return True

    async def maybe_trace_and_promote(
        self,
        client: httpx.AsyncClient,
        *,
        wallet: str,
        helius_api_key: str,
        alpha_hunter: Any,
        vip_wallet_to_handle: dict[str, str],
        on_owner_notify: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> str:
        """
        Если кандидат набрал >= 2 co-buy совпадений или >= 2 ранние ракеты:
        - делает 1 точечную проверку funder (макс 5/час);
        - при совпадении funder с топ-10 помечает is_confirmed_alt=True;
        - автоматически промоутит в alpha_hunter shadow tracking;
        - уведомляет строго владельца в DM 1 раз (notified_at == 0).
        """
        w_key = _norm_ca(wallet)
        rec = self.insiders.get(w_key)
        if not rec or rec.get("status") == "pruned":
            return ""
        co_hits = int(rec.get("co_buy_hits") or 0)
        real_wins = self._real_runner_wins(rec)
        early_big = [
            w
            for w in real_wins
            if float(w.get("mult") or 0.0) >= 10.0 and float(w.get("entry_mcap") or 0.0) < 100_000.0
        ]
        has_big_single_win = any(float(w.get("mult") or 0.0) >= 5.0 for w in real_wins)
        if (
            co_hits < 2
            and len(real_wins) < 2
            and not has_big_single_win
            and not rec.get("is_dev_insider")
            and not rec.get("is_dexpaid_insider")
        ):
            return ""

        chain = str(rec.get("chain") or "solana").lower()
        if chain == "sol":
            chain = "solana"
        elif chain == "eth":
            chain = "ethereum"
        newly_confirmed = False
        can_attempt_trace = (
            (chain == "solana" and bool(helius_api_key))
            or (chain == "elysium" and alpha_hunter is not None)
        )
        if w_key not in self._traced_wallets and can_attempt_trace and self._can_trace_now():
            self._trace_timestamps.append(time.time())
            funder = ""
            trace_status = ""
            if chain == "solana" and helius_api_key:
                try:
                    import solana_explorer as _se_mod

                    status_map = getattr(_se_mod, "_LAST_FUNDER_TRACE_STATUS", None)
                    if isinstance(status_map, dict):
                        status_map.pop(w_key, None)
                    funder = await _se_mod.get_solana_first_funder(client, w_key, helius_api_key)
                    if isinstance(status_map, dict):
                        trace_status = str(status_map.pop(w_key, "") or "")
                except Exception:
                    funder = ""
                    trace_status = "rpc_error"
            elif chain == "elysium":
                # Elysium retired in v10
                funder = ""
            if funder:
                self._traced_wallets.add(w_key)
                rec["funder"] = funder
                f_low = funder.lower()
                matched_vip = vip_wallet_to_handle.get(f_low, "")
                if not matched_vip:
                    # Shared Funder & Known Insider / Shadow Donor match (catches wallet rotations!)
                    for other_w, other_r in self.insiders.items():
                        if other_w.lower() == w_key.lower() or not isinstance(other_r, dict):
                            continue
                        if other_r.get("status") == "pruned":
                            continue
                        is_known_other = bool(other_r.get("is_confirmed_alt") or other_r.get("status") == "promoted")
                        if not is_known_other:
                            continue
                        other_lbl = str(other_r.get("matched_vip") or other_r.get("label") or other_w[:6])
                        if other_w.lower() == f_low:
                            matched_vip = f"alt:{other_lbl}"[:28]
                            break
                        other_f = str(other_r.get("funder") or other_r.get("first_funder") or "").strip().lower()
                        if other_f and other_f == f_low:
                            matched_vip = f"donor:{other_lbl}"[:28]
                            break
                if not matched_vip and alpha_hunter is not None:
                    sol_sh = getattr(alpha_hunter, "sol_shadow_wallets", None) or {}
                    if funder in sol_sh or f_low in sol_sh or any(str(sk).lower() == f_low for sk in sol_sh):
                        matched_vip = f"shadow:{funder[:6]}"
                if matched_vip:
                    rec["matched_vip"] = matched_vip
                    rec["is_confirmed_alt"] = True
                    rec["conviction_score"] = round(float(rec.get("conviction_score") or 0.0) + 10.0, 2)
                    newly_confirmed = True
                self.dirty = True
            elif trace_status in ("cex_or_none", "capped"):
                # Cache only on explicit clean resolution or non-retryable cap, never on transient RPC failure
                self._traced_wallets.add(w_key)

        # Shared-funder cluster promotion across non-pruned wallets on the same chain
        newly_promoted = False
        newly_cluster_promoted: list[dict[str, Any]] = []
        eff_funder = str(rec.get("funder") or rec.get("first_funder") or "").strip()
        eff_f_low = eff_funder.lower()
        is_ignored_funder = (
            not eff_f_low
            or bool(rec.get("is_cex_or_busy"))
            or eff_f_low
            in (
                "0x0000000000000000000000000000000000000000",
                "0x000000000000000000000000000000000000dead",
                "0x0000000000000000000000000000000000000001",
                "11111111111111111111111111111111",
            )
        )
        if not is_ignored_funder and chain == "solana":
            try:
                from solana_explorer import KNOWN_AMM_AND_PROGRAMS, KNOWN_CEX_AND_ROUTERS

                if eff_f_low in {x.lower() for x in KNOWN_CEX_AND_ROUTERS} or eff_f_low in {
                    x.lower() for x in KNOWN_AMM_AND_PROGRAMS
                }:
                    is_ignored_funder = True
            except Exception:
                pass
        if not is_ignored_funder:
            cluster_members: dict[str, dict[str, Any]] = {}
            for o_w, o_r in self.insiders.items():
                if not isinstance(o_r, dict) or o_r.get("status") == "pruned" or o_r.get("is_cex_or_busy"):
                    continue
                o_ch = str(o_r.get("chain") or "solana").strip().lower()
                if o_ch == "sol":
                    o_ch = "solana"
                elif o_ch == "eth":
                    o_ch = "ethereum"
                if o_ch != chain:
                    continue
                o_f = str(o_r.get("funder") or o_r.get("first_funder") or "").strip().lower()
                if o_f != eff_f_low:
                    continue
                has_signal = (
                    len(o_r.get("runner_wins") or []) >= 1
                    or int(o_r.get("pre_vip_hits") or 0) >= 1
                    or bool(o_r.get("is_dev_insider"))
                )
                if has_signal:
                    cluster_members[str(o_w).lower()] = o_r
            if len(cluster_members) >= 2:
                now_c = int(time.time())
                for m_low, m_rec in cluster_members.items():
                    if not m_rec.get("cluster_promoted"):
                        m_rec["status"] = "promoted"
                        m_rec["cluster_funder"] = eff_funder
                        m_rec["conviction_score"] = round(float(m_rec.get("conviction_score") or 0.0) + 6.0, 2)
                        m_rec["cluster_promoted"] = True
                        m_rec["updated_at"] = now_c
                        self.dirty = True
                        newly_cluster_promoted.append(m_rec)
                        if m_low == w_key.lower():
                            newly_promoted = True

        # Auto-promote confirmed alt or conviction monster (>= 2 early 10x+ OR >= 3 real wins OR co_hits >= 3)
        should_promote = bool(rec.get("is_confirmed_alt")) or len(early_big) >= 2 or len(real_wins) >= 3 or co_hits >= 3
        if should_promote and rec.get("status") != "promoted":
            rec["status"] = "promoted"
            rec["updated_at"] = int(time.time())
            self.dirty = True
            newly_promoted = True
            # Privacy invariant: NEVER mirror private D1 insiders into public alpha_wallets.json!

        rec_notified = False
        if (newly_confirmed or newly_promoted) and int(rec.get("notified_at") or 0) == 0 and on_owner_notify is not None:
            rec["notified_at"] = int(time.time())
            self.dirty = True
            await on_owner_notify(dict(rec))
            rec_notified = True
        for m_rec in newly_cluster_promoted:
            if m_rec is rec and rec_notified:
                continue
            if int(m_rec.get("notified_at") or 0) == 0 and on_owner_notify is not None:
                m_rec["notified_at"] = int(time.time())
                self.dirty = True
                await on_owner_notify(dict(m_rec))
                rec_notified = True
        if rec_notified:
            return "notified"
        return "promoted" if newly_promoted else ("confirmed" if newly_confirmed else "")

    def get_known_insider_funders(self, chain: str = "solana") -> set[str]:
        """Returns lowercased funder/cluster_funder addresses of non-pruned promoted insiders on chain."""
        raw_ch = str(chain or "solana").strip().lower()
        ch_l = "solana" if raw_ch in ("sol", "solana") else ("ethereum" if raw_ch == "eth" else raw_ch)
        match_chains = {"base", "bsc", "ethereum", "eth", "xlayer", "x-layer", "ink", "evm"} if ch_l == "evm" else {ch_l}
        out: set[str] = set()
        for rec in self.insiders.values():
            if not isinstance(rec, dict) or rec.get("status") != "promoted" or rec.get("is_cex_or_busy"):
                continue
            r_ch = str(rec.get("chain") or "solana").strip().lower()
            if r_ch == "sol":
                r_ch = "solana"
            elif r_ch == "eth":
                r_ch = "ethereum"
            if r_ch not in match_chains:
                continue
            for key in ("funder", "first_funder", "cluster_funder"):
                addr = str(rec.get(key) or "").strip().lower()
                if addr:
                    out.add(addr)
        return out

    def record_shadow_win(self, chain: str, wallet: str, ca: str, symbol: str, mult: float) -> bool:
        """Records a live shadow-alert win (>= 2.5x) and promotes at >= 2 distinct winning CAs."""
        w_key = _norm_ca(wallet)
        w_low = w_key.lower()
        ca_norm = _norm_ca(ca)
        ca_low = ca_norm.lower()
        if not w_key or not ca_low or float(mult or 0.0) < 2.5:
            return False
        rec = self.insiders.get(w_key) or self.insiders.get(w_low)
        if rec is None:
            for ik, iv in self.insiders.items():
                if str(ik).lower() == w_low and isinstance(iv, dict):
                    rec = iv
                    break
        if not isinstance(rec, dict) or rec.get("status") == "pruned":
            return False
        raw_ch = str(chain or "").strip().lower()
        r_ch = str(rec.get("chain") or "solana").strip().lower()
        if raw_ch and r_ch:
            ch_norm = "solana" if raw_ch in ("sol", "solana") else ("ethereum" if raw_ch == "eth" else raw_ch)
            r_ch_norm = "solana" if r_ch in ("sol", "solana") else ("ethereum" if r_ch == "eth" else r_ch)
            if ch_norm != r_ch_norm:
                return False
        wins_raw = rec.get("shadow_alert_wins") or []
        wins: list[str] = []
        seen: set[str] = set()
        for item in wins_raw:
            c_str = str(item.get("ca") if isinstance(item, dict) else item or "").strip()
            c_low = _norm_ca(c_str).lower()
            if c_low and c_low not in seen:
                seen.add(c_low)
                wins.append(c_str)
        if ca_low not in seen:
            wins.append(ca_norm)
            rec["shadow_alert_wins"] = wins[-10:]
            rec["updated_at"] = int(time.time())
            self.dirty = True
        if len(rec.get("shadow_alert_wins") or []) >= 2 and rec.get("status") != "promoted":
            rec["status"] = "promoted"
            rec["conviction_score"] = round(float(rec.get("conviction_score") or 0.0) + 5.0, 2)
            rec["updated_at"] = int(time.time())
            self.dirty = True
            return True
        return False

    def build_private_csv_bytes(self) -> bytes:
        """Собирает CSV строго в памяти (io.StringIO) — НИКОГДА не пишет файл на диск."""
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "wallet",
                "chain",
                "status",
                "conviction_score",
                "is_confirmed_alt",
                "matched_vip",
                "funder",
                "co_buy_hits",
                "co_buy_whales",
                "runner_wins_count",
                "source",
                "updated_utc",
            ]
        )
        ordered = sorted(
            self.insiders.values(),
            key=lambda r: (
                1 if r.get("is_confirmed_alt") else 0,
                1 if r.get("status") == "promoted" else 0,
                float(r.get("conviction_score") or 0.0),
                int(r.get("co_buy_hits") or 0),
            ),
            reverse=True,
        )
        for r in ordered:
            ts = int(r.get("updated_at") or 0)
            utc_s = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if ts > 0 else ""
            writer.writerow(
                [
                    r.get("wallet", ""),
                    r.get("chain", ""),
                    r.get("status", "candidate"),
                    f"{float(r.get('conviction_score') or 0.0):.2f}",
                    "YES" if r.get("is_confirmed_alt") else "NO",
                    r.get("matched_vip", ""),
                    r.get("funder", ""),
                    int(r.get("co_buy_hits") or 0),
                    "|".join(r.get("co_buy_whales") or []),
                    len(r.get("runner_wins") or []),
                    r.get("source", ""),
                    utc_s,
                ]
            )
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def export_sync_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "private_insiders": sorted(
                self.insiders.values(),
                key=lambda r: int(r.get("updated_at") or 0),
                reverse=True,
            )[:300],
            "co_buy_graph": sorted(
                self.co_buy_graph.values(),
                key=lambda g: (int(g.get("hits") or 0), int(g.get("last_seen") or 0)),
                reverse=True,
            )[:300],
            "dev_insider_graph": sorted(
                self.dev_insider_graph.values(),
                key=lambda g: (int(g.get("hits") or 0), int(g.get("last_seen") or 0)),
                reverse=True,
            )[:300],
            "pre_dexpaid_graph": sorted(
                self.pre_dexpaid_graph.values(),
                key=lambda g: (int(g.get("hits") or 0), int(g.get("last_seen") or 0)),
                reverse=True,
            )[:300],
            "funding_hops": sorted(
                self.get_active_funding_hops("solana").values(),
                key=lambda h: int(h.get("created_at") or 0),
                reverse=True,
            )[:80],
            "last_private_csv_ts": self.last_csv_sent_ts,
        }
        if self._replace_next_sync:
            payload["replace_private_insiders"] = True
            payload["replace_funding_hops"] = True
        return payload


class CalloutsEngine:
    """
    Мультичейн-движок коллаутов (Elysium, Solana/pump.fun, Base, ETH, BSC) внутри HEX // 00:
    - Инсайдерский скоринг: PINNED VIP соло на любой сети, любой не-замученный тезис,
      консенсус 2+ трейдеров за 60 мин, или аномальный вход >= 1% LP & >= $1,500.
    - Гибридный визуал: Obsidian PNG-цитата (render_callout_quote_card) при наличии тезиса / авто-тезиса,
      свечной график для чистого консенсуса без текста.
    - Авто-репутация (Alpha Score) + детектор флипперов "Слово vs Дело" (sell >= 60% < 30m -> -2 rep + sound ON expose).
    - Закреплённая живая PNG-таблица LIVE TRADERS (обновление раз в 6ч + по кнопке).
    - Приватный PrivateInsiderHunter (строго D1 + DM владельцу).
    """

    CONSENSUS_WINDOW_SEC = 3600.0
    FLIPPER_WINDOW_SEC = 1800.0  # 30 мин
    FLIPPER_SELL_RATIO = 0.60
    BOARD_REFRESH_SEC = 6 * 3600.0
    REPRICE_INTERVAL_SEC = 15.0  # 15s tiered live ATH, caption & MC button engine
    PRIVATE_SYNC_SEC = 300.0  # 5 min (only if dirty)

    def __init__(self, pump_api_key: str = "") -> None:
        self.pump = PumpOfficialProvider(pump_api_key)
        self.insider_hunter = PrivateInsiderHunter()

        self.pinned_vips: set[str] = set()
        self.rep_summary: dict[str, dict[str, Any]] = {}
        self._hold_samples: dict[str, list[float]] = {}

        # (chain, ca_low) -> active callout state
        self.active_callouts: dict[tuple[str, str], dict[str, Any]] = {}
        # (chain, ca_low) -> { handle_low: { handle, buy_usd, ts, mcap, had_thesis, wallet } }
        self.recent_buys: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        # handle_low -> [{ chain, ca, symbol, usd, mcap, ts }] (rolling 30m rotation tracker)
        self.recent_sells: dict[str, list[dict[str, Any]]] = {}
        # Deduplication of exposed flippers: (chain, ca_low, handle_low)
        self._exposed_flippers: set[tuple[str, str, str]] = set()
        # Dedup of reconciled outcome keys
        self._reconciled_outcomes: set[str] = set()
        # CROWD TOP / EXIT-LIQ tracking: (chain, ca_low) -> { handle_low: { handle, ts, mcap } }
        self.late_kol_entries: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        self._crowd_top_alerted: dict[tuple[str, str], float] = {}

        self._last_board_mono: float = 0.0
        self._last_reprice_mono: float = 0.0
        self._last_private_sync_mono: float = 0.0
        self._dirty_rep: bool = False
        self._board_tabs_cache: dict[str, str] = {}
        self._board_file_ids: dict[str, str] = {}
        self._dossiers_cache: dict[str, str] = {}

    def seed_pinned_vips(self, fomo_dir: Any = None, cloud_pinned: list[str] | None = None) -> None:
        if cloud_pinned is not None and len(cloud_pinned) > 0:
            self.pinned_vips = {_norm_handle(h) for h in cloud_pinned if _norm_handle(h)}
            return
        seeded: set[str] = set()
        if fomo_dir is not None and getattr(fomo_dir, "by_handle", None):
            ranked = sorted(
                [
                    (h, p)
                    for h, p in fomo_dir.by_handle.items()
                    if isinstance(p, dict) and p.get("pnl_7d") is not None
                ],
                key=lambda kv: float(kv[1].get("pnl_7d") or 0.0),
                reverse=True,
            )
            for h, _ in ranked[:10]:
                seeded.add(_norm_handle(h))
        seeded.add("unipcs")
        if not seeded:
            seeded.update(SEED_PINNED_VIPS_FALLBACK)
        self.pinned_vips = seeded

    def toggle_pinned_vip(self, handle: str) -> bool:
        h = _norm_handle(handle)
        if not h:
            return False
        if h in self.pinned_vips:
            self.pinned_vips.discard(h)
            self._dirty_rep = True
            return False
        self.pinned_vips.add(h)
        self._dirty_rep = True
        return True

    def set_pinned_vips(self, handles: list[str]) -> None:
        cleaned = {_norm_handle(h) for h in handles if _norm_handle(h)}
        if not cleaned or cleaned == self.pinned_vips:
            return
        self.pinned_vips = cleaned
        self._dirty_rep = True

    def prune_fade_pinned_vips(self, trader_stats: Any) -> list[str]:
        """Evicts cross-chain fade handles from pinned_vips so Obsidian/thesis VIP stars stay honest."""
        if trader_stats is None or not hasattr(trader_stats, "is_cross_chain_fade") or not self.pinned_vips:
            return []
        keep: set[str] = set()
        removed: list[str] = []
        for h in sorted(self.pinned_vips):
            try:
                is_f = bool(trader_stats.is_cross_chain_fade(h))
            except Exception:
                is_f = False
            if is_f:
                removed.append(h)
            else:
                keep.add(h)
        if removed and keep:
            self.pinned_vips = keep
            self._dirty_rep = True
            logger.info("🧹 Evicted fade handle(s) from pinned_vips: %s", ", ".join(removed))
            return removed
        return []

    def _vip_wallet_to_handle(self, fomo_dir: Any) -> dict[str, str]:
        out: dict[str, str] = {}
        if fomo_dir is None or not getattr(fomo_dir, "by_handle", None):
            return out
        for h in self.pinned_vips:
            prof = fomo_dir.by_handle.get(h)
            if not isinstance(prof, dict):
                continue
            for k in ("solana", "evm"):
                w = str(prof.get(k) or "").strip().lower()
                if w:
                    out[w] = h
        return out

    def get_rep_info(self, handle: str) -> dict[str, Any]:
        h = _norm_handle(handle)
        rec = self.rep_summary.get(h)
        if not isinstance(rec, dict):
            return {"rep_sum": 0, "events_cnt": 0, "flipper_cnt": 0, "median_hold_min": 0.0}
        return rec

    def _record_rep_delta(self, handle: str, delta: int, reason: str, hold_min: float | None = None) -> None:
        h = _norm_handle(handle)
        if not h:
            return
        cur = self.rep_summary.setdefault(
            h,
            {"rep_sum": 0, "events_cnt": 0, "flipper_cnt": 0, "median_hold_min": 0.0},
        )
        cur["rep_sum"] = int(cur.get("rep_sum") or 0) + int(delta)
        cur["events_cnt"] = int(cur.get("events_cnt") or 0) + 1
        if reason == "thesis_flipper":
            cur["flipper_cnt"] = int(cur.get("flipper_cnt") or 0) + 1
        if hold_min is not None and hold_min > 0.0:
            samples = self._hold_samples.setdefault(h, [])
            samples.append(float(hold_min))
            if len(samples) > 30:
                del samples[:-30]
            cur["median_hold_min"] = round(float(statistics.median(samples)), 1)
        self._dirty_rep = True

    def is_auto_kicked(self, handle: str) -> bool:
        # Item #17: zero immunity for pinned_vips — performance rules apply equally to everyone.
        h = _norm_handle(handle)
        info = self.get_rep_info(h)
        return int(info.get("rep_sum") or 0) <= -4 or int(info.get("flipper_cnt") or 0) >= 2

    async def ensure_topic(self, client: httpx.AsyncClient, cfg: Any, group_ui: Any) -> int | None:
        if not group_ui or not getattr(group_ui, "group_chat_id", ""):
            return None
        topics = getattr(group_ui, "topics", None) or {}
        existing = int(topics.get(CALLOUTS_TOPIC_SLOT) or 0)
        if existing > 0:
            return existing
        tid = await group_ui.ensure_topic(client, cfg.telegram_bot_token, CALLOUTS_TOPIC_SLOT, CALLOUTS_TOPIC_TITLE)
        if tid:
            try:
                await group_ui.sync_to_github(client)
            except Exception as exc:
                logger.debug("sync_to_github after callouts topic error: %s", _redact_err(exc))
            logger.info("📣 Created topic %s (thread_id=%d)", CALLOUTS_TOPIC_TITLE, tid)
            return int(tid)
        logger.warning("Failed to create CALLOUTS topic — skipping fallback (combo retired)")
        return None

    async def bootstrap_from_cloud(self, client: httpx.AsyncClient, cloud_bridge: Any, fomo_dir: Any) -> None:
        cloud_pinned: list[str] | None = None
        if cloud_bridge is not None and cloud_bridge.is_enabled:
            state = await cloud_bridge.pull_private_state(client)
            if isinstance(state, dict) and state.get("ok"):
                self.insider_hunter.load_from_cloud_state(state)
                if isinstance(state.get("pinned_vips"), list):
                    cloud_pinned = state["pinned_vips"]
                rep_s = state.get("trader_rep_summary")
                if isinstance(rep_s, dict):
                    for k, v in rep_s.items():
                        if isinstance(v, dict):
                            self.rep_summary[_norm_handle(k)] = dict(v)
                logger.info(
                    "🕵️ Загружен приватный D1-стейт: %d insiders, %d co-buy links, %d rep records",
                    len(self.insider_hunter.insiders),
                    len(self.insider_hunter.co_buy_graph),
                    len(self.rep_summary),
                )
        self.seed_pinned_vips(fomo_dir=fomo_dir, cloud_pinned=cloud_pinned)

    def _target_thread_id(self, group_ui: Any) -> int | None:
        if not group_ui:
            return None
        topics = getattr(group_ui, "topics", None) or {}
        tid = int(topics.get(CALLOUTS_TOPIC_SLOT) or 0)
        return tid or None

    def _board_thread_id(self, group_ui: Any) -> int | None:
        """Routes the pinned LIVE TRADERS board to PULSE & DIGEST (falls back to CALLOUTS)."""
        if not group_ui:
            return None
        topics = getattr(group_ui, "topics", None) or {}
        tid = int(topics.get("digest") or 0)
        if tid > 0:
            return tid
        return self._target_thread_id(group_ui)

    def _build_callout_markup(
        self,
        chain: str,
        ca: str,
        handle: str,
        cur_mcap: float,
        entry_mcap: float,
        tx_hash: str = "",
        fomo_ref: str = "",
    ) -> dict[str, Any]:
        """v7 ultra-clean 1-row keyboard: [⚡ GMGN] [MC]."""
        _ = (handle, tx_hash, fomo_ref)
        ca_norm = _norm_ca(ca)
        mc_lbl = _fmt_usd(cur_mcap or entry_mcap) if (cur_mcap or entry_mcap) > 0 else "MC"
        mc_btn: dict[str, Any] = {"text": mc_lbl, "callback_data": f"ref:{ca_norm}"}
        if entry_mcap > 0 and cur_mcap > 0:
            ratio = cur_mcap / entry_mcap
            if ratio >= 1.2:
                mc_btn["text"] = f"{mc_lbl} ×{ratio:.1f}"
                mc_btn["style"] = "success"
            elif ratio >= 1.05:
                mc_btn["text"] = f"{mc_lbl} +{int(round((ratio - 1.0) * 100))}%"
                mc_btn["style"] = "success"
            elif ratio <= 0.95:
                mc_btn["text"] = f"{mc_lbl} {int(round((ratio - 1.0) * 100))}%"
                mc_btn["style"] = "danger"
        return {
            "inline_keyboard": [
                [
                    {"text": "⚡ GMGN", "url": _gmgn_url(chain, ca_norm)},
                    mc_btn,
                    {"text": "📌 Track", "callback_data": f"trk:{ca_norm}"},
                ]
            ]
        }

    def build_dossier_html(self, handle: str, trader_stats: Any = None, chain: str = "elysium") -> str:
        h = _norm_handle(handle)
        info = self.get_rep_info(h)
        rep_v = int(info.get("rep_sum") or 0)
        flips = int(info.get("flipper_cnt") or 0)
        hold_m = float(info.get("median_hold_min") or 0.0)
        calls, wins, avg_m = 0, 0, 0.0
        if trader_stats is not None:
            for ch_map in (
                getattr(trader_stats, "traders", {}),
                getattr(trader_stats, "sol_traders", {}),
                *((getattr(trader_stats, "evm_chain_traders", {}) or {}).values()),
            ):
                rec = ch_map.get(h) if isinstance(ch_map, dict) else None
                if isinstance(rec, dict):
                    calls += int(rec.get("calls") or rec.get("total_calls") or 0)
                    wins += int(rec.get("wins_2x") or 0)
                    am = float(rec.get("avg_mult") or 0.0)
                    if am > avg_m:
                        avg_m = am
        status_s = "⚠️ FLIPPER" if flips > 0 else ("★ PINNED VIP" if h in self.pinned_vips else "● OK")
        hold_s = f"{hold_m / 60.0:.1f}h" if hold_m >= 60.0 else (f"{int(round(hold_m))}m" if hold_m >= 1.0 else "—")
        avg_s = f"avg ×{avg_m:.1f} ({calls})" if (calls >= 8 and avg_m > 0.0) else f"{calls} calls"
        return (
            f"<blockquote><b>{html.escape(h)}</b> · {status_s}\n"
            f"Alpha Rep: <b>{rep_v:+d}</b> · Flips: <b>{flips}</b> · Hold: <b>{hold_s}</b>\n"
            f"Stats: {avg_s}</blockquote>"
        )

    def _extract_pair_context(
        self,
        pair: dict[str, Any] | None,
        mcap_val: float,
        liq_usd: float,
        now_ts: float,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "line": "",
            "age_str": "",
            "buys_h1_pct": None,
            "vol_h1": 0.0,
            "chg_h1": 0.0,
            "lp_mc_pct": 0.0,
        }
        bits: list[str] = []
        if isinstance(pair, dict):
            created_ms = pair.get("pairCreatedAt")
            try:
                if created_ms:
                    age_s = max(0.0, now_ts - (float(created_ms) / 1000.0))
                    if age_s < 3600.0:
                        age_s_lbl = f"{max(1, int(round(age_s / 60.0)))}m"
                    elif age_s < 48 * 3600.0:
                        age_s_lbl = f"{age_s / 3600.0:.1f}h"
                    else:
                        age_s_lbl = f"{int(round(age_s / 86400.0))}d"
                    out["age_str"] = age_s_lbl
                    bits.append(f"Age {age_s_lbl}")
            except (TypeError, ValueError):
                pass
            tx_h1 = (pair.get("txns") or {}).get("h1") or {}
            vol_h1_raw = (pair.get("volume") or {}).get("h1")
            chg_h1_raw = (pair.get("priceChange") or {}).get("h1")
            try:
                b1 = int(tx_h1.get("buys") or 0)
                s1 = int(tx_h1.get("sells") or 0)
                if (b1 + s1) >= 5:
                    bp = int(round((b1 / (b1 + s1)) * 100.0))
                    out["buys_h1_pct"] = bp
                    v1 = float(vol_h1_raw or 0.0)
                    out["vol_h1"] = v1
                    v1_s = f" ({_fmt_usd(v1)})" if v1 >= 1_000.0 else ""
                    bits.append(f"1h Buys {bp}%{v1_s}")
            except (TypeError, ValueError):
                pass
            try:
                out["chg_h1"] = float(chg_h1_raw or 0.0)
            except (TypeError, ValueError):
                pass
        if mcap_val > 0.0 and liq_usd > 0.0:
            lp_pct = (liq_usd / mcap_val) * 100.0
            out["lp_mc_pct"] = lp_pct
            bits.append(f"LP/MC {lp_pct:.0f}%")
        out["line"] = " · ".join(bits)
        return out

    def _compute_conviction_and_zone(
        self,
        handle: str,
        chain: str,
        usd_val: float,
        mcap_val: float,
        chg_h1: float,
        trader_stats: Any = None,
    ) -> tuple[str, str]:
        conv_tag = ""
        h_low = _norm_handle(handle)
        if usd_val >= 200.0 and trader_stats is not None and h_low:
            mp = trader_stats._traders_map_for(chain) if hasattr(trader_stats, "_traders_map_for") else {}
            tr = mp.get(h_low) if isinstance(mp, dict) else None
            if isinstance(tr, dict):
                tc = int(tr.get("total_calls") or tr.get("calls") or 0)
                sb = float(tr.get("sum_buy_usd") or 0.0)
                if tc >= 5 and sb > 0.0:
                    avg_b = sb / tc
                    if avg_b >= 100.0 and usd_val >= avg_b * 2.0:
                        conv_tag = f"{usd_val / avg_b:.1f}x AVG"
        zone_badge = ""
        if 0.0 < mcap_val < 100_000.0:
            zone_badge = "EARLY"
        elif mcap_val >= 5_000_000.0 or chg_h1 >= 200.0:
            zone_badge = "LATE"
        return conv_tag, zone_badge

    def get_recent_rotation(
        self,
        handle: str,
        *,
        exclude_ca: str,
        now_ts: float | None = None,
        window_sec: float = 1800.0,
    ) -> dict[str, Any] | None:
        h_low = _norm_handle(handle)
        if not h_low:
            return None
        ex_low = _norm_ca(exclude_ca).lower()
        now = float(now_ts if now_ts is not None else time.time())
        rows = self.recent_sells.get(h_low) or []
        fresh = [
            r
            for r in rows
            if isinstance(r, dict)
            and (now - float(r.get("ts") or 0.0)) <= window_sec
            and float(r.get("usd") or 0.0) >= 500.0
        ]
        if fresh:
            self.recent_sells[h_low] = fresh[-3:]
        else:
            self.recent_sells.pop(h_low, None)
            return None
        for r in reversed(fresh):
            if str(r.get("ca") or "").lower() != ex_low:
                return dict(r)
        return None

    def is_repeat_accum_buy(
        self,
        chain: str,
        ca: str,
        handle: str,
        *,
        usd_val: float,
        mcap_usd: float,
        now_ts: float | None = None,
    ) -> bool:
        h_low = _norm_handle(handle)
        if not h_low or usd_val < 400.0:
            return False
        ch_l = str(chain or "").strip().lower()
        ca_l = _norm_ca(ca).lower()
        b_map = self.recent_buys.get((ch_l, ca_l)) or {}
        prev = b_map.get(h_low)
        if not isinstance(prev, dict):
            return False
        now = float(now_ts if now_ts is not None else time.time())
        age_s = now - float(prev.get("ts") or 0.0)
        if age_s < 180.0 or age_s > 10800.0:
            return False
        prev_u = float(prev.get("buy_usd") or 0.0)
        min_tot = 800.0 if ch_l == "solana" else 1000.0
        if (prev_u + float(usd_val)) < min_tot:
            return False
        prev_mc = float(prev.get("mcap") or 0.0)
        if prev_mc > 0.0 and mcap_usd > 0.0 and mcap_usd < prev_mc * 0.70:
            return False
        return True

    def evaluate_trigger(
        self,
        *,
        chain: str,
        ca: str,
        handle: str,
        alert_type: str,
        usd_val: float,
        liq_usd: float,
        is_muted: bool,
        thesis_text: str = "",
        mcap_usd: float = 0.0,
        trader_class: str = "normal",
        already_alerted_in_main_feed: bool = False,
        is_confirmed_insider: bool = False,
        has_active_callout: bool = False,
        is_clean_swing: bool = False,
        is_repeat_accum: bool = False,
        rotated_from: dict[str, Any] | None = None,
    ) -> tuple[bool, bool, str, int]:
        """
        Insider scoring & anti-spam filter: returns (should_fire, sound_on, trigger_reason, co_buyers_count).
        """
        h_low = _norm_handle(handle)
        if not h_low or is_muted or self.is_auto_kicked(h_low):
            return (False, False, "", 0)
        try:
            from fomo_tracker import is_blocked_kol_handle
            if is_blocked_kol_handle(handle):
                return (False, False, "", 0)
        except Exception:
            pass
        is_vip = h_low in self.pinned_vips
        # Core vs Archive: late_kol never spams solo CALLOUTS cards (kept strictly for CROWD TOP + PrivateInsiderHunter)
        if trader_class == "late_kol" and not is_vip:
            key = (str(chain or "").lower(), _norm_ca(ca).lower())
            buyers = self.recent_buys.get(key) or {}
            now = time.time()
            fresh_buyers = {k: v for k, v in buyers.items() if (now - float(v.get("ts") or 0.0)) <= self.CONSENSUS_WINDOW_SEC}
            return (False, False, "", len(fresh_buyers))
        key = (str(chain or "").lower(), _norm_ca(ca).lower())
        buyers = self.recent_buys.get(key) or {}
        now = time.time()
        fresh_buyers = {k: v for k, v in buyers.items() if (now - float(v.get("ts") or 0.0)) <= self.CONSENSUS_WINDOW_SEC}
        co_cnt = len(fresh_buyers)

        if alert_type == "thesis" and thesis_text.strip():
            if _is_low_effort_callout_thesis(thesis_text, is_vip=is_vip):
                return (False, False, "", co_cnt)
            # v10: Keep thesis replies on active cards, require midcap/micro band + skin-in-the-game for NEW standalone thesis cards
            if not has_active_callout:
                if liq_usd <= 0.0 or liq_usd < 25_000.0:
                    return (False, False, "", co_cnt)
                if mcap_usd > 0.0 and not (50_000.0 <= mcap_usd <= 1_500_000.0):
                    return (False, False, "", co_cnt)
                if usd_val < 500.0:
                    return (False, False, "", co_cnt)
            return (True, is_vip, "vip_thesis" if is_vip else "thesis", max(1, co_cnt))
        if alert_type == "buy":
            # Fail-closed Dead-LP & microcap shield for NEW callout cards (zero VIP LP bypass!)
            ch_l_lp = str(chain or "").strip().lower()
            is_l2_co = ch_l_lp in ("xlayer", "x-layer", "ink")
            min_co_liq = 15_000.0 if is_l2_co else 25_000.0
            min_co_mc = 35_000.0 if is_l2_co else 55_000.0
            if not has_active_callout:
                if liq_usd <= 0.0 or liq_usd < min_co_liq:
                    return (False, False, "", co_cnt)
                if mcap_usd > 0.0 and mcap_usd < min_co_mc:
                    return (False, False, "", co_cnt)
            # v12.3 + v13.12: NEW CALLOUTS cards allow Thesis, Pinned VIP solo, Proven/Clean Swing solo,
            # whale rotation (sold >=$500 elsewhere within 30m -> bought here), and repeat accumulation.
            is_eligible_solo = is_vip or bool(is_clean_swing)
            if not is_eligible_solo:
                if has_active_callout and co_cnt >= 2:
                    return (True, False, "consensus", co_cnt)
                if not already_alerted_in_main_feed:
                    if rotated_from and liq_usd >= 35_000.0 and usd_val >= 600.0 and mcap_usd >= 55_000.0:
                        return (True, bool(usd_val >= 1000.0), "whale_rotation", max(1, co_cnt))
                    if is_repeat_accum and liq_usd >= 40_000.0 and usd_val >= 400.0 and mcap_usd >= 60_000.0:
                        return (True, bool(usd_val >= 1000.0), "smart_accum", max(1, co_cnt))
                return (False, False, "", co_cnt)
            if already_alerted_in_main_feed and not has_active_callout:
                return (False, False, "", co_cnt)
            ch_l = str(chain or "").strip().lower()
            if usd_val > 0.0:
                if is_vip:
                    if ch_l == "bsc":
                        min_solo = 600.0
                    else:
                        min_solo = 400.0 if mcap_usd > 100_000.0 else 300.0
                else:
                    if ch_l in ("bsc", "base", "ethereum", "xlayer", "ink"):
                        min_solo = 600.0
                    else:
                        min_solo = 500.0 if mcap_usd > 100_000.0 else 400.0
                if usd_val < min_solo:
                    return (False, False, "", co_cnt)
            if is_vip:
                return (True, True, "pinned_vip_solo", max(1, co_cnt))
            return (True, bool(usd_val >= 1000.0), "clean_swing_solo", max(1, co_cnt))
        return (False, False, "", co_cnt)

    def check_crowd_top(
        self,
        *,
        chain: str,
        ca: str,
        handle: str,
        trader_class: str,
        mcap_val: float,
        symbol: str,
        existing_entry_mcap: float = 0.0,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """
        Weaponizes late 1M+ KOLs as a free exit-liquidity / local top indicator:
        fires when >= 2 distinct late_kol traders pile in or post thesis within 60m
        on a coin already alerted/tracked by Core or Insiders.
        """
        if trader_class != "late_kol":
            return None
        now = float(now_ts or time.time())
        ch = str(chain or "").lower()
        ca_key = _norm_ca(ca).lower()
        pair_k = (ch, ca_key)
        last_ct = float(self._crowd_top_alerted.get(pair_k) or 0.0)
        if last_ct > 0.0 and (now - last_ct) < 6 * 3600.0:
            return None

        h_clean = str(handle or "").strip().lstrip("@")
        h_low = _norm_handle(h_clean)
        if not h_low:
            return None
        bucket = self.late_kol_entries.setdefault(pair_k, {})
        bucket = {k: v for k, v in bucket.items() if (now - float(v.get("ts") or 0.0)) <= 3600.0}
        bucket[h_low] = {"handle": h_clean, "ts": now, "mcap": float(mcap_val or 0.0)}
        self.late_kol_entries[pair_k] = bucket
        if len(self.late_kol_entries) > 500:
            old_k = next(iter(self.late_kol_entries))
            self.late_kol_entries.pop(old_k, None)

        active = self.active_callouts.get(pair_k)
        ref_entry_mc = float((active or {}).get("entry_mcap") or existing_entry_mcap or 0.0)
        if len(bucket) < 2 or ref_entry_mc <= 0.0:
            return None

        self._crowd_top_alerted[pair_k] = now
        late_mcaps = [float(v.get("mcap") or 0.0) for v in bucket.values() if float(v.get("mcap") or 0.0) > 0.0]
        avg_late_mc = (sum(late_mcaps) / len(late_mcaps)) if late_mcaps else float(mcap_val or 0.0)
        mult_vs_entry = (avg_late_mc / ref_entry_mc) if (ref_entry_mc > 0.0 and avg_late_mc > 0.0) else 0.0
        sym_ct = _resolve_symbol(symbol, active)
        if not sym_ct:
            return None
        return {
            "chain": ch,
            "ca": _norm_ca(ca),
            "symbol": sym_ct,
            "late_handles": [str(v["handle"]) for v in bucket.values()],
            "late_count": len(bucket),
            "avg_late_mcap": avg_late_mc,
            "entry_mcap": ref_entry_mc,
            "mult_vs_entry": mult_vs_entry,
            "card_msg_id": int((active or {}).get("msg_id") or 0),
        }

    def check_flipper_on_sell(
        self,
        *,
        chain: str,
        ca: str,
        handle: str,
        sell_usd: float,
        cur_mcap: float = 0.0,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """
        Accountability detector on sell:
        - thesis_flip: posted thesis & sold >=60% within <=30m -> -2 rep, +1 flipper_cnt, sound ON.
        - silent_flip: non-thesis lead caller sold >=60% within <=20m & PnL <15% -> -1 rep, sound ON.
        - lead_exit:   non-thesis lead caller sold >=60% within <=60m -> quiet if green, sound ON if <-15%.
        """
        now = float(now_ts or time.time())
        ch = str(chain or "").lower()
        ca_key = _norm_ca(ca).lower()
        h_low = _norm_handle(handle)
        exp_key = (ch, ca_key, h_low)
        if exp_key in self._exposed_flippers:
            return None
        b_map = self.recent_buys.get((ch, ca_key)) or {}
        entry = b_map.get(h_low)
        active = self.active_callouts.get((ch, ca_key))
        if not entry:
            return None
        had_thesis = bool(entry.get("had_thesis"))
        is_lead = bool(active and h_low == str(active.get("lead_handle") or "").lower())
        if not had_thesis and not is_lead:
            return None
        entry_ts = float(entry.get("ts") or 0.0)
        elapsed_s = now - entry_ts
        max_window = self.FLIPPER_WINDOW_SEC if had_thesis else 3600.0
        if elapsed_s < 0.0 or elapsed_s > max_window:
            return None
        entry_usd = float(entry.get("buy_usd") or 0.0)
        cum_sold = float(entry.get("sold_usd") or 0.0) + float(sell_usd or 0.0)
        entry["sold_usd"] = cum_sold
        if entry_usd <= 0.0:
            ratio = 1.0 if cum_sold >= 200.0 else 0.0
        else:
            ratio = cum_sold / entry_usd
        if ratio < self.FLIPPER_SELL_RATIO:
            return None

        self._exposed_flippers.add(exp_key)
        hold_min = max(1.0, elapsed_s / 60.0)
        entry_mc = float(entry.get("mcap") or (active or {}).get("entry_mcap") or 0.0)
        eff_cur_mc = cur_mcap if cur_mcap > 0.0 else float((active or {}).get("cur_mcap") or 0.0)
        has_pnl = bool(entry_mc > 0.0 and eff_cur_mc > 0.0)
        pnl_pct = ((eff_cur_mc - entry_mc) / entry_mc * 100.0) if has_pnl else 0.0

        if had_thesis:
            kind = "thesis_flip"
            sound_on = True
            self._record_rep_delta(h_low, -2, "thesis_flipper", hold_min=hold_min)
            if entry.get("wallet"):
                self.insider_hunter.prune_wallet(str(entry["wallet"]), reason="flipper")
        elif elapsed_s <= 1200.0 and has_pnl and pnl_pct < 15.0:
            kind = "silent_flip"
            sound_on = True
            self._record_rep_delta(h_low, -1, "silent_flip", hold_min=hold_min)
        else:
            kind = "lead_exit"
            sound_on = bool(has_pnl and pnl_pct < -15.0)

        return {
            "kind": kind,
            "sound_on": sound_on,
            "chain": ch,
            "ca": _norm_ca(ca),
            "handle": str(entry.get("handle") or handle),
            "sold_pct": min(100, int(round(ratio * 100.0))),
            "hold_min": int(round(hold_min)),
            "sell_usd": sell_usd,
            "entry_mcap": entry_mc,
            "cur_mcap": eff_cur_mc,
            "has_pnl": has_pnl,
            "pnl_pct": pnl_pct,
            "card_msg_id": int((active or {}).get("msg_id") or 0),
            "symbol": _resolve_symbol((active or {}).get("symbol") or "", active),
        }

    async def process_event(
        self,
        *,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        fomo_dir: Any,
        trader_stats: Any,
        alpha_hunter: Any,
        send_photo_fn: Callable[..., Awaitable[int | None]],
        send_text_fn: Callable[..., Awaitable[int | None]],
        chain: str,
        ca: str,
        symbol: str,
        handle: str,
        alert_type: str,
        usd_val: float = 0.0,
        mcap_val: float = 0.0,
        liq_usd: float = 0.0,
        thesis_text: str = "",
        wallet: str = "",
        tx_hash: str = "",
        pair: dict[str, Any] | None = None,
        is_migration: bool = False,
        is_muted: bool = False,
        sparkline_prices: list[float] | None = None,
        candlestick_png: bytes | None = None,
        dev_tag: str = "",
        trader_class: str = "normal",
        existing_tracked_mcap: float = 0.0,
        existing_reply_target: tuple[str, int, int | None] | None = None,
        creator_wallet: str = "",
        already_alerted_in_main_feed: bool = False,
        is_confirmed_insider: bool = False,
        sec_text: str = "",
        author_exited: bool = False,
        is_clean_swing: bool = False,
        whale_entry_mcap: float = 0.0,
        hold_60s_confirmed: bool = False,
    ) -> dict[str, Any] | None:
        ch = str(chain or "elysium").lower()
        ca_norm = _norm_ca(ca)
        ca_key = ca_norm.lower()
        h_clean = str(handle or "").strip().lstrip("@")
        h_low = _norm_handle(h_clean)
        if not ca_norm or not h_low:
            return None

        now = time.time()
        pair_k = (ch, ca_key)
        active_pre = self.active_callouts.get(pair_k)
        eff_symbol = _resolve_symbol(symbol, active_pre, pair)
        if isinstance(active_pre, dict) and eff_symbol and not _resolve_symbol(active_pre.get("symbol") or ""):
            active_pre["symbol"] = eff_symbol
        eff_mc_ref = mcap_val if mcap_val > 0.0 else float((active_pre or {}).get("cur_mcap") or (active_pre or {}).get("entry_mcap") or 0.0)
        eff_liq_ref = liq_usd if liq_usd > 0.0 else float((active_pre or {}).get("liq_usd") or (active_pre or {}).get("entry_liq") or 0.0)
        usd_val = _sanitize_buy_usd(usd_val, mcap_val=eff_mc_ref, liq_usd=eff_liq_ref)

        # Feed PrivateInsiderHunter: strictly pre-VIP front-runners (2-15m BEFORE VIP), zero public callers/copytraders!
        self.insider_hunter.set_public_exclusions(fomo_dir=fomo_dir, pinned_vips=self.pinned_vips)
        vip_wallets_set = set(self._vip_wallet_to_handle(fomo_dir).keys())
        if alert_type in ("buy", "thesis") and h_low in self.pinned_vips:
            pre_matches = self.insider_hunter.record_vip_buy(ch, ca_norm, h_low, wallet, ts=now)
            # Item #18 P0: run Helius funder tracing in background so VIP alerts NEVER block 5-30s!
            if pre_matches:
                vip_w_map_bg = self._vip_wallet_to_handle(fomo_dir)
                helius_key_bg = getattr(cfg, "helius_api_key", "")
                for cand in pre_matches[:4]:
                    cand_w = str(cand["wallet"])
                    _bg_t = asyncio.create_task(
                        self.insider_hunter.maybe_trace_and_promote(
                            client,
                            wallet=cand_w,
                            helius_api_key=helius_key_bg,
                            alpha_hunter=alpha_hunter,
                            vip_wallet_to_handle=vip_w_map_bg,
                            on_owner_notify=None,
                        )
                    )
                    _bg_t.add_done_callback(lambda _t: None)
        elif alert_type == "buy" and wallet:
            self.insider_hunter.observe_non_vip_buy(
                chain=ch,
                ca=ca_norm,
                wallet=wallet,
                handle=h_clean,
                mcap_usd=mcap_val,
                pinned_vips=self.pinned_vips,
                vip_wallets=vip_wallets_set,
                ts=now,
            )

        # Flipper check on sell + rolling rotation tracker
        if alert_type == "sell":
            if not is_muted and not self.is_auto_kicked(h_low) and trader_class != "late_kol" and usd_val >= 500.0:
                s_rows = [
                    r for r in (self.recent_sells.get(h_low) or [])
                    if isinstance(r, dict) and (now - float(r.get("ts") or 0.0)) <= 1800.0
                ]
                s_rows.append(
                    {
                        "chain": ch,
                        "ca": ca_key,
                        "symbol": eff_symbol or "TOKEN",
                        "usd": round(float(usd_val), 2),
                        "mcap": round(float(mcap_val or 0.0), 2),
                        "ts": round(now, 1),
                    }
                )
                self.recent_sells[h_low] = s_rows[-3:]
                if len(self.recent_sells) > 200:
                    old_sh = next(iter(self.recent_sells))
                    self.recent_sells.pop(old_sh, None)
            expose = self.check_flipper_on_sell(
                chain=ch,
                ca=ca_norm,
                handle=h_clean,
                sell_usd=usd_val,
                cur_mcap=mcap_val,
                now_ts=now,
            )
            if expose and group_ui and getattr(group_ui, "group_chat_id", ""):
                active_ex = self.active_callouts.get(pair_k) or {}
                card_age_ex = (now - float(active_ex.get("entry_ts") or now)) if active_ex.get("entry_ts") else 0.0
                if card_age_ex > 12 * 3600.0:
                    return expose
                tid = self._target_thread_id(group_ui)
                ex_sym = _resolve_symbol(expose.get("symbol") or "", active_ex, pair)
                if tid and ex_sym:
                    pnl_s = f"{expose['pnl_pct']:+.0f}%" if (expose["entry_mcap"] > 0 and expose["cur_mcap"] > 0) else "—"
                    mc_s = _fmt_usd(expose["cur_mcap"]) if expose["cur_mcap"] > 0 else "—"
                    kind_e = str(expose.get("kind") or "thesis_flip")
                    ex_buyer_html = _buyer_links_html(expose["handle"], fomo_dir=fomo_dir, wallet=wallet, chain=ch, bold_handle=True)
                    gmgn_u = html.escape(format_gmgn_token_url(ch, ca_norm), quote=True)
                    sym_lnk = f'<a href="{gmgn_u}"><b>${html.escape(ex_sym)}</b></a>'
                    if kind_e in ("silent_flip", "thesis_flip"):
                        txt = f"🚨 <b>JEETED</b> · {sym_lnk} · {ex_buyer_html} sold <code>{expose['sold_pct']}% ({_fmt_usd(expose['sell_usd'])})</code> in <code>{expose['hold_min']}m</code> · MC <code>{mc_s}</code> ({pnl_s})"
                    else:
                        txt = f"🚪 <b>OUT</b> · {sym_lnk} · {ex_buyer_html} sold <code>{expose['sold_pct']}% ({_fmt_usd(expose['sell_usd'])})</code> after <code>{expose['hold_min']}m</code> · MC <code>{mc_s}</code> ({pnl_s})"
                    is_loud_ex = bool(expose.get("sound_on", True)) and card_age_ex <= 4 * 3600.0
                    await send_text_fn(
                        client,
                        cfg,
                        txt,
                        chat_id=group_ui.group_chat_id,
                        message_thread_id=tid,
                        reply_to_message_id=expose["card_msg_id"] or None,
                        disable_notification=not is_loud_ex,
                    )
            return expose

        # Check repeat accumulation & rotation BEFORE overwriting recent_buys[pair_k][h_low]
        is_repeat_accum_ev = (
            alert_type == "buy"
            and not is_muted
            and not self.is_auto_kicked(h_low)
            and trader_class != "late_kol"
            and self.is_repeat_accum_buy(ch, ca_norm, h_clean, usd_val=usd_val, mcap_usd=mcap_val, now_ts=now)
        )
        rotated_from_ev = (
            self.get_recent_rotation(h_clean, exclude_ca=ca_norm, now_ts=now)
            if (alert_type == "buy" and not is_muted and not self.is_auto_kicked(h_low) and trader_class != "late_kol")
            else None
        )

        # Record buy/thesis activity
        b_map = self.recent_buys.setdefault(pair_k, {})
        prev_entry = b_map.get(h_low)
        is_dip_add = False
        active = self.active_callouts.get(pair_k)
        if active and mcap_val > 0.0:
            peak_mc = max(float(active.get("peak_mcap") or 0.0), float(active.get("entry_mcap") or 0.0))
            if peak_mc > 0.0 and mcap_val <= peak_mc * 0.75 and alert_type == "buy":
                is_dip_add = True
            if mcap_val > 0.0 and is_sane_mcap_for_liq(mcap_val, eff_liq_ref):
                active["cur_mcap"] = mcap_val
                ok_pk_ev, conf_mc_ev = confirm_peak_mcap_tick(
                    active, mcap_val, float(active.get("entry_mcap") or mcap_val), eff_liq_ref, min_liq=3_000.0
                )
                if ok_pk_ev and conf_mc_ev > float(active.get("peak_mcap") or 0.0):
                    active["peak_mcap"] = conf_mc_ev
        prev_in_window = bool(prev_entry and (now - float(prev_entry.get("ts") or 0.0)) <= self.FLIPPER_WINDOW_SEC)
        new_buy_usd = (float(prev_entry.get("buy_usd") or 0.0) + usd_val) if prev_in_window else usd_val
        b_map[h_low] = {
            "handle": h_clean,
            "buy_usd": new_buy_usd,
            "sold_usd": float(prev_entry.get("sold_usd") or 0.0) if prev_in_window else 0.0,
            "ts": float(prev_entry.get("ts") or now) if prev_in_window else now,
            "mcap": mcap_val or float((prev_entry or {}).get("mcap") or 0.0),
            "had_thesis": bool(thesis_text.strip()) or bool(prev_in_window and prev_entry.get("had_thesis")),
            "wallet": wallet or str((prev_entry or {}).get("wallet") or ""),
        }
        if len(self.recent_buys) > 600:
            old_k = next(iter(self.recent_buys))
            self.recent_buys.pop(old_k, None)

        # CROWD TOP / EXIT-LIQ check (late 1M+ KOLs piling into our Core/Insider token)
        ct_res = self.check_crowd_top(
            chain=ch,
            ca=ca_norm,
            handle=h_clean,
            trader_class=trader_class,
            mcap_val=mcap_val,
            symbol=symbol,
            existing_entry_mcap=existing_tracked_mcap,
            now_ts=now,
        )
        if ct_res and group_ui and getattr(group_ui, "group_chat_id", ""):
            t_chat_ct = str(group_ui.group_chat_id)
            t_tid_ct = self._target_thread_id(group_ui)
            t_reply_ct = ct_res["card_msg_id"] or None
            if not t_reply_ct and existing_reply_target:
                t_chat_ct, t_reply_ct, t_tid_ct = existing_reply_target
            if t_tid_ct:
                handles_s = " · ".join(
                    _buyer_links_html(x, fomo_dir=fomo_dir, chain=ch, bold_handle=False)
                    for x in ct_res["late_handles"][:4]
                )
                mult_s = f" (<b>×{ct_res['mult_vs_entry']:.1f}</b> from entry)" if ct_res["mult_vs_entry"] > 0 else ""
                gmgn_ct_u = html.escape(format_gmgn_token_url(ch, ca_norm), quote=True)
                ct_txt = (
                    f'🚨 <b>CROWD TOP · EXIT-LIQ WARNING</b> · <a href="{gmgn_ct_u}"><b>${html.escape(ct_res["symbol"])}</b></a>\n'
                    f"↳ <b>{ct_res['late_count']} late KOLs</b> in 60m: {handles_s} · "
                    f"<code>{_fmt_usd(ct_res['entry_mcap'])} → {_fmt_usd(ct_res['avg_late_mcap'])}</code>{mult_s}"
                )
                await send_text_fn(
                    client,
                    cfg,
                    ct_txt,
                    chat_id=t_chat_ct,
                    message_thread_id=t_tid_ct,
                    reply_to_message_id=t_reply_ct,
                    disable_notification=False,
                )
                return {
                    "action": "crowd_top",
                    "crowd_top": True,
                    "symbol": ct_res["symbol"],
                    "ca": ca_norm,
                    "chain": ch,
                    "late_count": ct_res["late_count"],
                    "entry_mcap": ct_res["entry_mcap"],
                    "avg_late_mcap": ct_res["avg_late_mcap"],
                    "mult_vs_entry": ct_res["mult_vs_entry"],
                }

        # GROWING INTEREST ($50K / $100K / $250K+ cumulative whale load on active callout)
        if active and int(active.get("msg_id") or 0) > 0 and alert_type == "buy" and usd_val >= 100.0:
            em_gi = float(active.get("entry_mcap") or 0.0)
            now_mc_gi = mcap_val if mcap_val > 0.0 else float(active.get("cur_mcap") or em_gi)
            eff_liq_gi = liq_usd if liq_usd > 0.0 else float(active.get("liq_usd") or active.get("entry_liq") or 0.0)
            b_usd_map = _sanitize_buyers_usd_map(active.get("buyers_usd"), mcap_val=now_mc_gi or em_gi, liq_usd=eff_liq_gi)
            active["buyers_usd"] = b_usd_map
            b_usd_map[h_low] = max(float(b_usd_map.get(h_low) or 0.0), float(usd_val))
            total_loaded = sum(float(v or 0.0) for v in b_usd_map.values())
            g_marks = active.setdefault("growing_marks", set())
            crossed = [m for m in (50_000, 100_000, 250_000) if total_loaded >= m and m not in g_marks]
            sane_gi_tot = eff_liq_gi <= 0.0 or total_loaded <= max(500_000.0, eff_liq_gi * 2.5)
            if eff_symbol and len(b_usd_map) >= 2 and now_mc_gi > 0.0 and sane_gi_tot and crossed and group_ui and getattr(group_ui, "group_chat_id", ""):
                top_ms = max(crossed)
                for cm in crossed:
                    g_marks.add(cm)
                tid_gi = self._target_thread_id(group_ui)
                if tid_gi:
                    ms_lbl = f"${int(top_ms // 1000)}K LOADED"
                    top_b = sorted(b_usd_map.items(), key=lambda kv: kv[1], reverse=True)[:4]
                    b_str = " · ".join(
                        f"{_buyer_links_html(bh, fomo_dir=fomo_dir, wallet=str((b_map.get(bh) or {}).get('wallet') or ''), chain=ch, bold_handle=False)} {_fmt_usd(bu)}"
                        for bh, bu in top_b
                    )
                    gmgn_gi_u = html.escape(format_gmgn_token_url(ch, ca_norm), quote=True)
                    gi_txt = (
                        f'🔥 <b>GROWING INTEREST · {ms_lbl}</b> · <a href="{gmgn_gi_u}"><b>${html.escape(eff_symbol)}</b></a> · '
                        f'<code>{_fmt_usd(total_loaded)}</code> ({len(b_usd_map)} whales)\n'
                        f'↳ {b_str} · <code>{_fmt_usd(em_gi)} → {_fmt_usd(now_mc_gi)}</code>'
                    )
                    await send_text_fn(
                        client,
                        cfg,
                        gi_txt,
                        chat_id=group_ui.group_chat_id,
                        message_thread_id=tid_gi,
                        reply_to_message_id=int(active["msg_id"]),
                        disable_notification=False,
                    )
                    return {
                        "action": "growing_interest",
                        "growing_milestone": top_ms,
                        "total_loaded": total_loaded,
                        "symbol": eff_symbol,
                        "ca": ca_norm,
                        "chain": ch,
                        "whales_count": len(b_usd_map),
                        "entry_mcap": em_gi,
                        "cur_mcap": now_mc_gi,
                    }

        has_active_callout_card = bool(active and int(active.get("msg_id") or 0) > 0)
        should_fire, sound_on, reason, co_cnt = self.evaluate_trigger(
            chain=ch,
            ca=ca_norm,
            handle=h_clean,
            alert_type=alert_type,
            usd_val=usd_val,
            liq_usd=liq_usd,
            is_muted=is_muted,
            thesis_text=thesis_text,
            mcap_usd=mcap_val,
            trader_class=trader_class,
            already_alerted_in_main_feed=(already_alerted_in_main_feed and not has_active_callout_card),
            is_confirmed_insider=is_confirmed_insider,
            has_active_callout=has_active_callout_card,
            is_clean_swing=is_clean_swing,
            is_repeat_accum=is_repeat_accum_ev,
            rotated_from=rotated_from_ev,
        )
        if not should_fire or not group_ui or not getattr(group_ui, "group_chat_id", ""):
            return None
        tid = self._target_thread_id(group_ui)
        if not tid:
            return None

        # Check serial rugger dev shield (strictly against deployer/creator wallet — zero VIP bypass!)
        rugger_meta = None
        if alpha_hunter is not None and creator_wallet and hasattr(alpha_hunter, "get_rugger_dev"):
            rugger_meta = alpha_hunter.get_rugger_dev(creator_wallet, min_rugs=1)
        if rugger_meta is not None:
            return None

        # Check if any confirmed/promoted stealth insider touched this token
        stealth_insider_hit = False
        for ins_rec in self.insider_hunter.insiders.values():
            if not (ins_rec.get("is_confirmed_alt") or ins_rec.get("status") == "promoted"):
                continue
            wins_l = ins_rec.get("runner_wins") or []
            if any(_norm_ca(w.get("ca") or "").lower() == ca_key for w in wins_l if isinstance(w, dict)):
                stealth_insider_hit = True
                break
        if not stealth_insider_hit:
            for g_rec in self.insider_hunter.co_buy_graph.values():
                if ca_key in (g_rec.get("tokens") or []) and int(g_rec.get("hits") or 0) >= 2:
                    stealth_insider_hit = True
                    break

        is_pump = _is_pump_token(ca_norm, pair=pair, is_migration=is_migration)
        src_badge = "FOMO + PUMP" if (is_pump and thesis_text) else ("PUMP" if is_pump else "FOMO")
        ch_badge = CHAIN_BADGES.get(ch, ch.upper())
        if is_pump and ch == "solana":
            ch_badge = "SOL · pump"

        # UPDATE reply if card already exists in CALLOUTS
        if active and int(active.get("msg_id") or 0) > 0:
            if not eff_symbol:
                return None
            is_new_thesis = alert_type == "thesis" and bool(thesis_text.strip())
            is_new_buyer = h_low not in (active.get("buyers") or set())
            upd_cd = active.setdefault("update_cd", {})
            if not is_dip_add and not is_new_thesis:
                if usd_val < 500.0:
                    return None
                if (now - float(upd_cd.get(h_low) or 0.0)) < 1200.0:
                    return None
            upd_cd[h_low] = now
            em = float(active.get("entry_mcap") or 0.0)
            now_mc = mcap_val if mcap_val > 0.0 else float(active.get("cur_mcap") or em)
            pnl_s = f"{((now_mc - em) / em * 100.0):+.0f}%" if (em > 0.0 and now_mc > 0.0) else "—"
            if is_dip_add:
                tag_lbl = "💎 CONVICTION DIP ADD"
            elif is_new_thesis:
                tag_lbl = "NEW THESIS"
            elif is_new_buyer:
                active.setdefault("buyers", set()).add(h_low)
                tag_lbl = f"+1 whale ({len(active['buyers'])} total)"
            else:
                tag_lbl = "ADDED"
            upd_buyer_html = _buyer_links_html(h_clean, fomo_dir=fomo_dir, wallet=wallet, chain=ch, bold_handle=True)
            gmgn_upd_u = html.escape(format_gmgn_token_url(ch, ca_norm), quote=True)
            peak_mc_upd = max(float(active.get("peak_mcap") or 0.0), now_mc, em)
            ath_part = ""
            if em > 0.0 and peak_mc_upd > max(now_mc * 1.05, em * 1.15):
                ath_part = f" · ATH <code>{_fmt_usd(peak_mc_upd)}</code> (×{peak_mc_upd / em:.1f})"
            upd_lines = [
                f'<b>UPDATE</b> · <a href="{gmgn_upd_u}"><b>${html.escape(eff_symbol)}</b></a> · <i>{tag_lbl}</i>',
                f"↳ {upd_buyer_html}" + (f" · <b>{_fmt_usd(usd_val)}</b>" if usd_val >= 100 else "")
                + f" · MC <code>{_fmt_usd(now_mc)}</code> ({pnl_s}){ath_part}",
            ]
            if stealth_insider_hit:
                upd_lines.append("🕵️ <b>STEALTH INSIDER CO-BUY</b>")
            if thesis_text.strip():
                q_upd = format_thesis_quote_block(thesis_text)
                if q_upd:
                    upd_lines.append(q_upd)
            silent_upd = (not is_dip_add) and (not (reason == "consensus" and is_new_buyer))
            await send_text_fn(
                client,
                cfg,
                "\n".join(upd_lines),
                chat_id=group_ui.group_chat_id,
                message_thread_id=tid,
                reply_to_message_id=int(active["msg_id"]),
                disable_notification=silent_upd,
            )
            return {"action": "update", "reason": reason}

        # First callout card for (chain, ca)
        if not eff_symbol:
            return None
        rep_info = self.get_rep_info(h_clean)
        rep_v = int(rep_info.get("rep_sum") or 0)
        flips_cnt = int(rep_info.get("flipper_cnt") or 0)
        is_vip = h_low in self.pinned_vips
        is_flip = flips_cnt > 0
        calls_c, avg_m = 0, 0.0
        if trader_stats is not None:
            mp = trader_stats._traders_map_for(ch) if hasattr(trader_stats, "_traders_map_for") else {}
            tr_r = mp.get(h_low) if isinstance(mp, dict) else None
            if isinstance(tr_r, dict):
                calls_c = int(tr_r.get("calls") or tr_r.get("total_calls") or 0)
                avg_m = float(tr_r.get("avg_mult") or 0.0)

        real_quote = re.sub(r"https?://\S+", "", thesis_text.strip()).strip()
        is_real_quote = bool(real_quote)
        auto_summary = self.pump.build_onchain_auto_thesis(
            symbol=eff_symbol,
            chain=ch,
            buy_usd=usd_val,
            liq_usd=liq_usd,
            mcap_usd=mcap_val,
            co_buyers_cnt=co_cnt,
            is_pump=is_pump,
            is_migration=is_migration,
            avg_mult=avg_m,
            calls_count=calls_c,
            is_pinned_vip=is_vip,
            dev_tag=dev_tag,
        )

        ctx_info = self._extract_pair_context(pair, mcap_val, liq_usd, now)
        conv_tag, zone_badge = self._compute_conviction_and_zone(
            h_clean, ch, usd_val, mcap_val, float(ctx_info.get("chg_h1") or 0.0), trader_stats=trader_stats
        )

        # v7: Real candlestick chart ONLY — send clean text when no candles exist (no quote PNG splash).
        photo_bytes: bytes | None = candlestick_png
        used_quote_card = False

        fresh_buyers_map: dict[str, dict[str, Any]] = {
            k: v
            for k, v in (self.recent_buys.get(pair_k) or {}).items()
            if (now - float(v.get("ts") or 0.0)) <= self.CONSENSUS_WINDOW_SEC
        }
        all_buyer_keys: set[str] = set(fresh_buyers_map.keys()) | {h_low}
        all_buyers_usd: dict[str, float] = {
            k: float(v.get("buy_usd") or 0.0)
            for k, v in fresh_buyers_map.items()
            if float(v.get("buy_usd") or 0.0) >= 100.0
        }
        if usd_val >= 100.0:
            all_buyers_usd[h_low] = max(float(all_buyers_usd.get(h_low) or 0.0), float(usd_val))
        all_buyers_usd = _sanitize_buyers_usd_map(all_buyers_usd, mcap_val=mcap_val, liq_usd=liq_usd)

        reason_meta = {
            "vip_thesis": "★ <b>VIP THESIS</b>",
            "thesis": "💬 <b>THESIS</b>",
            "pinned_vip_solo": "★ <b>VIP</b>",
            "clean_swing_solo": "🎯 <b>PROVEN</b>",
            "smart_accum": "🔁 <b>SMART ACCUM</b>",
            "whale_rotation": "🔄 <b>WHALE ROTATION</b>",
        }
        r_badge = reason_meta.get(reason, "<b>SIGNAL</b>")
        extra_co_tags: list[str] = []
        if is_migration:
            extra_co_tags.append("💎 DEX PAID" if (pair and is_pump) else "FLOW")
        if is_confirmed_insider or stealth_insider_hit:
            extra_co_tags.append("🕵️ INSIDER")
        if zone_badge == "LATE":
            extra_co_tags.append("⚠️ LATE")
        co_tags = cap_header_tags(ch_badge, extra_co_tags, max_extra=2)
        extra_co_list = co_tags[1:]
        extra_co_s = f" <i>({' · '.join(extra_co_list)})</i>" if extra_co_list else ""
        header_line = f"{r_badge} · <b>${html.escape(eff_symbol)}</b> · <code>{html.escape(ch_badge)}</code>{extra_co_s}"

        rep_part = " · ⚠️ FLIPPER" if is_flip else (f" · Rep {rep_v:+d}" if rep_v != 0 else "")
        conv_part = f" · 🔥 <b>{html.escape(conv_tag)}</b>" if conv_tag else ""
        if author_exited:
            sitg_part = " · 🚪 <b>exited</b>"
        elif usd_val >= 100.0:
            sitg_part = f" · <b>+{_fmt_usd(usd_val)}</b>"
        elif is_real_quote:
            sitg_part = " · <i>no buy tracked</i>"
        else:
            sitg_part = ""
        lead_links = _buyer_links_html(h_clean, fomo_dir=fomo_dir, wallet=wallet, chain=ch, bold_handle=True, token_ca=ca_norm)
        edge_b = (
            trader_stats.format_trader_edge_badge(h_clean, chain_id=ch, buy_usd=float(usd_val or 0.0))
            if (trader_stats is not None and hasattr(trader_stats, "format_trader_edge_badge"))
            else ""
        )
        edge_part = f" · <i>({html.escape(edge_b)})</i>" if edge_b else ""
        trader_line = f"↳ {lead_links}{edge_part}{sitg_part}{rep_part}{conv_part}"

        is_combo_co = len(all_buyer_keys) >= 2 and not is_real_quote
        cap_lines: list[str] = [header_line]
        if not is_combo_co:
            cap_lines.append(trader_line)
        if reason == "whale_rotation" and isinstance(rotated_from_ev, dict):
            r_sym = html.escape(str(rotated_from_ev.get("symbol") or "TOKEN"))
            r_usd = float(rotated_from_ev.get("usd") or 0.0)
            cap_lines.append(f"↳ Rotated from <b>${r_sym}</b> (<code>{_fmt_usd(r_usd)}</code>)")
        if is_real_quote:
            q_blk = format_thesis_quote_block(real_quote)
            if q_blk:
                cap_lines.append(q_blk)
        if len(all_buyer_keys) >= 2:
            ranked_fb = sorted(
                fresh_buyers_map.items(),
                key=lambda kv: float(kv[1].get("buy_usd") or 0.0),
                reverse=True,
            )[:5]
            fb_parts: list[str] = []
            tot_fb_u = sum(float(v.get("buy_usd") or 0.0) for _, v in ranked_fb)
            lead_co_k = h_low if any(bk == h_low for bk, _ in ranked_fb) else (ranked_fb[0][0] if ranked_fb else "")
            for bk, bv in ranked_fb:
                bh_disp = str(bv.get("handle") or bk)
                bw = str(bv.get("wallet") or "")
                bu = float(bv.get("buy_usd") or 0.0)
                is_lead_co = (bk == lead_co_k) and not is_real_quote
                b_lnk = _buyer_links_html(
                    bh_disp,
                    fomo_dir=fomo_dir,
                    wallet=bw,
                    chain=ch,
                    bold_handle=is_lead_co,
                    include_wallet_links=is_lead_co,
                    token_ca=ca_norm,
                )
                fb_parts.append(f"{b_lnk} {_fmt_usd(bu)}" if bu >= 100.0 else b_lnk)
            tot_lbl = f" · {_fmt_usd(tot_fb_u)}" if tot_fb_u >= 100.0 else ""
            cap_lines.append(f"↳ <b>{len(all_buyer_keys)} in{tot_lbl}:</b> " + " · ".join(fb_parts))
        if is_real_quote and flips_cnt >= 2 and 0.0 < mcap_val < 2_000_000.0:
            cap_lines.append(f"🚨 <b>Quick-flip warning</b> <i>({html.escape(h_clean)} flipped {flips_cnt}x)</i>")
        if rugger_meta is not None:
            cap_lines.append(f"🚨 <b>Serial rugger</b> <i>({int(rugger_meta.get('count') or 2)} rugs)</i>")
        if stealth_insider_hit:
            cap_lines.append("🕵️ <b>Stealth insider co-buy</b>")

        if isinstance(pair, dict):
            age_m_co = _extract_pair_age_min(pair)
            buys_co, sells_co, bpct_co = extract_buys_sells(pair, age_m_co)
            vol_h1_co = (pair.get("volume") or {}).get("h1")
            vol_m5_co = (pair.get("volume") or {}).get("m5")
            pc_m5_co = (pair.get("priceChange") or {}).get("m5")
            pc_h1_co = (pair.get("priceChange") or {}).get("h1")
            if alert_type == "buy" and mcap_val > 0.0:
                co_setup_lbl = "pinned_vip_solo" if is_vip else ("clean_swing_solo" if is_clean_swing else "combo")
                co_conv_line = format_conviction_entry_line(
                    evaluate_conviction_entry_badge(
                        setup=co_setup_lbl,
                        mcap_val=mcap_val,
                        liq_usd=liq_usd,
                        best_pair=pair,
                        whale_entry_mcap=(whale_entry_mcap if whale_entry_mcap > 0.0 else mcap_val),
                        hold_60s_confirmed=hold_60s_confirmed,
                        whale_count=max(1, len(all_buyer_keys)),
                        proven_count=(1 if (is_vip or is_clean_swing) else 0),
                    )
                )
                if co_conv_line:
                    cap_lines.append(co_conv_line)
            cap_lines.append(
                build_metrics_blockquote(
                    mcap_val or None,
                    liq_usd or None,
                    vol_h1_co,
                    pc_m5_co,
                    pc_h1_co,
                    age_m_co,
                    sec_text=sec_text,
                    buys=buys_co,
                    sells=sells_co,
                    buys_pct=bpct_co,
                    vol_m5=vol_m5_co,
                    catalyst="",
                )
            )
            links_co = extract_links({}, pair)
            if links_co.get("twitter") and not await verify_twitter_url(client, links_co["twitter"]):
                links_co.pop("twitter", None)
            soc_co = format_socials_inline(links_co)
            if soc_co:
                cap_lines.append(soc_co)
        else:
            fallback_bq: list[str] = [
                f"<b>MC</b> <code>{_fmt_usd(mcap_val)}</code> · <b>Liq</b> <code>{_fmt_usd(liq_usd)}</code>"
            ]
            fb_risk = extract_risk_flags(sec_text)
            if fb_risk:
                fallback_bq.append(f"<code>{html.escape(fb_risk)}</code>")
            cap_lines.append("<blockquote>" + "\n".join(fallback_bq) + "</blockquote>")
        cap_lines.append(f"<code>{html.escape(ca_norm)}</code>")
        is_photo_sent = photo_bytes is not None
        caption = _trim_caption_html("\n".join(cap_lines), limit=(1000 if is_photo_sent else 3800))

        markup = self._build_callout_markup(
            ch,
            ca_norm,
            h_clean,
            mcap_val,
            mcap_val,
            tx_hash=tx_hash,
            fomo_ref=str(getattr(group_ui, "fomo_ref", "") or ""),
        )
        if is_photo_sent:
            msg_id = await send_photo_fn(
                client,
                cfg,
                photo_bytes,
                caption,
                reply_markup=markup,
                chat_id=group_ui.group_chat_id,
                message_thread_id=tid,
                disable_notification=not sound_on,
            )
        else:
            msg_id = await send_text_fn(
                client,
                cfg,
                caption,
                reply_markup=markup,
                chat_id=group_ui.group_chat_id,
                message_thread_id=tid,
                disable_notification=not sound_on,
            )
        if msg_id:
            self.active_callouts[pair_k] = {
                "msg_id": int(msg_id),
                "chat_id": str(group_ui.group_chat_id),
                "symbol": eff_symbol,
                "chain": ch,
                "ca": ca_norm,
                "entry_mcap": mcap_val,
                "cur_mcap": mcap_val,
                "peak_mcap": mcap_val,
                "entry_liq": liq_usd,
                "liq_usd": liq_usd,
                "buy_usd": usd_val,
                "entry_ts": now,
                "last_reprice_mult": 1.0,
                "reprice_marks": set(),
                "lead_handle": h_low,
                "lead_display": h_clean,
                "lead_wallet": _resolve_buyer_wallet(h_clean, fomo_dir=fomo_dir, wallet=wallet, chain=ch),
                "ch_badge": ch_badge,
                "src_badge": src_badge,
                "quote_text": real_quote if is_real_quote else auto_summary,
                "caption": caption,
                "is_real_quote": is_real_quote,
                "used_quote_card": used_quote_card,
                "is_photo": is_photo_sent,
                "is_vip": is_vip,
                "is_flip": is_flip,
                "rep_v": rep_v,
                "avg_m": avg_m,
                "calls_c": calls_c,
                "tx_hash": tx_hash,
                "buyers": all_buyer_keys,
                "buyers_usd": all_buyers_usd,
                "growing_marks": set(),
                "milestone_replies": set(),
                "rug_notified": False,
                "zone_badge": zone_badge,
                "conv_tag": conv_tag,
            }
            self._dossiers_cache[h_low] = self.build_dossier_html(h_clean, trader_stats=trader_stats, chain=ch)
            return {
                "action": "card",
                "msg_id": int(msg_id),
                "chat_id": str(group_ui.group_chat_id),
                "thread_id": int(tid),
                "ca": ca_norm,
                "chain": ch,
                "handle": h_low,
                "entry_mcap": mcap_val,
                "caption": caption,
                "markup": markup,
                "is_photo": is_photo_sent,
                "dossier_html": self._dossiers_cache[h_low],
                "reason": reason,
                "co_cnt": len(all_buyer_keys),
                "sound": sound_on,
            }
        return None

    async def _notify_owner_private_insider(self, client: httpx.AsyncClient, cfg: Any, rec: dict[str, Any]) -> None:
        # Item #7: Owner DM pre-dexpaid / insider spam & broken CSV button retired in v8.
        # All insider graph data is still recorded silently in D1/KV for Obsidian.
        _ = (client, cfg, rec)
        return

    def reconcile_outcomes(self, trader_stats: Any) -> int:
        if trader_stats is None:
            return 0
        applied = 0
        # Process alerted outcomes cleanly and dedupe by chronological key (fixes 0x ASCII eviction bug!)
        seen_ca_alerted: set[str] = set()
        recent_list = [x for x in (getattr(trader_stats, "recent_closed", None) or [])[-80:] if isinstance(x, dict)]
        for cl in recent_list:
            if cl.get("alerted") is True:
                c_ca = _norm_ca(cl.get("raw_address") or cl.get("token_address") or "").lower()
                if c_ca:
                    seen_ca_alerted.add(c_ca)
        for cl in recent_list:
            ca = _norm_ca(cl.get("raw_address") or cl.get("token_address") or "")
            closed_at = int(cl.get("closed_at") or 0)
            if not ca or closed_at <= 0:
                continue
            ca_l = ca.lower()
            # Never double-count unalerted tail record when alerted record exists for the same CA
            if cl.get("alerted") is False and ca_l in seen_ca_alerted:
                continue
            okey = f"{closed_at:012d}:{ca_l}"
            legacy_key = f"{ca_l}:{closed_at}"
            if okey in self._reconciled_outcomes or legacy_key in self._reconciled_outcomes:
                continue
            self._reconciled_outcomes.add(okey)
            pm = float(cl.get("peak_mult") or 0.0)
            em = float(cl.get("entry_mcap") or 0.0)
            is_rug = bool(cl.get("is_rug"))
            buyers = cl.get("buyers") or []
            if is_rug and pm < 1.5:
                delta, reason = -1, "rug"
            elif pm >= 10.0:
                delta, reason = (4 if 0.0 < em < 100_000.0 else 3), "win_10x"
            elif pm >= 5.0:
                delta, reason = (3 if 0.0 < em < 100_000.0 else 2), "win_5x"
            elif pm >= 2.0:
                delta, reason = 1, "win_2x"
            else:
                continue
            seen_b: set[str] = set()
            for b in buyers:
                h = _norm_handle(b)
                if h and h not in seen_b:
                    seen_b.add(h)
                    self._record_rep_delta(h, delta, reason)
                    applied += 1
        if len(self._reconciled_outcomes) > 400:
            self._reconciled_outcomes = set(sorted(self._reconciled_outcomes)[-400:])
        return applied

    def build_board_views(self, fomo_dir: Any, trader_stats: Any, alpha_hunter: Any) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
        """Prepares public LIVE TRADERS board views across ALL chains (NO secret alt addresses)."""
        by_handle_dir = getattr(fomo_dir, "by_handle", None) if fomo_dir is not None else None
        if not isinstance(by_handle_dir, dict):
            by_handle_dir = {}

        agg: dict[str, dict[str, Any]] = {}

        def _chain_label(ck: str) -> str:
            c = str(ck or "").strip().lower()
            if c == "solana":
                return "SOL"
            if c == "elysium":
                return "ELY"
            if c == "base":
                return "BASE"
            if c == "ethereum":
                return "ETH"
            if c == "bsc":
                return "BSC"
            if c in ("xlayer", "x-layer"):
                return "XLAYER"
            if c == "ink":
                return "INK"
            return c[:4].upper() if c else ""

        def _ingest_map(mp: Any, chain_lbl: str) -> None:
            if not isinstance(mp, dict):
                return
            for hk, r in mp.items():
                if not isinstance(r, dict):
                    continue
                h_low = _norm_handle(hk)
                if _is_synthetic_handle(h_low):
                    continue
                c = int(r.get("total_calls") or r.get("calls") or 0)
                if c <= 0:
                    continue
                w2 = int(r.get("wins_2x") or 0)
                rugs = int(r.get("rugs") or 0)
                spm = float(r.get("sum_peak_mult") or 0.0)
                if spm <= 0.0:
                    am = float(r.get("avg_mult") or 0.0)
                    if am > 0.0:
                        spm = am * c
                disp = str(r.get("handle") or hk).strip().lstrip("@")
                if _is_synthetic_handle(disp.lower()):
                    disp = h_low
                rec = agg.get(h_low)
                if rec is None:
                    rec = {
                        "handle": disp or h_low,
                        "calls": 0,
                        "wins_2x": 0,
                        "rugs": 0,
                        "sum_peak_mult": 0.0,
                        "chain_calls": {},
                    }
                    agg[h_low] = rec
                elif disp and disp != h_low and rec["handle"] == h_low:
                    rec["handle"] = disp
                rec["calls"] += c
                rec["wins_2x"] += w2
                rec["rugs"] += rugs
                rec["sum_peak_mult"] += spm
                if chain_lbl:
                    rec["chain_calls"][chain_lbl] = rec["chain_calls"].get(chain_lbl, 0) + c

        if trader_stats is not None:
            _ingest_map(getattr(trader_stats, "sol_traders", None), "SOL")
            evm_maps = getattr(trader_stats, "evm_chain_traders", None)
            if isinstance(evm_maps, dict):
                for ck, mp in evm_maps.items():
                    if str(ck or "").strip().lower() in ("elysium", "ely"):
                        continue
                    _ingest_map(mp, _chain_label(ck))

        def _is_eng_fade(h_low: str) -> bool:
            if trader_stats is None or not hasattr(trader_stats, "is_cross_chain_fade"):
                return False
            try:
                return bool(trader_stats.is_cross_chain_fade(h_low))
            except Exception:
                return False

        def _row_from_handle(h_low: str, *, is_vip_override: bool | None = None) -> dict[str, Any]:
            rec = agg.get(h_low) or {}
            calls = int(rec.get("calls") or 0)
            wins_2x = int(rec.get("wins_2x") or 0)
            rugs = int(rec.get("rugs") or 0)
            avg_m = (float(rec.get("sum_peak_mult") or 0.0) / calls) if calls > 0 else 0.0
            wr_pct = (wins_2x * 100.0 / calls) if calls > 0 else 0.0
            chain_calls = rec.get("chain_calls") or {}
            primary_chain = max(chain_calls.items(), key=lambda kv: kv[1])[0] if chain_calls else ""
            prof = by_handle_dir.get(h_low)
            pnl_v = float(prof.get("pnl_7d") or prof.get("pnl_30d") or 0.0) if isinstance(prof, dict) else 0.0
            disp = str(rec.get("handle") or (prof.get("handle") if isinstance(prof, dict) else "") or h_low).strip().lstrip("@")
            if _is_synthetic_handle(disp.lower()):
                disp = h_low
            info = self.get_rep_info(h_low)
            flips = int(info.get("flipper_cnt") or 0)
            rep_v = int(info.get("rep_sum") or 0)
            is_vip_f = (h_low in self.pinned_vips) if is_vip_override is None else is_vip_override
            return {
                "handle": disp or h_low,
                "handle_low": h_low,
                "chain": "",
                "primary_chain": primary_chain if primary_chain != "ELY" else "",
                "calls": calls,
                "wins_2x": wins_2x,
                "wr_pct": wr_pct,
                "avg_mult": avg_m,
                "rugs": rugs,
                "flips": flips,
                "rep": rep_v,
                "pnl_7d": pnl_v,
                "is_vip": is_vip_f,
                "is_flipper": flips > 0,
                "status": "OK",
            }

        # 0) Compute Fade / Toxic set FIRST so PROVEN / ACTIVE / FADE are strictly disjoint
        fade_handles: set[str] = set()
        for h_low, info in self.rep_summary.items():
            hl = _norm_handle(h_low)
            if _is_synthetic_handle(hl):
                continue
            flips_i = int(info.get("flipper_cnt") or 0)
            rep_i = int(info.get("rep_sum") or 0)
            rec_a = agg.get(hl) or {}
            c_a = int(rec_a.get("calls") or 0)
            w2_a = int(rec_a.get("wins_2x") or 0)
            wr_a = (w2_a * 100.0 / c_a) if c_a > 0 else 0.0
            is_high_wr_clean = bool(c_a >= 5 and wr_a >= 35.0 and not _is_eng_fade(hl))
            if flips_i > 0 or (rep_i <= -2 and not is_high_wr_clean):
                fade_handles.add(hl)
        for h_low, rec in agg.items():
            calls = int(rec["calls"])
            wins_2x = int(rec["wins_2x"])
            rugs = int(rec["rugs"])
            wr_pct = (wins_2x * 100.0 / calls) if calls > 0 else 0.0
            if (
                (_is_eng_fade(h_low) and calls >= 3)
                or (calls >= 6 and wins_2x == 0)
                or (rugs >= 2 and wr_pct < 20.0)
            ):
                fade_handles.add(h_low)

        # 1) Top Traders (PROVEN) — active chains only, earned 2x+ WR, low rugs, non-fade
        top_rows: list[dict[str, Any]] = []
        for h_low, rec in agg.items():
            if h_low in fade_handles or _is_eng_fade(h_low):
                continue
            calls = int(rec["calls"])
            wins_2x = int(rec["wins_2x"])
            rugs = int(rec["rugs"])
            if calls < 5 or wins_2x < 1:
                continue
            if rugs > max(1, int(calls * 0.15)):
                continue
            row = _row_from_handle(h_low)
            if row["flips"] > 0 or (row["rep"] <= -2 and row["wr_pct"] < 35.0):
                continue
            row["status"] = "HOT" if (row["wr_pct"] >= 35.0 or row["avg_mult"] >= 2.5) else "PROVEN"
            top_rows.append(row)
        top_rows.sort(
            key=lambda r: (
                1 if (r["wr_pct"] >= 25.0 and r["rugs"] == 0) else 0,
                r["avg_mult"],
                r["wr_pct"],
                r["calls"],
            ),
            reverse=True,
        )
        # Fallback if DB has no tracked stats yet (e.g., fresh deploy / minimal test fixture)
        if not top_rows:
            seen_fb: set[str] = set()
            for h_low in list(self.pinned_vips) + list(self.rep_summary.keys()):
                hl = _norm_handle(h_low)
                if _is_synthetic_handle(hl) or hl in seen_fb or hl in fade_handles or _is_eng_fade(hl):
                    continue
                row = _row_from_handle(hl)
                if row["flips"] > 0 or row["rep"] < 0:
                    continue
                row["status"] = "VIP" if row["is_vip"] else "PROVEN"
                top_rows.append(row)
                seen_fb.add(hl)
            top_rows.sort(key=lambda r: (r["avg_mult"], r["pnl_7d"], r["rep"], r["calls"]), reverse=True)

        # 2) Pinned VIP (ACTIVE) — exclude cross-chain fade & flippers so VIP tab stays clean
        vip_rows: list[dict[str, Any]] = []
        for h_low in self.pinned_vips:
            hl = _norm_handle(h_low)
            if _is_synthetic_handle(hl) or hl in fade_handles or _is_eng_fade(hl):
                continue
            row = _row_from_handle(hl, is_vip_override=True)
            if row["flips"] > 0:
                continue
            row["status"] = "VIP"
            vip_rows.append(row)
        vip_rows.sort(
            key=lambda r: (1 if r["calls"] > 0 else 0, r["avg_mult"], r["calls"], r["pnl_7d"], r["rep"]),
            reverse=True,
        )

        # 3) Fade / Toxic — build rows strictly from fade_handles
        fade_rows: list[dict[str, Any]] = []
        for hl in fade_handles:
            row = _row_from_handle(hl)
            if row["flips"] > 0:
                row["status"] = "FLIP"
            elif row["rugs"] >= 2:
                row["status"] = "TOXIC"
            else:
                row["status"] = "FADE"
            fade_rows.append(row)
        fade_rows.sort(key=lambda r: (r["flips"], r["rugs"], r["calls"], -r["wr_pct"]), reverse=True)

        total_tracked = max(len(by_handle_dir), len(agg))

        def _fmt_cap(title: str, subtitle: str, items: list[dict[str, Any]]) -> str:
            lines = [f"<b>HEX // ORACLE · LIVE TRADERS</b> · <code>{title.upper()}</code>", f"<i>{subtitle}</i>"]
            if items:
                links: list[str] = []
                for it in items[:8]:
                    h_disp = str(it.get("handle") or "").strip().lstrip("@")
                    p_ch = str(it.get("primary_chain") or it.get("chain") or "solana").lower()
                    it_ch = {"sol": "solana", "bnb": "bsc", "eth": "ethereum"}.get(p_ch, p_ch or "solana")
                    url = _profile_url(h_disp, fomo_dir=fomo_dir, chain=it_ch)
                    if url:
                        links.append(f'<a href="{html.escape(url, quote=True)}">@{html.escape(h_disp)}</a>')
                    else:
                        links.append(html.escape(h_disp))
                lines.append("↳ " + " · ".join(links))
            else:
                lines.append("<i>Empty for now — auto-tracking live flow</i>")
            return "\n".join(lines)

        tabs_html = {
            "top": _fmt_cap(
                "Proven",
                f"Earned 2x+ win rate & low rugs ({len(top_rows)} qualified · {total_tracked} tracked)",
                top_rows,
            ),
            "vip": _fmt_cap(
                "Active",
                (
                    f"Top 8 of {len(vip_rows)} active wallets ranked by bot avg & 7d PnL"
                    if len(vip_rows) > 8
                    else f"{len(vip_rows)} active wallets ranked by bot avg & 7d PnL"
                ),
                vip_rows,
            ),
            "fade": _fmt_cap(
                "Fade",
                f"Flippers, high-rug & 0-win exit liquidity ({len(fade_rows)} flagged)",
                fade_rows,
            ),
        }
        return ({"top": top_rows, "vip": vip_rows, "fade": fade_rows}, tabs_html)

    async def reprice_active_callouts(
        self,
        *,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        fomo_dir: Any = None,
        cloud_bridge: Any = None,
    ) -> int:
        """Tiered 15s live ATH & multiplier engine: DexScreener + Jupiter v3 overlay, atomic caption+button sync."""
        if not self.active_callouts or not group_ui or not getattr(group_ui, "group_chat_id", ""):
            return 0
        token = str(getattr(cfg, "telegram_bot_token", "") or "").strip()
        if not token:
            return 0
        now = time.time()
        now_m = time.monotonic()
        # Keep active callouts across full 72h window to track delayed 10x-50x pumps
        stale_keys = [k for k, v in self.active_callouts.items() if (now - float(v.get("entry_ts") or now)) > 72 * 3600.0]
        for sk in stale_keys:
            self.active_callouts.pop(sk, None)
        all_candidates = sorted(
            [
                (k, v)
                for k, v in self.active_callouts.items()
                if v.get("msg_id") and float(v.get("entry_mcap") or 0.0) > 0.0
            ],
            key=lambda kv: float(kv[1].get("entry_ts") or 0.0),
            reverse=True,
        )[:60]
        if not all_candidates:
            return 0

        def _poll_iv_for_age(age_m: float) -> float:
            if age_m <= 15.0:
                return 15.0
            if age_m <= 60.0:
                return 30.0
            if age_m <= 360.0:
                return 90.0
            return 300.0

        candidates: list[tuple[Any, dict[str, Any]]] = []
        all_pairs_by_ca: dict[tuple[str, str], list[dict[str, Any]]] = {}
        cached_best_by_ca: dict[tuple[str, str], dict[str, Any]] = {}
        to_fetch: list[tuple[Any, dict[str, Any]]] = []
        for pair_k, rec in all_candidates:
            age_m = max(0.0, (now - float(rec.get("entry_ts") or now)) / 60.0)
            last_poll_m = float(rec.get("_last_poll_mono") or 0.0)
            if last_poll_m > 0.0 and (now_m - last_poll_m) < _poll_iv_for_age(age_m):
                continue
            candidates.append((pair_k, rec))
            ch_c = str(rec.get("chain") or "solana").lower()
            ca_c = str(rec.get("ca") or "")
            hit_bp = None if last_poll_m <= 0.0 else get_cached_live_pair(ch_c, ca_c, max_age_sec=10.0)
            if hit_bp is not None and ca_c:
                cached_best_by_ca[(ch_c, ca_c.lower())] = hit_bp
            else:
                to_fetch.append((pair_k, rec))
        if not candidates:
            return 0

        # Parallelize 5-CA DexScreener batch lookups (Sem 6) + GeckoTerminal batch for X Layer + Jupiter v3 overlay for Solana
        xl_cas_co = [
            str(rec.get("ca") or "")
            for _, rec in to_fetch
            if str(rec.get("chain") or "").lower() in ("xlayer", "x-layer") and rec.get("ca")
        ]
        ds_to_fetch = [
            it for it in to_fetch
            if str(it[1].get("chain") or "").lower() not in ("xlayer", "x-layer")
        ]
        chunks = [ds_to_fetch[i : i + 5] for i in range(0, len(ds_to_fetch), 5)]
        ds_sem = asyncio.Semaphore(6)
        sol_mints = [
            str(rec.get("ca") or "")
            for _, rec in ds_to_fetch
            if str(rec.get("chain") or "solana").lower() == "solana" and rec.get("ca")
        ]

        async def _fetch_chunk(chunk_items: list[tuple[Any, dict[str, Any]]]) -> list[dict[str, Any]]:
            csv_addrs = ",".join(str(rec.get("ca") or "") for _, rec in chunk_items if rec.get("ca"))
            if not csv_addrs:
                return []
            async with ds_sem:
                try:
                    r = await client.get(f"https://api.dexscreener.com/latest/dex/tokens/{csv_addrs}", timeout=6.0)
                    if r.status_code != 200:
                        return []
                    return [p for p in ((r.json() or {}).get("pairs") or []) if isinstance(p, dict)]
                except Exception as exc:
                    logger.debug("CALLOUTS batch reprice fetch error: %s", _redact_err(exc, token))
                    return []

        if xl_cas_co:
            from web_intel import fetch_geckoterminal_token_pairs

            xl_pairs_co = await fetch_geckoterminal_token_pairs(client, "xlayer", xl_cas_co, ttl_sec=15.0, timeout=6.0)
            for p in xl_pairs_co:
                pch = str(p.get("chainId") or "").lower()
                pca = str((p.get("baseToken") or {}).get("address") or "").lower()
                if pch and pca:
                    all_pairs_by_ca.setdefault((pch, pca), []).append(p)

        if chunks:
            if sol_mints:
                chunk_results, jup_prices = await asyncio.gather(
                    asyncio.gather(*(_fetch_chunk(ch_it) for ch_it in chunks)),
                    fetch_jupiter_v3_prices(client, sol_mints, timeout=2.2),
                )
            else:
                chunk_results = await asyncio.gather(*(_fetch_chunk(ch_it) for ch_it in chunks))
                jup_prices = {}
        else:
            chunk_results = []
            jup_prices = {}

        for pairs in chunk_results:
            for p in pairs:
                pch = str(p.get("chainId") or "").lower()
                pca = str((p.get("baseToken") or {}).get("address") or "").lower()
                if pch and pca:
                    all_pairs_by_ca.setdefault((pch, pca), []).append(p)

        # Fallback single-token lookup only for CAs missing from batch response (parallelized)
        missing_cands = [
            rec for _, rec in ds_to_fetch
            if rec.get("ca") and (str(rec.get("chain") or "solana").lower(), str(rec.get("ca") or "").lower()) not in all_pairs_by_ca
        ]

        async def _fetch_single(rec_m: dict[str, Any]) -> list[dict[str, Any]]:
            ca_m = str(rec_m.get("ca") or "")
            async with ds_sem:
                try:
                    r1 = await client.get(f"https://api.dexscreener.com/latest/dex/tokens/{ca_m}", timeout=6.0)
                    if r1.status_code != 200:
                        return []
                    return [p for p in ((r1.json() or {}).get("pairs") or []) if isinstance(p, dict)]
                except Exception:
                    return []

        if missing_cands:
            miss_results = await asyncio.gather(*(_fetch_single(rm) for rm in missing_cands))
            for pairs in miss_results:
                for p in pairs:
                    pch = str(p.get("chainId") or "").lower()
                    pca = str((p.get("baseToken") or {}).get("address") or "").lower()
                    if pch and pca:
                        all_pairs_by_ca.setdefault((pch, pca), []).append(p)

        def _txns_cnt(pair_obj: dict[str, Any], tf: str) -> int:
            t_obj = (pair_obj.get("txns") or {}).get(tf) or {}
            return int(t_obj.get("buys") or 0) + int(t_obj.get("sells") or 0)

        ui_edit_tasks: list[tuple[bool, float, dict[str, Any]]] = []
        now_done_m = time.monotonic()
        for pair_k, rec in candidates:
            rec["_last_poll_mono"] = now_done_m
            ca = str(rec.get("ca") or "")
            ch = str(rec.get("chain") or "solana").lower()
            em = float(rec.get("entry_mcap") or 0.0)
            if not ca or em <= 0.0:
                continue
            try:
                bp = cached_best_by_ca.get((ch, ca.lower()))
                matching = all_pairs_by_ca.get((ch, ca.lower())) or []
                if bp is None:
                    if not matching:
                        continue
                    bp = select_best_pair(matching, ch, ca)
                    if not bp:
                        continue
                    if ch == "solana" and jup_prices:
                        bp = apply_jupiter_price_overlay(bp, jup_prices.get(ca.lower()))
                    put_cached_live_pair(ch, ca, bp)
                cur_mc = float(bp.get("marketCap") or bp.get("fdv") or 0.0)
                liq_u = float((bp.get("liquidity") or {}).get("usd") or 0.0)
                if cur_mc <= 0.0 or not is_sane_mcap_for_liq(cur_mc, liq_u):
                    continue
                if matching:
                    has_unpriced_active_pair = any(
                        (_txns_cnt(p, "h1") >= 10 or _txns_cnt(p, "m5") >= 3)
                        and float((p.get("liquidity") or {}).get("usd") or 0.0) <= 0.0
                        for p in matching
                    )
                    bp_is_dead_side_pool = bool(
                        liq_u < 2_000.0 and _txns_cnt(bp, "h6") == 0 and has_unpriced_active_pair
                    )
                    rec["bp_is_dead_side_pool"] = bp_is_dead_side_pool
                else:
                    bp_is_dead_side_pool = bool(rec.get("bp_is_dead_side_pool", False))
                if not bp_is_dead_side_pool and liq_u > 0.0:
                    rec["liq_usd"] = liq_u
                    if float(rec.get("entry_liq") or 0.0) <= 0.0:
                        rec["entry_liq"] = liq_u
                    if not is_one_sided_dex_pair(bp) and liq_u > float(rec.get("peak_liq") or 0.0):
                        rec["peak_liq"] = liq_u
                        rec["peak_liq_mcap"] = cur_mc
                age_min = (now - float(rec.get("entry_ts") or now)) / 60.0
                prev_min_co = float(rec.get("min_mcap") or em)
                if cur_mc > 0.0 and (prev_min_co <= 0.0 or cur_mc < prev_min_co):
                    rec["min_mcap"] = cur_mc
                created_ms = bp.get("pairCreatedAt")
                pair_age_min = max(0.0, (now * 1000.0 - float(created_ms)) / 60_000.0) if created_ms else None
                rec["cur_mcap"] = cur_mc
                ok_peak, confirmed_mc = confirm_peak_mcap_tick(rec, cur_mc, em, liq_u, min_liq=3_000.0)
                if ok_peak and confirmed_mc > float(rec.get("peak_mcap") or 0.0):
                    rec["peak_mcap"] = confirmed_mc
                peak_mc = float(rec.get("peak_mcap") or em)
                peak_mult = peak_mc / max(em, 1.0)
                mult = cur_mc / em
                target_chat = str(rec.get("chat_id") or group_ui.group_chat_id)
                sym_real = _resolve_symbol(rec.get("symbol") or "", rec, bp)
                if sym_real:
                    rec["symbol"] = sym_real
                sym_disp = html.escape(sym_real)
                g_url = html.escape(format_gmgn_token_url(ch, ca), quote=True)

                # Silent unbounded 1-line outcome milestone replies (2, 5, 10, 20, 50, 100, 200, ...)
                if ok_peak and confirmed_mc > 0.0:
                    conf_mult = confirmed_mc / em
                    is_crashing_from_ath = bool(peak_mc > 0.0 and confirmed_mc < peak_mc * 0.80)
                    ms_rep = rec.setdefault("milestone_replies", set())
                    if isinstance(ms_rep, list):
                        ms_rep = set(int(x) for x in ms_rep if str(x).isdigit())
                        rec["milestone_replies"] = ms_rep
                    top_m, ms_ladder = crossed_x_milestones(conf_mult, ms_rep)
                    if top_m is not None:
                        for cm in ms_ladder:
                            if cm <= top_m:
                                ms_rep.add(cm)
                        if sym_real and not is_crashing_from_ath:
                            ms_ico = "🔥" if top_m >= 5 else "🚀"
                            ms_txt = (
                                f'{ms_ico} <a href="{g_url}"><b>${sym_disp}</b></a> · ×{conf_mult:.1f}  '
                                f'<code>{_fmt_usd(em)} → {_fmt_usd(confirmed_mc)}</code> · Liq <code>{_fmt_usd(liq_u)}</code>'
                            )
                            try:
                                mr = await client.post(
                                    f"https://api.telegram.org/bot{token}/sendMessage",
                                    json={
                                        "chat_id": target_chat,
                                        "message_thread_id": self._target_thread_id(group_ui),
                                        "reply_to_message_id": int(rec["msg_id"]),
                                        "text": ms_txt,
                                        "parse_mode": "HTML",
                                        "disable_web_page_preview": True,
                                        "disable_notification": True,
                                    },
                                    timeout=8.0,
                                )
                                if getattr(mr, "status_code", 200) != 200 or not (mr.json() or {}).get("ok", True):
                                    logger.warning("CALLOUTS milestone sendMessage non-ok (%s): %s", sym_disp, getattr(mr, "status_code", "?"))
                            except Exception as exc_m:
                                logger.warning("CALLOUTS milestone sendMessage error (%s): %s", sym_disp, _redact_err(exc_m, token))

                # Silent RUG / -75% or LP DRAINED 1-line reply (never flag flat +0% low-liq / dead side pools)
                entry_liq = float(rec.get("entry_liq") or 0.0)
                is_price_rug = mult <= 0.25
                is_liq_rug = bool(
                    liq_u < 2_000.0
                    and not bp_is_dead_side_pool
                    and (
                        mult <= 0.50
                        or (entry_liq >= 5_000.0 and liq_u <= entry_liq * 0.25)
                    )
                )
                if (
                    sym_real
                    and not rec.get("rug_notified")
                    and age_min >= 5.0
                    and peak_mult < 1.5
                    and (is_price_rug or is_liq_rug)
                ):
                    rec["rug_notified"] = True
                    rug_pct = int(round((mult - 1.0) * 100.0))
                    rug_lbl = "RUG / -75%" if is_price_rug else "LP DRAINED"
                    rug_txt = (
                        f'💀 <b>{rug_lbl}</b> · <a href="{g_url}"><b>${sym_disp}</b></a> · '
                        f'<code>{_fmt_usd(em)} → {_fmt_usd(cur_mc)}</code> (<code>{rug_pct:+d}%</code>) · '
                        f'Liq <code>{_fmt_usd(liq_u)}</code>'
                    )
                    try:
                        rr = await client.post(
                            f"https://api.telegram.org/bot{token}/sendMessage",
                            json={
                                "chat_id": target_chat,
                                "message_thread_id": self._target_thread_id(group_ui),
                                "reply_to_message_id": int(rec["msg_id"]),
                                "text": rug_txt,
                                "parse_mode": "HTML",
                                "disable_web_page_preview": True,
                                "disable_notification": True,
                            },
                            timeout=8.0,
                        )
                        if getattr(rr, "status_code", 200) != 200 or not (rr.json() or {}).get("ok", True):
                            logger.warning("CALLOUTS rug sendMessage non-ok (%s): %s", sym_disp, getattr(rr, "status_code", "?"))
                    except Exception as exc_r:
                        logger.warning("CALLOUTS rug sendMessage error (%s): %s", sym_disp, _redact_err(exc_r, token))

                # Anti-casino 1-line replies (LP DRAIN / WEAK 5M / REVIVAL)
                if sym_real:
                    co_lp_sig = evaluate_lp_drain_signal(
                        rec, bp, cur_mc, liq_u, age_min, dead_side_pool=bp_is_dead_side_pool
                    )
                    if co_lp_sig is not None:
                        rec["lp_drain_alerted"] = True
                        try:
                            await client.post(
                                f"https://api.telegram.org/bot{token}/sendMessage",
                                json={
                                    "chat_id": target_chat,
                                    "message_thread_id": self._target_thread_id(group_ui),
                                    "reply_to_message_id": int(rec["msg_id"]),
                                    "text": format_lp_drain_reply(ch, ca, sym_real, cur_mc, co_lp_sig),
                                    "parse_mode": "HTML",
                                    "disable_web_page_preview": True,
                                    "disable_notification": age_min > 240.0,
                                },
                                timeout=8.0,
                            )
                        except Exception as exc_lp:
                            logger.debug("CALLOUTS LP DRAIN send error (%s): %s", sym_disp, _redact_err(exc_lp, token))

                    co_w5_sig = evaluate_weak_5m_signal(rec, bp, cur_mc, liq_u, age_min)
                    if co_w5_sig is not None:
                        rec["weak_5m_alerted"] = True
                        try:
                            await client.post(
                                f"https://api.telegram.org/bot{token}/sendMessage",
                                json={
                                    "chat_id": target_chat,
                                    "message_thread_id": self._target_thread_id(group_ui),
                                    "reply_to_message_id": int(rec["msg_id"]),
                                    "text": format_weak_5m_reply(ch, ca, sym_real, co_w5_sig),
                                    "parse_mode": "HTML",
                                    "disable_web_page_preview": True,
                                    "disable_notification": True,
                                },
                                timeout=8.0,
                            )
                        except Exception as exc_w5:
                            logger.debug("CALLOUTS WEAK 5M send error (%s): %s", sym_disp, _redact_err(exc_w5, token))

                    co_rv_sig = evaluate_revival_signal(rec, bp, cur_mc, liq_u, age_min, now_ts=now)
                    if co_rv_sig is not None:
                        rec["revival_alerted"] = True
                        rv_quiet = not (cur_mc >= em * 1.2 and liq_u >= 30_000.0)
                        try:
                            await client.post(
                                f"https://api.telegram.org/bot{token}/sendMessage",
                                json={
                                    "chat_id": target_chat,
                                    "message_thread_id": self._target_thread_id(group_ui),
                                    "reply_to_message_id": int(rec["msg_id"]),
                                    "text": format_revival_reply(ch, ca, sym_real, cur_mc, co_rv_sig),
                                    "parse_mode": "HTML",
                                    "disable_web_page_preview": True,
                                    "disable_notification": rv_quiet,
                                },
                                timeout=8.0,
                            )
                        except Exception as exc_rv:
                            logger.debug("CALLOUTS REVIVAL send error (%s): %s", sym_disp, _redact_err(exc_rv, token))

                    co_fp_sig = evaluate_fading_peak_signal(rec, bp, cur_mc, liq_u, age_min)
                    if co_fp_sig is not None:
                        rec["fading_peak_alerted"] = True
                        try:
                            await client.post(
                                f"https://api.telegram.org/bot{token}/sendMessage",
                                json={
                                    "chat_id": target_chat,
                                    "message_thread_id": self._target_thread_id(group_ui),
                                    "reply_to_message_id": int(rec["msg_id"]),
                                    "text": format_fading_peak_reply(ch, ca, sym_real, cur_mc, co_fp_sig),
                                    "parse_mode": "HTML",
                                    "disable_web_page_preview": True,
                                    "disable_notification": True,
                                },
                                timeout=8.0,
                            )
                        except Exception as exc_fp:
                            logger.debug("CALLOUTS FADING PEAK send error (%s): %s", sym_disp, _redact_err(exc_fp, token))

                marks = rec.setdefault("reprice_marks", set())
                last_m = float(rec.get("last_reprice_mult") or 1.0)
                if age_min <= 30.0:
                    delta_thresh, min_edit_cd = 0.05, 15.0
                elif age_min <= 360.0:
                    delta_thresh, min_edit_cd = 0.08, 45.0
                else:
                    delta_thresh, min_edit_cd = 0.12, 180.0
                rel_delta = abs(mult - last_m) / max(last_m, 0.1)
                last_ui_ts = float(rec.get("last_ui_edit_ts") or 0.0)
                hit_mult = (
                    (mult >= 1.5 and last_m < 1.5)
                    or (mult >= 2.0 and last_m < 2.0)
                    or (mult >= 3.0 and last_m < 3.0)
                    or (mult >= 5.0 and last_m < 5.0)
                    or (mult >= 10.0 and last_m < 10.0)
                    or (mult <= 0.55 and last_m > 0.55)
                    or rel_delta >= delta_thresh
                )
                hit_time = (age_min >= 15.0 and 15 not in marks) or (age_min >= 60.0 and 60 not in marks)
                if rec.get("dead_msg"):
                    continue
                if not hit_time and (not hit_mult or (last_ui_ts > 0.0 and (now - last_ui_ts) < min_edit_cd)):
                    continue
                ui_edit_tasks.append(
                    (
                        age_min <= 30.0,
                        rel_delta,
                        {
                            "rec": rec,
                            "ch": ch,
                            "ca": ca,
                            "em": em,
                            "cur_mc": cur_mc,
                            "liq_u": liq_u,
                            "mult": mult,
                            "age_min": age_min,
                            "pair_age_min": pair_age_min,
                            "target_chat": target_chat,
                        },
                    )
                )
            except Exception as exc:
                logger.debug("CALLOUTS reprice error: %s", _redact_err(exc, token))

        if not ui_edit_tasks:
            return 0

        ui_edit_tasks.sort(key=lambda it: (it[0], it[1]), reverse=True)
        edit_sem = asyncio.Semaphore(4)
        synced_cards: list[dict[str, Any]] = []
        updated = 0

        async def _apply_callout_edit(item: dict[str, Any]) -> None:
            nonlocal updated
            rec = item["rec"]
            ch = item["ch"]
            ca = item["ca"]
            em = item["em"]
            cur_mc = item["cur_mc"]
            liq_u = item["liq_u"]
            mult = item["mult"]
            age_min = item["age_min"]
            pair_age_min = item["pair_age_min"]
            target_chat = item["target_chat"]
            msg_id_i = int(rec["msg_id"])
            marks = rec.setdefault("reprice_marks", set())

            async with edit_sem:
                try:
                    mk = self._build_callout_markup(
                        ch,
                        ca,
                        str(rec.get("lead_handle") or ""),
                        cur_mc,
                        em,
                        tx_hash=str(rec.get("tx_hash") or ""),
                        fomo_ref=str(getattr(group_ui, "fomo_ref", "") or ""),
                    )
                    cur_cap = str(rec.get("caption") or "")
                    if not cur_cap and cloud_bridge is not None and hasattr(cloud_bridge, "fetch_card") and not rec.get("_d1_hydrated"):
                        rec["_d1_hydrated"] = True
                        try:
                            d1_card = await cloud_bridge.fetch_card(client, f"{target_chat}:{msg_id_i}")
                            if isinstance(d1_card, dict) and d1_card.get("overview_html"):
                                cur_cap = str(d1_card["overview_html"])
                                rec["caption"] = cur_cap
                                rec["is_photo"] = bool(d1_card.get("is_photo"))
                        except Exception as exc_h:
                            logger.debug("CALLOUTS D1 card hydrate error: %s", exc_h)
                    patched_cap = (
                        patch_metrics_blockquote_live(cur_cap, cur_mc, liq_u, entry_mcap=em, age_min=pair_age_min)
                        if (cur_cap and "<blockquote>" in cur_cap)
                        else cur_cap
                    )
                    r_ed = None
                    if rec.get("used_quote_card"):
                        png = await asyncio.to_thread(
                            render_callout_quote_card,
                            symbol=str(rec.get("symbol") or "TOKEN"),
                            chain_label=str(rec.get("ch_badge") or ch.upper()),
                            source_label=str(rec.get("src_badge") or "FOMO"),
                            quote_text=str(rec.get("quote_text") or ""),
                            handle=str(rec.get("lead_display") or rec.get("lead_handle") or "trader"),
                            entry_mcap=em,
                            cur_mcap=cur_mc,
                            buy_usd=float(rec.get("buy_usd") or 0.0),
                            liq_usd=liq_u,
                            rep_score=int(rec.get("rep_v") or 0),
                            avg_mult=float(rec.get("avg_m") or 0.0),
                            calls_count=int(rec.get("calls_c") or 0),
                            is_pinned_vip=bool(rec.get("is_vip")),
                            is_flipper=bool(rec.get("is_flip")),
                            is_real_quote=bool(rec.get("is_real_quote", True)),
                            zone_badge=str(rec.get("zone_badge") or ""),
                            conv_tag=str(rec.get("conv_tag") or ""),
                        )
                        media_obj: dict[str, Any] = {"type": "photo", "media": "attach://photo"}
                        if patched_cap:
                            media_obj["caption"] = patched_cap
                            media_obj["parse_mode"] = "HTML"
                        r_ed = await client.post(
                            f"https://api.telegram.org/bot{token}/editMessageMedia",
                            data={
                                "chat_id": target_chat,
                                "message_id": str(msg_id_i),
                                "media": json.dumps(media_obj, ensure_ascii=False),
                                "reply_markup": json.dumps(mk, ensure_ascii=False),
                            },
                            files={"photo": ("callout.png", png, "image/png")},
                            timeout=12.0,
                        )
                    elif cur_cap and "<blockquote>" in cur_cap:
                        if rec.get("is_photo"):
                            r_ed = await client.post(
                                f"https://api.telegram.org/bot{token}/editMessageCaption",
                                json={
                                    "chat_id": target_chat,
                                    "message_id": msg_id_i,
                                    "caption": patched_cap,
                                    "parse_mode": "HTML",
                                    "reply_markup": mk,
                                },
                                timeout=8.0,
                            )
                        else:
                            r_ed = await client.post(
                                f"https://api.telegram.org/bot{token}/editMessageText",
                                json={
                                    "chat_id": target_chat,
                                    "message_id": msg_id_i,
                                    "text": patched_cap,
                                    "parse_mode": "HTML",
                                    "disable_web_page_preview": True,
                                    "reply_markup": mk,
                                },
                                timeout=8.0,
                            )
                    else:
                        r_ed = await client.post(
                            f"https://api.telegram.org/bot{token}/editMessageReplyMarkup",
                            json={
                                "chat_id": target_chat,
                                "message_id": msg_id_i,
                                "reply_markup": mk,
                            },
                            timeout=8.0,
                        )
                    if r_ed is not None and getattr(r_ed, "status_code", 200) == 400:
                        low_ed = str(getattr(r_ed, "text", "") or "").lower()
                        if any(k in low_ed for k in ("message to edit not found", "message_id_invalid", "chat not found")):
                            rec["dead_msg"] = True
                            return
                    if patched_cap:
                        rec["caption"] = patched_cap
                    if age_min >= 15.0:
                        marks.add(15)
                    if age_min >= 60.0:
                        marks.add(60)
                    rec["last_reprice_mult"] = mult
                    rec["last_ui_edit_ts"] = time.time()
                    updated += 1
                    if patched_cap:
                        synced_cards.append(
                            {
                                "card_key": f"{target_chat}:{msg_id_i}",
                                "ca": ca.lower(),
                                "chat_id": target_chat,
                                "msg_id": msg_id_i,
                                "thread_id": self._target_thread_id(group_ui),
                                "is_photo": bool(rec.get("is_photo", False)),
                                "entry_mcap": em,
                                "overview_html": patched_cap,
                                "markup": mk,
                                "active_tab": "overview",
                            }
                        )
                except Exception as exc:
                    logger.debug("CALLOUTS reprice error: %s", _redact_err(exc, token))

        await asyncio.gather(*(_apply_callout_edit(it[2]) for it in ui_edit_tasks[:8]), return_exceptions=True)
        if synced_cards and cloud_bridge is not None and getattr(cloud_bridge, "is_enabled", False):
            try:
                await cloud_bridge.push_sync(client, cards=synced_cards)
            except Exception as exc:
                logger.debug("CALLOUTS card sync error: %s", exc)
        return updated

    async def refresh_live_traders_board(
        self,
        *,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        fomo_dir: Any,
        trader_stats: Any,
        alpha_hunter: Any,
        cloud_bridge: Any,
        send_photo_fn: Callable[..., Awaitable[int | None]],
        tab: str = "top",
        force_resend: bool = False,
    ) -> bool:
        if not group_ui or not getattr(group_ui, "group_chat_id", ""):
            return False
        tid = self._board_thread_id(group_ui)
        if not tid:
            return False
        tab = _normalize_board_tab(tab)
        views, tabs_html = self.build_board_views(fomo_dir, trader_stats, alpha_hunter)
        self._board_tabs_cache = tabs_html
        title_map = {"top": "PROVEN", "vip": "ACTIVE", "fade": "FADE"}
        mid_kpi_map = {
            "top": ("PROVEN", str(len(views["top"]))),
            "vip": ("ACTIVE", str(len(views["vip"]))),
            "fade": ("FADE", str(len(views["fade"]))),
        }
        mid_lbl, mid_val = mid_kpi_map[tab]
        dir_count = len(getattr(fomo_dir, "by_handle", {}) or {}) if fomo_dir else len(self.pinned_vips)
        stats_count = 0
        if trader_stats is not None:
            tracked_set: set[str] = set()
            for mp in (
                getattr(trader_stats, "sol_traders", None),
                *((getattr(trader_stats, "evm_chain_traders", None) or {}).values()),
            ):
                if isinstance(mp, dict):
                    for hk in mp.keys():
                        hl = _norm_handle(hk)
                        if not _is_synthetic_handle(hl):
                            tracked_set.add(hl)
            stats_count = len(tracked_set)
        total_tracked = max(dir_count, stats_count)
        png = await asyncio.to_thread(
            render_live_traders_table,
            views.get(tab) or [],
            tab_title=title_map[tab],
            total_tracked=total_tracked,
            pinned_count=len(self.pinned_vips),
            tab_kind=tab,
            kpi_mid_label=mid_lbl,
            kpi_mid_value=mid_val,
        )
        specs = [("top", "Proven"), ("vip", "Active"), ("fade", "Fade")]
        row1: list[dict[str, Any]] = []
        for k, lbl in specs:
            b: dict[str, Any] = {"text": lbl, "callback_data": f"lt:{k}"}
            if k == tab:
                b["style"] = "primary"
            row1.append(b)
        row1.append({"text": "🔄", "callback_data": "lt:refresh"})
        markup = {"inline_keyboard": [row1]}

        cap = tabs_html.get(tab) or tabs_html["top"]
        old_msg_id = int(getattr(group_ui, "live_traders_msg_id", 0) or 0)
        msg_id: int | None = None
        if old_msg_id > 0 and not force_resend:
            # Edit existing pinned board cleanly (delete & resend if media edit unsupported)
            try:
                r = await client.post(
                    f"https://api.telegram.org/bot{cfg.telegram_bot_token}/editMessageMedia",
                    data={
                        "chat_id": str(group_ui.group_chat_id),
                        "message_id": str(old_msg_id),
                        "media": json.dumps({"type": "photo", "media": "attach://photo", "parse_mode": "HTML", "caption": cap}, ensure_ascii=False),
                        "reply_markup": json.dumps(markup, ensure_ascii=False),
                    },
                    files={"photo": ("traders.png", png, "image/png")},
                    timeout=15.0,
                )
                if r.status_code == 200:
                    rj = r.json() or {}
                    if rj.get("ok"):
                        msg_id = old_msg_id
                        photos_res = ((rj.get("result") or {}).get("photo")) or []
                        if isinstance(photos_res, list) and photos_res and isinstance(photos_res[-1], dict):
                            fid_s = str(photos_res[-1].get("file_id") or "").strip()
                            if fid_s:
                                self._board_file_ids[tab] = fid_s
                elif r.status_code == 400 and "message is not modified" in (r.text or "").lower():
                    msg_id = old_msg_id
            except Exception as exc:
                logger.debug("LIVE TRADERS editMessageMedia error: %s", _redact_err(exc, cfg.telegram_bot_token))
        if not msg_id:
            msg_id = await send_photo_fn(
                client,
                cfg,
                png,
                cap,
                reply_markup=markup,
                chat_id=group_ui.group_chat_id,
                message_thread_id=tid,
                disable_notification=True,
            )
            if msg_id:
                if old_msg_id > 0 and old_msg_id != int(msg_id):
                    try:
                        await client.post(
                            f"https://api.telegram.org/bot{cfg.telegram_bot_token}/unpinChatMessage",
                            json={"chat_id": group_ui.group_chat_id, "message_id": int(old_msg_id)},
                            timeout=8.0,
                        )
                    except Exception:
                        pass
                    if force_resend:
                        try:
                            await client.post(
                                f"https://api.telegram.org/bot{cfg.telegram_bot_token}/deleteMessage",
                                json={"chat_id": group_ui.group_chat_id, "message_id": int(old_msg_id)},
                                timeout=8.0,
                            )
                        except Exception:
                            pass
                group_ui.live_traders_msg_id = int(msg_id)
                group_ui.save()
                try:
                    await group_ui.sync_to_github(client)
                except Exception as exc:
                    logger.debug("sync_to_github after live_traders_msg_id error: %s", _redact_err(exc))
                try:
                    await client.post(
                        f"https://api.telegram.org/bot{cfg.telegram_bot_token}/pinChatMessage",
                        json={"chat_id": group_ui.group_chat_id, "message_id": int(msg_id), "disable_notification": True},
                        timeout=8.0,
                    )
                except Exception:
                    pass

        if cloud_bridge is not None and cloud_bridge.is_enabled and msg_id:
            await cloud_bridge.push_private_sync(
                client,
                live_traders_board={
                    "msg_id": int(msg_id),
                    "tabs": tabs_html,
                    "file_ids": dict(self._board_file_ids),
                    "updated_at": int(time.time()),
                },
                trader_dossiers=dict(list(self._dossiers_cache.items())[:120]),
            )
        self._last_board_mono = time.monotonic()
        return bool(msg_id)

    async def send_private_csv_to_owner(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        send_doc_fn: Callable[..., Awaitable[int | None]],
        cloud_bridge: Any = None,
    ) -> bool:
        owner_id = str(getattr(cfg, "telegram_chat_id", "") or "").strip()
        if not owner_id:
            return False
        csv_bytes = self.insider_hunter.build_private_csv_bytes()
        n_all = len(self.insider_hunter.insiders)
        n_alt = sum(1 for r in self.insider_hunter.insiders.values() if r.get("is_confirmed_alt"))
        n_pro = sum(1 for r in self.insider_hunter.insiders.values() if r.get("status") == "promoted")
        cap = (
            f"📥 <b>Private Insiders CSV</b>\n"
            f"Total: <b>{n_all}</b> · VIP Alts: <b>{n_alt}</b> · Promoted: <b>{n_pro}</b>\n"
            f"<i>Owner DM only (never committed or posted to group).</i>"
        )
        msg_id = await send_doc_fn(
            client,
            cfg,
            csv_bytes,
            "insiders_private.csv",
            cap,
            chat_id=owner_id,
            disable_notification=True,
        )
        if msg_id:
            self.insider_hunter.last_csv_sent_ts = time.time()
            self.insider_hunter.dirty = True
            if cloud_bridge is not None and cloud_bridge.is_enabled:
                await cloud_bridge.push_private_sync(client, last_private_csv_ts=self.insider_hunter.last_csv_sent_ts)
            return True
        return False

    def export_dedup_state(self) -> dict[str, Any]:
        now = time.time()
        active_out: dict[str, dict[str, Any]] = {}
        for (ch, ca), rec in list(self.active_callouts.items()):
            if not isinstance(rec, dict):
                continue
            et = float(rec.get("entry_ts") or 0.0)
            if et > 0.0 and (now - et) > 72 * 3600.0:
                continue
            buyers = rec.get("buyers") or set()
            buyers_usd = _sanitize_buyers_usd_map(
                rec.get("buyers_usd"),
                mcap_val=float(rec.get("entry_mcap") or 0.0),
                liq_usd=float(rec.get("liq_usd") or rec.get("entry_liq") or 0.0),
            )
            growing_marks = rec.get("growing_marks") or set()
            reprice_marks = rec.get("reprice_marks") or set()
            milestone_replies = rec.get("milestone_replies") or set()
            active_out[f"{ch}:{ca}"] = {
                "msg_id": int(rec.get("msg_id") or 0),
                "chat_id": str(rec.get("chat_id") or ""),
                "symbol": str(rec.get("symbol") or "TOKEN"),
                "chain": str(rec.get("chain") or ch),
                "ca": str(rec.get("ca") or ca),
                "entry_mcap": float(rec.get("entry_mcap") or 0.0),
                "peak_mcap": float(rec.get("peak_mcap") or 0.0),
                "entry_liq": float(rec.get("entry_liq") or rec.get("liq_usd") or 0.0),
                "liq_usd": float(rec.get("liq_usd") or 0.0),
                "peak_liq": float(rec.get("peak_liq") or rec.get("entry_liq") or rec.get("liq_usd") or 0.0),
                "peak_liq_mcap": float(rec.get("peak_liq_mcap") or rec.get("entry_mcap") or 0.0),
                "min_mcap": float(rec.get("min_mcap") or rec.get("entry_mcap") or 0.0),
                "entry_ts": round(et, 1),
                "lead_handle": str(rec.get("lead_handle") or ""),
                "lead_display": str(rec.get("lead_display") or rec.get("lead_handle") or ""),
                "tx_hash": str(rec.get("tx_hash") or ""),
                "last_reprice_mult": float(rec.get("last_reprice_mult") or 1.0),
                "reprice_marks": sorted(int(m) for m in reprice_marks if str(m).isdigit()),
                "milestone_replies": sorted(int(m) for m in milestone_replies if str(m).isdigit()),
                "rug_notified": bool(rec.get("rug_notified")),
                "weak_5m_alerted": bool(rec.get("weak_5m_alerted")),
                "lp_drain_alerted": bool(rec.get("lp_drain_alerted")),
                "revival_alerted": bool(rec.get("revival_alerted")),
                "fading_peak_alerted": bool(rec.get("fading_peak_alerted")),
                "buyers": sorted(str(b) for b in buyers)[:25],
                "buyers_usd": buyers_usd,
                "growing_marks": sorted(int(m) for m in growing_marks if str(m).isdigit()),
                "used_quote_card": False,
            }
        ct_out: dict[str, float] = {
            f"{ch}:{ca}": round(float(ts), 1)
            for (ch, ca), ts in self._crowd_top_alerted.items()
            if (now - float(ts or 0.0)) <= 12 * 3600.0
        }
        return {
            "active_callouts": active_out,
            "crowd_top_alerted": ct_out,
            "reconciled_outcomes": sorted(self._reconciled_outcomes)[-400:],
        }

    def merge_dedup_state(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        now = time.time()
        act = data.get("active_callouts")
        if isinstance(act, dict):
            for k, rec in act.items():
                if not isinstance(rec, dict) or ":" not in str(k):
                    continue
                ch, ca = str(k).split(":", 1)
                pair_k = (ch.lower(), ca.lower())
                et = float(rec.get("entry_ts") or 0.0)
                if et > 0.0 and (now - et) > 72 * 3600.0:
                    continue
                cur = self.active_callouts.get(pair_k)
                if cur is None or et > float(cur.get("entry_ts") or 0.0):
                    buyers_raw = rec.get("buyers")
                    buyers_usd_raw = rec.get("buyers_usd")
                    reprice_raw = rec.get("reprice_marks")
                    ms_rep_raw = rec.get("milestone_replies")
                    growing_raw = rec.get("growing_marks")
                    self.active_callouts[pair_k] = {
                        "msg_id": int(rec.get("msg_id") or 0),
                        "chat_id": str(rec.get("chat_id") or ""),
                        "symbol": str(rec.get("symbol") or "TOKEN"),
                        "chain": str(rec.get("chain") or ch),
                        "ca": str(rec.get("ca") or ca),
                        "entry_mcap": float(rec.get("entry_mcap") or 0.0),
                        "peak_mcap": float(rec.get("peak_mcap") or 0.0),
                        "entry_liq": float(rec.get("entry_liq") or rec.get("liq_usd") or 0.0),
                        "liq_usd": float(rec.get("liq_usd") or 0.0),
                        "peak_liq": float(rec.get("peak_liq") or rec.get("entry_liq") or rec.get("liq_usd") or 0.0),
                        "peak_liq_mcap": float(rec.get("peak_liq_mcap") or rec.get("entry_mcap") or 0.0),
                        "min_mcap": float(rec.get("min_mcap") or rec.get("entry_mcap") or 0.0),
                        "entry_ts": et,
                        "lead_handle": str(rec.get("lead_handle") or ""),
                        "lead_display": str(rec.get("lead_display") or rec.get("lead_handle") or ""),
                        "tx_hash": str(rec.get("tx_hash") or ""),
                        "last_reprice_mult": float(rec.get("last_reprice_mult") or 1.0),
                        "reprice_marks": set(int(m) for m in (reprice_raw if isinstance(reprice_raw, list) else []) if str(m).isdigit()),
                        "milestone_replies": set(int(m) for m in (ms_rep_raw if isinstance(ms_rep_raw, list) else []) if str(m).isdigit()),
                        "rug_notified": bool(rec.get("rug_notified")),
                        "weak_5m_alerted": bool(rec.get("weak_5m_alerted")),
                        "lp_drain_alerted": bool(rec.get("lp_drain_alerted")),
                        "revival_alerted": bool(rec.get("revival_alerted")),
                        "fading_peak_alerted": bool(rec.get("fading_peak_alerted")),
                        "buyers": set(str(b) for b in (buyers_raw if isinstance(buyers_raw, list) else [])),
                        "buyers_usd": _sanitize_buyers_usd_map(
                            buyers_usd_raw,
                            mcap_val=float(rec.get("entry_mcap") or 0.0),
                            liq_usd=float(rec.get("liq_usd") or rec.get("entry_liq") or 0.0),
                        ),
                        "growing_marks": set(int(m) for m in (growing_raw if isinstance(growing_raw, list) else []) if str(m).isdigit()),
                        "used_quote_card": False,
                    }
        ct = data.get("crowd_top_alerted")
        if isinstance(ct, dict):
            for k, v in ct.items():
                if ":" not in str(k):
                    continue
                try:
                    ts = float(v)
                except (TypeError, ValueError):
                    continue
                if (now - ts) > 12 * 3600.0:
                    continue
                ch, ca = str(k).split(":", 1)
                pair_k = (ch.lower(), ca.lower())
                if ts > float(self._crowd_top_alerted.get(pair_k) or 0.0):
                    self._crowd_top_alerted[pair_k] = ts
        rec_out = data.get("reconciled_outcomes")
        if isinstance(rec_out, list):
            for ok_item in rec_out:
                s_ok = str(ok_item or "").strip()
                if s_ok:
                    self._reconciled_outcomes.add(s_ok)
            if len(self._reconciled_outcomes) > 400:
                self._reconciled_outcomes = set(sorted(self._reconciled_outcomes)[-400:])

    async def maintenance_tick(
        self,
        *,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        fomo_dir: Any,
        trader_stats: Any,
        alpha_hunter: Any,
        cloud_bridge: Any,
        send_photo_fn: Callable[..., Awaitable[int | None]],
        send_doc_fn: Callable[..., Awaitable[int | None]],
    ) -> None:
        self.reconcile_outcomes(trader_stats)
        evicted_vips = self.prune_fade_pinned_vips(trader_stats)
        if evicted_vips:
            # Flush pruned pinned_vips immediately through the single private sync path below
            self._last_private_sync_mono = 0.0

        # Item #14: keep in-memory caches strictly bounded across multi-day shifts
        if len(self._exposed_flippers) > 500:
            self._exposed_flippers = set(list(self._exposed_flippers)[-300:])
        if len(self._crowd_top_alerted) > 400:
            ct_sorted = sorted(self._crowd_top_alerted.items(), key=lambda kv: float(kv[1] or 0.0), reverse=True)[:250]
            self._crowd_top_alerted = dict(ct_sorted)
        if len(self._dossiers_cache) > 300:
            self._dossiers_cache = dict(list(self._dossiers_cache.items())[-200:])
        if len(self._hold_samples) > 400:
            self._hold_samples = dict(list(self._hold_samples.items())[-250:])
        if len(self.insider_hunter._traced_wallets) > 800:
            self.insider_hunter._traced_wallets = set(list(self.insider_hunter._traced_wallets)[-500:])
        if len(self.insider_hunter._hop_parent_ts) > 400:
            self.insider_hunter._hop_parent_ts = dict(list(self.insider_hunter._hop_parent_ts.items())[-250:])
        if len(self.insider_hunter._disperser_parents) > 400:
            self.insider_hunter._disperser_parents = set(list(self.insider_hunter._disperser_parents)[-250:])

        now_m = time.monotonic()
        if (now_m - self._last_reprice_mono) >= self.REPRICE_INTERVAL_SEC:
            self._last_reprice_mono = now_m
            await self.reprice_active_callouts(
                client=client, cfg=cfg, group_ui=group_ui, fomo_dir=fomo_dir, cloud_bridge=cloud_bridge
            )
        if self._last_board_mono == 0.0 or (now_m - self._last_board_mono) >= self.BOARD_REFRESH_SEC:
            await self.refresh_live_traders_board(
                client=client,
                cfg=cfg,
                group_ui=group_ui,
                fomo_dir=fomo_dir,
                trader_stats=trader_stats,
                alpha_hunter=alpha_hunter,
                cloud_bridge=cloud_bridge,
                send_photo_fn=send_photo_fn,
                tab="top",
            )

        if cloud_bridge is not None and cloud_bridge.is_enabled:
            if (self.insider_hunter.dirty or self._dirty_rep) and (now_m - self._last_private_sync_mono) >= self.PRIVATE_SYNC_SEC:
                payload = self.insider_hunter.export_sync_payload()
                if self._dirty_rep:
                    payload["trader_rep_summary"] = dict(list(self.rep_summary.items())[:400])
                    payload["pinned_vips"] = sorted(self.pinned_vips)
                    payload["trader_dossiers"] = dict(list(self._dossiers_cache.items())[:120])
                ok = await cloud_bridge.push_private_sync(client, **payload)
                self._last_private_sync_mono = now_m
                if ok:
                    self.insider_hunter.dirty = False
                    self.insider_hunter._replace_next_sync = False
                    self._dirty_rep = False
        # Item #7: Automatic weekly CSV DM retired in v8 (view full insider graph in Obsidian).
