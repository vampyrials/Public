#!/usr/bin/env python3
"""Standalone Step-1 Polymarket Deep Insiders Forensics CLI.

Read-only forensic scanner using verified $0 Polymarket Data API v2,
Gamma API, CLOB Orderbook API, and Polygon PublicNode RPC.
Zero edits to live bot state, zero Telegram messages, zero secret output.

Usage:
  ./.venv/bin/python tools/polymarket_insiders.py scan-live --max-markets 40 --max-wallets 45 --write-obsidian
"""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import re
import time
from typing import Any
from urllib.parse import quote

import httpx

# ---------------------------------------------------------------------------
# Verified $0 Endpoints & Constants (NO polygon.blockscout.com — Cloudflare 403)
# ---------------------------------------------------------------------------

PM_MARKETS_URL = "https://gamma-api.polymarket.com/markets"
PM_TRADES_URL = "https://data-api.polymarket.com/v2/trades"
PM_ACTIVITY_URL = "https://data-api.polymarket.com/v2/activity"
PM_POSITIONS_URL = "https://data-api.polymarket.com/v2/positions"
PM_VALUE_URL = "https://data-api.polymarket.com/v2/value"
PM_LEADERBOARD_URL = "https://data-api.polymarket.com/v2/leaderboard"
PM_HOLDERS_URL = "https://data-api.polymarket.com/v2/holders"
PM_CLOB_BOOK_URL = "https://clob.polymarket.com/book"
POLYGON_RPC_URL = "https://polygon-bor-rpc.publicnode.com"
POLYGON_USDC_E = "0x2791bca1f2de4661ed88a30c99a7a9449aa84174"

DEFAULT_CACHE_DIR = Path.home() / ".cache" / "hex_pm_insiders"
DEFAULT_OBSIDIAN_DIR = Path.home() / "Documents" / "HEX-Oracle-Brain" / "🕵️ Форензика"

VALID_EVM_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")

# ---------------------------------------------------------------------------
# Sports & Crypto Price-Ladder Exclusions (adapted & extended from macro_radars.py)
# ---------------------------------------------------------------------------

_SPORTS_SLUG_PREFIXES = (
    "nba-",
    "wnba-",
    "nfl-",
    "nhl-",
    "ahl-",
    "mlb-",
    "epl-",
    "efl-",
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
    "shl-",
    "liiga-",
    "del-",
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
    "bel1-",
    "ere-",
    "por1-",
    "tur1-",
    "sco1-",
    "arg1-",
    "bra1-",
    "mex1-",
    "jpn1-",
    "aus1-",
    "fa-cup-",
    "carabao-",
    "euroleague-",
    "soccer-",
    "football-",
    "rugby-",
    "cricket-",
    "boxing-",
    "tennis-",
    "golf-",
    "snooker-",
    "darts-",
    "cycling-",
    "volleyball-",
    "handball-",
    "esports-",
    "esport-",
    "rl-",
    "cod-",
    "r6-",
    "pubg-",
    "olympics-",
    "wb-",
    "super-bowl-",
    "world-cup-",
    "stanley-cup-",
    "world-series-",
)

_SPORTS_TITLE_RE = re.compile(
    r"(?:\b(?:vs\.?|o/u|over/under|moneyline|handicap|nba|wnba|nfl|nhl|mlb|ufc|mma|atp|wta|epl|efl|ucl|uel|cs2|"
    r"ncaa|ncaab|ncaaf|cfb|cbb|khl|ipl|kbo|npb|valorant|barcelona|villarreal|real madrid|atletico|arsenal|chelsea|"
    r"liverpool|manchester|tottenham|bayern|borussia|psg|juventus|inter milan|ac milan|napoli|club brugge|"
    r"aaron rodgers|sign with a team|end in a draw|super bowl|world cup|stanley cup|world series|playoffs|finals|"
    r"championship|grand prix|boxing|tennis|golf|soccer|football|cricket|rugby|la liga|europa league|"
    r"conference league|relegated|top scorer|ballon d'or|heisman|highest temperature|lowest temperature|"
    r"degrees fahrenheit|degrees celsius|precipitation|snowfall|rainfall|weather|tweets|box office|"
    r"opening weekend|top grossing|rotten tomatoes|grammy|grammys|oscar|oscars|emmy|emmys|views on youtube|"
    r"spotify)\b|\bpost\s+\d+.*tweets\b|\belon musk.*tweets\b|\bfc\s+|\((?:bo3|bo5)\)|\bspread:|"
    r"\bwin on 202\d\b|\bmap\s+\d+\b|\bset\s+\d+\b|counter-strike|premier league|champions league|"
    r"dota 2|league of legends)",
    re.IGNORECASE,
)

_PM_LADDER_ASSET_RE = re.compile(
    r"\b(bitcoin|btc|ethereum|eth|solana|sol|xrp|doge|dogecoin|hype|hyperliquid|bnb|cardano|ada|sui|avax|link|ton)\b",
    re.IGNORECASE,
)
_PM_LADDER_DIR_RE = re.compile(
    r"\b(above|below|under|over|reach|hit|dip to|between|price of|up or down|close above|close below|all time high|ath)\b",
    re.IGNORECASE,
)
_PM_LADDER_SLUGS = (
    "-above-on-",
    "-below-on-",
    "what-price-will-bitcoin",
    "what-price-will-ethereum",
    "what-price-will-solana",
    "what-price-will-xrp",
    "what-price-will-bnb",
    "what-price-will-doge",
    "bitcoin-up-or-down",
    "ethereum-up-or-down",
    "solana-up-or-down",
    "xrp-up-or-down",
    "btc-updown-",
    "eth-updown-",
    "sol-updown-",
    "xrp-updown-",
    "crypto-price-",
)

_CAT_GEOPOL_RE = re.compile(
    r"\b(strike|invade|invasion|war|ceasefire|nuclear|iran|israel|ukraine|russia|china|taiwan|cuba|"
    r"venezuela|north korea|nato|trump|biden|putin|xi|zelensky|election|president|presidential|"
    r"senate|congress|prime minister|parliament|regime|sanctions|military|troops|annex|treaty)\b",
    re.IGNORECASE,
)
_CAT_MACRO_RE = re.compile(
    r"\b(fed|fomc|interest rate|rates|bps|inflation|cpi|pce|gdp|recession|tariff|tariffs|treasury|"
    r"oil|crude|gold|silver|s&p|nasdaq|dow|unemployment|payroll|ecb|boj|rate cut|rate hike)\b",
    re.IGNORECASE,
)
_CAT_REG_CORP_RE = re.compile(
    r"\b(sec|cftc|doj|ftc|fda|antitrust|ipo|merger|acquire|acquisition|bankruptcy|indict|indicted|"
    r"lawsuit|settlement|approve|approval|etf|delist|listing|list on|coinbase|binance|upbit|robinhood|"
    r"ceo|resign|fired|earnings|revenue|market cap)\b",
    re.IGNORECASE,
)
_CAT_TECH_RE = re.compile(
    r"\b(openai|anthropic|claude|gpt|gemini|deepseek|xai|grok|meta|google|apple|nvidia|tesla|spacex|"
    r"starship|microsoft|amazon|ai model|agi|semiconductor|chip|tiktok|iphone)\b",
    re.IGNORECASE,
)
_CAT_CRYPTO_RE = re.compile(
    r"\b(bitcoin|btc|ethereum|eth|solana|sol|crypto|token|satoshi|stablecoin|tether|usdt|usdc|"
    r"polymarket|hyperliquid|airdrop|tge|fdv|mainnet|hack|exploit|defi|foundation|variational|lighter|paradex)\b",
    re.IGNORECASE,
)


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


def is_sports_market(item: dict[str, Any]) -> bool:
    """Return True if a Polymarket market or trade row belongs to sports / entertainment spam."""
    if not isinstance(item, dict):
        return False
    if item.get("sportsMarketType"):
        return True
    slug = str(item.get("slug") or "").strip().lower()
    if slug.startswith(_SPORTS_SLUG_PREFIXES):
        return True
    ev_slug_direct = str(item.get("event_slug") or item.get("eventSlug") or "").strip().lower()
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


def is_crypto_price_ladder(question: str, slug: str = "") -> bool:
    """Return True for crypto strike-price ladders & up/down binary spam, NOT crypto event markets."""
    q = str(question or "")
    s = str(slug or "").lower()
    if any(tok in s for tok in _PM_LADDER_SLUGS):
        return True
    if _PM_LADDER_ASSET_RE.search(q):
        q_low = q.lower()
        if "up or down" in q_low:
            return True
        if "$" in q and _PM_LADDER_DIR_RE.search(q):
            return True
        if re.search(r"\b(above|below)\s+\$?\d", q_low):
            return True
    return False


def classify_market_category(question: str, slug: str = "") -> str:
    hay = f"{question} {slug}"
    if _CAT_REG_CORP_RE.search(hay):
        return "REG/CORP"
    if _CAT_TECH_RE.search(hay):
        return "TECH/AI"
    if _CAT_GEOPOL_RE.search(hay):
        return "GEOPOL"
    if _CAT_MACRO_RE.search(hay):
        return "MACRO"
    if _CAT_CRYPTO_RE.search(hay):
        return "CRYPTO"
    return "WORLD"


def short_addr(addr: str) -> str:
    s = str(addr or "").strip()
    if len(s) <= 12:
        return s
    return f"{s[:6]}..{s[-4:]}"


def fmt_usd(val: float | None) -> str:
    if val is None:
        return "—"
    v = float(val)
    sign = "-" if v < 0 else ""
    av = abs(v)
    if av >= 1_000_000_000:
        return f"{sign}${av / 1_000_000_000:.2f}B"
    if av >= 1_000_000:
        return f"{sign}${av / 1_000_000:.2f}M"
    if av >= 1_000:
        return f"{sign}${av / 1_000:.1f}K"
    return f"{sign}${av:.0f}"


def fmt_duration(sec: float | None) -> str:
    if sec is None:
        return "—"
    s = max(0.0, float(sec))
    if s < 60.0:
        return f"{int(round(s))}s"
    if s < 3600.0:
        return f"{s / 60.0:.0f}m"
    if s < 48 * 3600.0:
        return f"{s / 3600.0:.1f}h"
    return f"{s / 86400.0:.1f}d"


def fmt_cents(px: float) -> str:
    return f"{px * 100.0:.1f}¢"


def parse_iso_ts(raw: Any) -> float | None:
    s = str(raw or "").strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def norm_outcome(outcome: str, outcome_index: int | None = None) -> str:
    o = str(outcome or "").strip()
    if o:
        ol = o.lower()
        if ol == "yes":
            return "Yes"
        if ol == "no":
            return "No"
        return o
    if outcome_index == 0:
        return "Yes"
    if outcome_index == 1:
        return "No"
    return "Yes"


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass
class MarketInfo:
    condition_id: str
    question: str
    slug: str
    event_slug: str
    category: str
    vol_24h: float
    liquidity: float
    end_date: str
    outcomes: list[str] = field(default_factory=list)
    outcome_prices: list[float] = field(default_factory=list)
    clob_token_ids: list[str] = field(default_factory=list)
    active: bool = True
    closed: bool = False

    def price_for_outcome(self, outcome: str, outcome_index: int | None = None) -> float | None:
        ol = str(outcome or "").strip().lower()
        for idx, name in enumerate(self.outcomes):
            if str(name).strip().lower() == ol and idx < len(self.outcome_prices):
                return self.outcome_prices[idx]
        if outcome_index is not None and 0 <= outcome_index < len(self.outcome_prices):
            return self.outcome_prices[outcome_index]
        if ol == "yes" and len(self.outcome_prices) >= 1:
            return self.outcome_prices[0]
        if ol == "no" and len(self.outcome_prices) >= 2:
            return self.outcome_prices[1]
        return None

    def token_for_outcome(self, outcome: str, outcome_index: int | None = None) -> str:
        ol = str(outcome or "").strip().lower()
        for idx, name in enumerate(self.outcomes):
            if str(name).strip().lower() == ol and idx < len(self.clob_token_ids):
                return str(self.clob_token_ids[idx])
        if outcome_index is not None and 0 <= outcome_index < len(self.clob_token_ids):
            return str(self.clob_token_ids[outcome_index])
        if ol == "yes" and len(self.clob_token_ids) >= 1:
            return str(self.clob_token_ids[0])
        if ol == "no" and len(self.clob_token_ids) >= 2:
            return str(self.clob_token_ids[1])
        return ""


@dataclass
class CandidateEntry:
    wallet: str
    condition_id: str
    outcome: str
    outcome_index: int | None = None
    token_id: str = ""
    bet_usd: float = 0.0
    holder_usd: float = 0.0
    price: float = 0.0
    first_ts: int | None = None
    last_ts: int | None = None
    fills: int = 0
    source: str = "trade"  # trade | holder | both
    trader_name: str = ""
    market_question: str = ""
    event_slug: str = ""
    market_vol_24h: float = 0.0
    market_liq: float = 0.0
    category: str = "WORLD"
    end_date: str = ""


@dataclass
class WalletIntel:
    wallet: str
    name: str = ""
    x_username: str = ""
    n_acts: int = 0
    n_mkts: int = 0
    wallet_age_sec: float | None = None
    age_is_lower_bound: bool = False
    split_merge_here: int = 0
    split_merge_total: int = 0
    target_side_usd: float = 0.0
    opposite_side_usd: float = 0.0
    hedged_markets_count: int = 0
    portfolio_usd: float = 0.0
    market_pos_usd: float = 0.0
    market_avg_px: float = 0.0
    conviction_pct: float = 0.0
    all_time_pnl: float | None = None
    all_time_vol: float = 0.0
    rank_pnl: int = 0
    roi: float | None = None
    is_rejected: bool = False
    reject_reason: str = ""
    polygon_usdc_e: float | None = None
    polygon_is_contract: bool | None = None
    polygon_nonce: int | None = None
    first_entry_ts: int | None = None


@dataclass
class StealthInsiderSignal:
    entry: CandidateEntry
    intel: WalletIntel
    effective_usd: float
    impact_ratio: float
    stealth_score: float
    clob_spread_c: float | None = None
    clob_depth_5c_usd: float | None = None
    reasons: list[str] = field(default_factory=list)


@dataclass
class FreshClusterSignal:
    condition_id: str
    outcome: str
    market_question: str
    event_slug: str
    category: str
    market_vol_24h: float
    market_liq: float
    end_date: str
    mode: str  # trade_window | co_holders | trade_window+co_holders
    wallet_count: int
    combined_usd: float
    impact_ratio: float
    price_min: float
    price_max: float
    weighted_avg_price: float
    timing_spread_sec: int | None
    cluster_score: float
    clob_spread_c: float | None = None
    clob_depth_5c_usd: float | None = None
    members: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class NicheSniperSignal:
    entry: CandidateEntry
    intel: WalletIntel
    effective_usd: float
    roi: float | None
    sniper_score: float
    clob_spread_c: float | None = None
    clob_depth_5c_usd: float | None = None
    reasons: list[str] = field(default_factory=list)


@dataclass
class ScanSummary:
    scanned_at_utc: str
    markets_fetched: int = 0
    excluded_sports: int = 0
    excluded_ladders: int = 0
    excluded_expired: int = 0
    markets_scanned: int = 0
    global_trades_seen: int = 0
    candidates_found: int = 0
    wallets_profiled: int = 0
    rejected_total: int = 0
    rejected_by_reason: dict[str, int] = field(default_factory=dict)
    markets: list[MarketInfo] = field(default_factory=list)
    stealth_signals: list[StealthInsiderSignal] = field(default_factory=list)
    cluster_signals: list[FreshClusterSignal] = field(default_factory=list)
    sniper_signals: list[NicheSniperSignal] = field(default_factory=list)
    rejected_samples: list[dict[str, Any]] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Disk Cache
# ---------------------------------------------------------------------------


class DiskCache:
    def __init__(
        self,
        root: Path = DEFAULT_CACHE_DIR,
        ttl_sec: int = 1800,
        enabled: bool = True,
    ) -> None:
        self.root = root
        self.ttl_sec = ttl_sec
        self.enabled = enabled
        if self.enabled:
            self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return self.root / f"{h}.json"

    def get(self, key: str, ttl_override: int | None = None) -> Any | None:
        if not self.enabled:
            return None
        p = self._path(key)
        if not p.exists():
            return None
        ttl = self.ttl_sec if ttl_override is None else ttl_override
        try:
            if time.time() - p.stat().st_mtime > ttl:
                return None
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            return None

    def set(self, key: str, value: Any) -> None:
        if not self.enabled:
            return
        p = self._path(key)
        try:
            p.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Pure-Python Forensic Parsers & Detectors (100% Unit-Tested)
# ---------------------------------------------------------------------------


def classify_mm_or_noise(intel: WalletIntel) -> tuple[bool, str]:
    """Anti-MM / Anti-Noise filter.

    Rejects:
      1. SPLIT/MERGE market makers (any SPLIT/MERGE on target market or >= 2 overall).
      2. Two-sided hedgers (both YES & NO >= $500 and min/max ratio >= 0.25 on target
         market, or >= 2 two-sided hedged markets in open positions).
      3. High-churn spray accounts (n_acts >= 50 and n_mkts >= 15 with negative/flat PnL).
    """
    if intel.split_merge_here >= 1 or intel.split_merge_total >= 2:
        return True, "split_merge_mm"

    s1 = max(float(intel.target_side_usd or 0.0), float(intel.opposite_side_usd or 0.0))
    s2 = min(float(intel.target_side_usd or 0.0), float(intel.opposite_side_usd or 0.0))
    if s2 >= 500.0 and s1 > 0.0 and (s2 / s1) >= 0.25:
        return True, "two_sided_hedge"
    if intel.hedged_markets_count >= 2:
        return True, "two_sided_hedge"

    if intel.n_acts >= 50 and intel.n_mkts >= 15:
        if intel.all_time_pnl is None or float(intel.all_time_pnl) <= 250.0:
            return True, "high_churn_spray"

    return False, ""


def parse_wallet_intel(
    wallet: str,
    target_cond_id: str,
    target_outcome: str,
    act_rows: list[dict[str, Any]] | None,
    pos_rows: list[dict[str, Any]] | None,
    val_data: dict[str, Any] | None,
    lb_data: dict[str, Any] | None,
    now: float,
    recent_bet_usd: float = 0.0,
    last_trade_ts: int | None = None,
) -> WalletIntel:
    """Parse raw v2 activity, positions, value, and leaderboard payloads into WalletIntel."""
    intel = WalletIntel(wallet=wallet.lower())
    cid = str(target_cond_id or "").strip()
    out_low = str(target_outcome or "").strip().lower()

    if isinstance(lb_data, dict):
        if lb_data.get("user_name"):
            intel.name = str(lb_data.get("user_name") or "").strip()
        if lb_data.get("x_username"):
            intel.x_username = str(lb_data.get("x_username") or "").strip()
        if lb_data.get("pnl") is not None:
            try:
                intel.all_time_pnl = float(lb_data.get("pnl"))
            except (TypeError, ValueError):
                pass
        try:
            intel.all_time_vol = float(lb_data.get("volume") or 0.0)
        except (TypeError, ValueError):
            intel.all_time_vol = 0.0
        try:
            intel.rank_pnl = int(lb_data.get("rank_pnl") or lb_data.get("rank") or 0)
        except (TypeError, ValueError):
            intel.rank_pnl = 0
        if intel.all_time_pnl is not None and intel.all_time_vol > 0.0:
            intel.roi = intel.all_time_pnl / intel.all_time_vol

    mkts_seen: set[str] = set()
    earliest_ts_vals: list[float] = []
    target_entry_ts_vals: list[int] = []

    if isinstance(act_rows, list) and act_rows:
        intel.n_acts = len(act_rows)
        if intel.n_acts >= 50:
            intel.age_is_lower_bound = True
        for a in act_rows:
            if not isinstance(a, dict):
                continue
            if not intel.name:
                nm = str(a.get("name") or a.get("pseudonym") or "").strip()
                if nm:
                    intel.name = nm
            a_cid = str(a.get("condition_id") or "").strip()
            if a_cid:
                mkts_seen.add(a_cid)
            try:
                ts_v = float(a.get("timestamp") or 0.0)
            except (TypeError, ValueError):
                ts_v = 0.0
            if ts_v > 1_000_000_000.0:
                earliest_ts_vals.append(ts_v)
                if a_cid == cid and str(a.get("side") or "").strip().upper() == "BUY":
                    a_out = str(a.get("outcome") or "").strip().lower()
                    if not a_out or a_out == out_low:
                        target_entry_ts_vals.append(int(ts_v))
            atype = str(a.get("type") or "").strip().upper()
            if atype in ("SPLIT", "MERGE"):
                intel.split_merge_total += 1
                if a_cid == cid:
                    intel.split_merge_here += 1

    pos_sum_usd = 0.0
    sides_by_cond: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    if isinstance(pos_rows, list):
        for p in pos_rows:
            if not isinstance(p, dict):
                continue
            if not intel.name and p.get("name"):
                intel.name = str(p.get("name") or "").strip()
            p_cid = str(p.get("condition_id") or "").strip()
            try:
                cval = float(p.get("current_value") or 0.0)
            except (TypeError, ValueError):
                cval = 0.0
            if cval <= 0.0:
                try:
                    cval = float(p.get("current_size") or 0.0) * float(
                        p.get("current_price") or p.get("avg_price") or 0.0
                    )
                except (TypeError, ValueError):
                    cval = 0.0
            if cval <= 0.0:
                continue
            pos_sum_usd += cval
            if p_cid:
                mkts_seen.add(p_cid)
            p_out = str(p.get("outcome") or "").strip().lower()
            if not p_out:
                idx = p.get("outcome_index")
                p_out = "yes" if idx == 0 else ("no" if idx == 1 else f"idx_{idx}")
            if p_cid:
                sides_by_cond[p_cid][p_out] += cval
            try:
                fe = float(p.get("first_entry_at") or 0.0)
                if fe > 1_000_000_000.0:
                    earliest_ts_vals.append(fe)
            except (TypeError, ValueError):
                fe = 0.0

            if p_cid == cid:
                matches_target = (
                    p_out == out_low
                    or (out_low == "yes" and p.get("outcome_index") == 0)
                    or (out_low == "no" and p.get("outcome_index") == 1)
                )
                if matches_target:
                    intel.market_pos_usd += cval
                    intel.target_side_usd += cval
                    try:
                        ap = float(p.get("avg_price") or 0.0)
                        if 0.0 < ap < 1.0:
                            intel.market_avg_px = ap
                    except (TypeError, ValueError):
                        pass
                    if fe > 1_000_000_000.0:
                        target_entry_ts_vals.append(int(fe))
                else:
                    intel.opposite_side_usd += cval

    hedged_cnt = 0
    for cond_sides in sides_by_cond.values():
        if len(cond_sides) >= 2:
            vals = sorted(cond_sides.values(), reverse=True)
            if vals[1] >= 500.0 and vals[0] > 0.0 and (vals[1] / vals[0]) >= 0.25:
                hedged_cnt += 1
    intel.hedged_markets_count = hedged_cnt

    intel.n_mkts = len(mkts_seen)
    if earliest_ts_vals:
        intel.wallet_age_sec = max(0.0, float(now) - min(earliest_ts_vals))
    if target_entry_ts_vals:
        intel.first_entry_ts = min(target_entry_ts_vals)

    val_usd = 0.0
    if isinstance(val_data, dict):
        try:
            val_usd = float(val_data.get("value") or 0.0)
        except (TypeError, ValueError):
            val_usd = 0.0
    intel.portfolio_usd = max(val_usd, pos_sum_usd)

    stake_for_conv = intel.market_pos_usd
    if stake_for_conv <= 0.0 and recent_bet_usd > 0.0:
        if last_trade_ts is not None and (now - float(last_trade_ts)) <= 600.0:
            stake_for_conv = recent_bet_usd
    if stake_for_conv > 0.0:
        denom = max(intel.portfolio_usd, stake_for_conv)
        if denom > 0.0:
            intel.conviction_pct = min(100.0, round((stake_for_conv / denom) * 100.0, 1))

    is_rej, rej_reason = classify_mm_or_noise(intel)
    intel.is_rejected = is_rej
    intel.reject_reason = rej_reason
    return intel


def compute_stealth_impact(bet_usd: float, market_vol_24h: float) -> float:
    """Stealth Impact Ratio = bet_usd / max(market_vol_24h, 1000)."""
    return max(0.0, float(bet_usd or 0.0)) / max(float(market_vol_24h or 0.0), 1000.0)


def detect_stealth_fresh_insiders(
    entries: list[CandidateEntry],
    intel_map: dict[tuple[str, str, str], WalletIntel],
    *,
    min_bet_usd: float = 1500.0,
    max_mkts: int = 3,
    min_conviction_pct: float = 65.0,
    min_price: float = 0.04,
    max_price: float = 0.78,
) -> list[StealthInsiderSignal]:
    """Detector A — Stealth Fresh / Concentrated Insider."""
    signals: list[StealthInsiderSignal] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for entry in entries:
        out_n = norm_outcome(entry.outcome, entry.outcome_index)
        key = (entry.wallet.lower(), entry.condition_id, out_n)
        if key in seen_keys:
            continue
        intel = intel_map.get(key)
        if intel is None or intel.is_rejected:
            continue

        effective_usd = max(float(entry.bet_usd or 0.0), float(entry.holder_usd or 0.0), float(intel.market_pos_usd or 0.0))
        px = float(entry.price or intel.market_avg_px or 0.0)
        if effective_usd < min_bet_usd:
            continue
        if not (min_price <= px <= max_price):
            continue
        if not (0 < intel.n_mkts <= max_mkts):
            continue
        if intel.conviction_pct < min_conviction_pct:
            continue

        impact = compute_stealth_impact(effective_usd, entry.market_vol_24h)
        impact_pts = min(45.0, impact * 200.0)
        size_pts = min(25.0, max(0.0, math.log10(max(effective_usd, 1000.0) / 1000.0) * 15.0))
        focus_pts = 18.0 if intel.n_mkts == 1 else (12.0 if intel.n_mkts == 2 else 6.0)
        fresh_pts = 8.0 if (0 < intel.n_acts <= 6 or (intel.wallet_age_sec is not None and not intel.age_is_lower_bound and intel.wallet_age_sec <= 7 * 86400.0)) else 0.0
        conv_pts = 7.0 if intel.conviction_pct >= 90.0 else (4.0 if intel.conviction_pct >= 75.0 else 1.5)
        asym_pts = 7.0 if (0.04 <= px <= 0.45) else 2.0
        score = round(impact_pts + size_pts + focus_pts + fresh_pts + conv_pts + asym_pts, 1)

        reasons: list[str] = [
            f"{intel.n_mkts} mkt{'s' if intel.n_mkts != 1 else ''}",
            f"conv {intel.conviction_pct:.0f}%",
            f"impact {impact * 100.0:.1f}% of 24h vol",
        ]
        if fresh_pts > 0:
            reasons.append("fresh wallet")
        if px <= 0.45:
            reasons.append(f"underdog {px * 100.0:.0f}¢")

        seen_keys.add(key)
        signals.append(
            StealthInsiderSignal(
                entry=entry,
                intel=intel,
                effective_usd=round(effective_usd, 2),
                impact_ratio=round(impact, 4),
                stealth_score=score,
                reasons=reasons,
            )
        )

    signals.sort(key=lambda s: (s.stealth_score, s.impact_ratio, s.effective_usd), reverse=True)
    return signals


def detect_same_outcome_clusters(
    entries: list[CandidateEntry],
    intel_map: dict[tuple[str, str, str], WalletIntel],
    *,
    window_sec: int = 21_600,
    max_wallet_mkts: int = 4,
    min_member_usd: float = 500.0,
    min_combined_usd: float = 2000.0,
    min_price: float = 0.03,
    max_price: float = 0.88,
) -> list[FreshClusterSignal]:
    """Detector B — Same-Outcome Fresh Cluster (Sybil / Split-Order Coordination).

    Finds >= 2 distinct fresh/concentrated non-MM wallets (n_mkts <= 4) buying the exact
    same (condition_id, outcome) within <= 6h OR co-holding top positions via v2/holders.
    """
    grouped: dict[tuple[str, str], dict[str, dict[str, Any]]] = defaultdict(dict)
    meta_by_group: dict[tuple[str, str], CandidateEntry] = {}

    for entry in entries:
        out_n = norm_outcome(entry.outcome, entry.outcome_index)
        w = entry.wallet.lower()
        key = (w, entry.condition_id, out_n)
        intel = intel_map.get(key)
        if intel is None or intel.is_rejected:
            continue
        if not (0 < intel.n_mkts <= max_wallet_mkts):
            continue
        effective_usd = max(float(entry.bet_usd or 0.0), float(entry.holder_usd or 0.0), float(intel.market_pos_usd or 0.0))
        px = float(entry.price or intel.market_avg_px or 0.0)
        if effective_usd < min_member_usd:
            continue
        if not (min_price <= px <= max_price):
            continue

        gkey = (entry.condition_id, out_n)
        meta_by_group.setdefault(gkey, entry)
        ts_val = entry.first_ts or entry.last_ts or intel.first_entry_ts
        in_holders = entry.source in ("holder", "both")
        has_trade = entry.source in ("trade", "both") and (entry.first_ts is not None or entry.last_ts is not None)

        prev = grouped[gkey].get(w)
        if prev is None:
            grouped[gkey][w] = {
                "wallet": w,
                "name": intel.name or entry.trader_name or short_addr(w),
                "usd": round(effective_usd, 2),
                "price": px,
                "n_mkts": intel.n_mkts,
                "n_acts": intel.n_acts,
                "conviction_pct": intel.conviction_pct,
                "wallet_age_sec": intel.wallet_age_sec,
                "ts": int(ts_val) if ts_val else None,
                "has_trade_ts": has_trade,
                "in_holders": in_holders,
                "source": entry.source,
            }
        else:
            prev["usd"] = round(max(prev["usd"], effective_usd), 2)
            prev["in_holders"] = prev["in_holders"] or in_holders
            prev["has_trade_ts"] = prev["has_trade_ts"] or has_trade
            if prev["in_holders"] and prev["has_trade_ts"]:
                prev["source"] = "both"
            if ts_val and (prev["ts"] is None or int(ts_val) < prev["ts"]):
                prev["ts"] = int(ts_val)

    clusters: list[FreshClusterSignal] = []

    for (cid, out_n), wallet_map in grouped.items():
        members_all = list(wallet_map.values())
        if len(members_all) < 2:
            continue

        # 1. Best <= 6h timed cluster among entries with timestamps
        timed = sorted([m for m in members_all if m["ts"] is not None], key=lambda m: int(m["ts"]))
        best_window: list[dict[str, Any]] = []
        best_window_usd = 0.0
        for i in range(len(timed)):
            t0 = int(timed[i]["ts"])
            win = [m for m in timed[i:] if int(m["ts"]) - t0 <= window_sec]
            if len(win) >= 2:
                w_usd = sum(float(m["usd"]) for m in win)
                if (len(win) > len(best_window)) or (len(win) == len(best_window) and w_usd > best_window_usd):
                    best_window = win
                    best_window_usd = w_usd

        # 2. Top co-holders discovered via v2/holders
        co_holders = [m for m in members_all if m["in_holders"]]

        chosen: list[dict[str, Any]] = []
        mode = ""
        timing_spread: int | None = None

        if len(best_window) >= 2 and len(co_holders) >= 2:
            merged_by_w = {m["wallet"]: m for m in best_window}
            for ch in co_holders:
                merged_by_w.setdefault(ch["wallet"], ch)
            chosen = list(merged_by_w.values())
            mode = "trade_window+co_holders"
            win_ts = [int(m["ts"]) for m in best_window if m["ts"] is not None]
            timing_spread = (max(win_ts) - min(win_ts)) if len(win_ts) >= 2 else None
        elif len(best_window) >= 2:
            chosen = best_window
            mode = "trade_window"
            win_ts = [int(m["ts"]) for m in best_window if m["ts"] is not None]
            timing_spread = (max(win_ts) - min(win_ts)) if len(win_ts) >= 2 else None
        elif len(co_holders) >= 2:
            chosen = co_holders
            mode = "co_holders"
            ch_ts = [int(m["ts"]) for m in co_holders if m["ts"] is not None]
            timing_spread = (max(ch_ts) - min(ch_ts)) if len(ch_ts) >= 2 else None
        else:
            continue

        combined_usd = sum(float(m["usd"]) for m in chosen)
        if combined_usd < min_combined_usd:
            continue

        chosen.sort(key=lambda m: float(m["usd"]), reverse=True)
        prices = [float(m["price"]) for m in chosen if float(m["price"]) > 0.0]
        if not prices:
            continue
        px_min = min(prices)
        px_max = max(prices)
        w_avg_px = sum(float(m["price"]) * float(m["usd"]) for m in chosen) / max(combined_usd, 1.0)

        ref = meta_by_group[(cid, out_n)]
        impact = compute_stealth_impact(combined_usd, ref.market_vol_24h)
        avg_mkts = sum(int(m["n_mkts"]) for m in chosen) / len(chosen)

        wallet_pts = min(35.0, len(chosen) * 11.0)
        impact_pts = min(30.0, impact * 150.0)
        size_pts = min(20.0, max(0.0, math.log10(max(combined_usd, 1000.0) / 1000.0) * 12.0))
        tight_pts = 0.0
        if timing_spread is not None:
            if timing_spread <= 1800:
                tight_pts = 15.0
            elif timing_spread <= 7200:
                tight_pts = 10.0
            elif timing_spread <= window_sec:
                tight_pts = 6.0
        focus_pts = max(0.0, (4.5 - avg_mkts) * 3.0)
        score = round(wallet_pts + impact_pts + size_pts + tight_pts + focus_pts, 1)

        clusters.append(
            FreshClusterSignal(
                condition_id=cid,
                outcome=out_n,
                market_question=ref.market_question or cid,
                event_slug=ref.event_slug,
                category=ref.category,
                market_vol_24h=ref.market_vol_24h,
                market_liq=ref.market_liq,
                end_date=ref.end_date,
                mode=mode,
                wallet_count=len(chosen),
                combined_usd=round(combined_usd, 2),
                impact_ratio=round(impact, 4),
                price_min=round(px_min, 4),
                price_max=round(px_max, 4),
                weighted_avg_price=round(w_avg_px, 4),
                timing_spread_sec=timing_spread,
                cluster_score=score,
                members=chosen,
            )
        )

    clusters.sort(key=lambda c: (c.cluster_score, c.wallet_count, c.combined_usd), reverse=True)
    return clusters


def detect_niche_snipers(
    entries: list[CandidateEntry],
    intel_map: dict[tuple[str, str, str], WalletIntel],
    *,
    max_mkts: int = 12,
    min_pnl_usd: float = 5000.0,
    min_roi: float = 0.15,
    min_roi_vol: float = 1000.0,
    min_conviction_pct: float = 40.0,
    min_bet_usd: float = 1000.0,
    min_price: float = 0.03,
    max_price: float = 0.85,
) -> list[NicheSniperSignal]:
    """Detector C — High-Calibration Niche Sniper."""
    signals: list[NicheSniperSignal] = []
    seen_keys: set[tuple[str, str, str]] = set()

    for entry in entries:
        out_n = norm_outcome(entry.outcome, entry.outcome_index)
        key = (entry.wallet.lower(), entry.condition_id, out_n)
        if key in seen_keys:
            continue
        intel = intel_map.get(key)
        if intel is None or intel.is_rejected:
            continue
        if not (0 < intel.n_mkts <= max_mkts):
            continue
        if intel.conviction_pct < min_conviction_pct:
            continue

        effective_usd = max(float(entry.bet_usd or 0.0), float(entry.holder_usd or 0.0), float(intel.market_pos_usd or 0.0))
        px = float(entry.price or intel.market_avg_px or 0.0)
        if effective_usd < min_bet_usd:
            continue
        if not (min_price <= px <= max_price):
            continue

        pnl = intel.all_time_pnl
        if pnl is None or pnl <= 0.0:
            continue
        roi = (pnl / intel.all_time_vol) if intel.all_time_vol > 0.0 else None
        meets_pnl = pnl >= min_pnl_usd
        meets_roi = roi is not None and intel.all_time_vol >= min_roi_vol and roi >= min_roi
        if not (meets_pnl or meets_roi):
            continue

        pnl_pts = min(35.0, max(0.0, math.log10(max(pnl, 100.0) / 100.0) * 12.0))
        roi_pts = min(25.0, (roi * 60.0) if roi is not None else 0.0)
        conv_pts = min(20.0, intel.conviction_pct * 0.2)
        sel_pts = max(2.0, (13.0 - intel.n_mkts) * 1.5)
        size_pts = min(15.0, max(0.0, math.log10(max(effective_usd, 1000.0) / 1000.0) * 10.0))
        score = round(pnl_pts + roi_pts + conv_pts + sel_pts + size_pts, 1)

        reasons: list[str] = [f"PnL +{fmt_usd(pnl)}"]
        if roi is not None:
            reasons.append(f"ROI {roi * 100.0:.1f}%")
        reasons.append(f"{intel.n_mkts} mkts")
        reasons.append(f"conv {intel.conviction_pct:.0f}%")

        seen_keys.add(key)
        signals.append(
            NicheSniperSignal(
                entry=entry,
                intel=intel,
                effective_usd=round(effective_usd, 2),
                roi=round(roi, 4) if roi is not None else None,
                sniper_score=score,
                reasons=reasons,
            )
        )

    signals.sort(key=lambda s: (s.sniper_score, float(s.intel.all_time_pnl or 0.0)), reverse=True)
    return signals


# ---------------------------------------------------------------------------
# Live Async Client (Polite Pacing + DiskCache)
# ---------------------------------------------------------------------------


class PolymarketForensicsClient:
    def __init__(
        self,
        cache: DiskCache,
        concurrency: int = 4,
        pace_sec: float = 0.06,
    ) -> None:
        self.cache = cache
        self.sem = asyncio.Semaphore(concurrency)
        self.pace_sec = pace_sec
        self._client: httpx.AsyncClient | None = None

    async def __aenter__(self) -> PolymarketForensicsClient:
        self._client = httpx.AsyncClient(
            timeout=15.0,
            headers={"User-Agent": "hex-oracle-pm-forensics/1.0"},
        )
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    async def _get_json(
        self,
        url: str,
        params: dict[str, Any] | None = None,
        *,
        cache_ttl: int | None = None,
    ) -> Any:
        assert self._client is not None
        sorted_items = sorted((str(k), str(v)) for k, v in (params or {}).items())
        ckey = f"GET:{url}:{json.dumps(sorted_items)}"
        cached = self.cache.get(ckey, ttl_override=cache_ttl)
        if cached is not None:
            return cached

        for attempt in range(3):
            async with self.sem:
                if self.pace_sec > 0:
                    await asyncio.sleep(self.pace_sec)
                try:
                    resp = await self._client.get(url, params=params, timeout=15.0)
                    if resp.status_code == 200:
                        data = resp.json()
                        self.cache.set(ckey, data)
                        return data
                    if resp.status_code in (429, 502, 503, 504) and attempt < 2:
                        await asyncio.sleep(0.6 * (attempt + 1))
                        continue
                    return None
                except Exception:
                    if attempt < 2:
                        await asyncio.sleep(0.4 * (attempt + 1))
                        continue
                    return None
        return None

    async def fetch_active_markets_pages(self, pages: int = 4) -> list[dict[str, Any]]:
        tasks = [
            self._get_json(
                PM_MARKETS_URL,
                {
                    "active": "true",
                    "closed": "false",
                    "order": "volume24hr",
                    "ascending": "false",
                    "limit": 100,
                    "offset": offset,
                },
                cache_ttl=900,
            )
            for offset in range(0, pages * 100, 100)
        ]
        results = await asyncio.gather(*tasks)
        out: list[dict[str, Any]] = []
        for chunk in results:
            if isinstance(chunk, list):
                out.extend(m for m in chunk if isinstance(m, dict))
        return out

    async def fetch_market_by_condition_id(self, cond_id: str) -> dict[str, Any] | None:
        rows = await self._get_json(
            PM_MARKETS_URL,
            {"condition_ids": cond_id, "limit": 1},
            cache_ttl=1800,
        )
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            return rows[0]
        return None

    async def fetch_global_large_trades(
        self,
        min_cash: int = 1500,
        max_pages: int = 3,
        limit: int = 500,
    ) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        cursor: str | None = None
        for _ in range(max_pages):
            params: dict[str, Any] = {
                "limit": limit,
                "filterType": "CASH",
                "filterAmount": int(min_cash),
            }
            if cursor:
                params["cursor"] = cursor
            payload = await self._get_json(PM_TRADES_URL, params, cache_ttl=300)
            if not isinstance(payload, dict):
                break
            chunk = payload.get("data") or []
            if not isinstance(chunk, list) or not chunk:
                break
            rows.extend(r for r in chunk if isinstance(r, dict))
            pag = payload.get("pagination") or {}
            next_cur = pag.get("next_cursor") if isinstance(pag, dict) else None
            if not next_cur or not pag.get("has_more"):
                break
            cursor = str(next_cur)
        return rows

    async def fetch_market_buys(self, cond_id: str, limit: int = 60) -> list[dict[str, Any]]:
        payload = await self._get_json(
            PM_TRADES_URL,
            {"condition_id": cond_id, "side": "BUY", "limit": limit},
            cache_ttl=600,
        )
        rows = (payload or {}).get("data") if isinstance(payload, dict) else None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    async def fetch_market_holders(self, cond_id: str, limit: int = 12) -> list[dict[str, Any]]:
        payload = await self._get_json(
            PM_HOLDERS_URL,
            {"condition_id": cond_id, "limit": limit},
            cache_ttl=1800,
        )
        rows = (payload or {}).get("data") if isinstance(payload, dict) else None
        return [r for r in rows if isinstance(r, dict)] if isinstance(rows, list) else []

    async def fetch_wallet_raw_bundle(self, wallet: str) -> dict[str, Any]:
        w = wallet.lower()
        act_j, pos_j, val_j, lb_j = await asyncio.gather(
            self._get_json(PM_ACTIVITY_URL, {"user": w, "limit": 50}, cache_ttl=1800),
            self._get_json(PM_POSITIONS_URL, {"user": w, "limit": 50}, cache_ttl=1800),
            self._get_json(PM_VALUE_URL, {"user": w}, cache_ttl=1800),
            self._get_json(PM_LEADERBOARD_URL, {"user": w, "timePeriod": "ALL"}, cache_ttl=3600),
        )
        return {
            "act": (act_j or {}).get("data") if isinstance(act_j, dict) else [],
            "pos": (pos_j or {}).get("data") if isinstance(pos_j, dict) else [],
            "val": (val_j or {}).get("data") if isinstance(val_j, dict) else {},
            "lb": (lb_j or {}).get("data") if isinstance(lb_j, dict) else {},
        }

    async def fetch_clob_book(self, token_id: str) -> dict[str, float | None]:
        tid = str(token_id or "").strip()
        if not tid:
            return {"spread_c": None, "depth_5c_usd": None}
        data = await self._get_json(PM_CLOB_BOOK_URL, {"token_id": tid}, cache_ttl=300)
        if not isinstance(data, dict):
            return {"spread_c": None, "depth_5c_usd": None}
        bids: list[tuple[float, float]] = []
        asks: list[tuple[float, float]] = []
        for row in data.get("bids") or []:
            try:
                px, sz = float(row["price"]), float(row["size"])
                if px > 0 and sz > 0:
                    bids.append((px, sz))
            except (TypeError, ValueError, KeyError):
                continue
        for row in data.get("asks") or []:
            try:
                px, sz = float(row["price"]), float(row["size"])
                if px > 0 and sz > 0:
                    asks.append((px, sz))
            except (TypeError, ValueError, KeyError):
                continue
        if not bids or not asks:
            return {"spread_c": None, "depth_5c_usd": None}
        best_bid = max(px for px, _ in bids)
        best_ask = min(px for px, _ in asks)
        spread_c = round(max(0.0, (best_ask - best_bid) * 100.0), 1)
        bid_5c = sum(px * sz for px, sz in bids if (best_bid - px) <= 0.05)
        ask_5c = sum(px * sz for px, sz in asks if (px - best_ask) <= 0.05)
        return {"spread_c": spread_c, "depth_5c_usd": round(bid_5c + ask_5c, 2)}

    async def fetch_polygon_wallet_meta(self, wallet: str) -> dict[str, Any]:
        """Optional Polygon PublicNode RPC check: idle USDC.e balance, bytecode (proxy vs EOA), nonce."""
        assert self._client is not None
        w = wallet.lower()
        if not VALID_EVM_RE.match(w):
            return {}
        ckey = f"POLYGON_RPC:{w}"
        cached = self.cache.get(ckey, ttl_override=3600)
        if cached is not None:
            return cached

        call_data = "0x70a08231" + w[2:].rjust(64, "0")
        payload = [
            {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": POLYGON_USDC_E, "data": call_data}, "latest"]},
            {"jsonrpc": "2.0", "id": 2, "method": "eth_getCode", "params": [w, "latest"]},
            {"jsonrpc": "2.0", "id": 3, "method": "eth_getTransactionCount", "params": [w, "latest"]},
        ]
        out: dict[str, Any] = {"usdc_e": None, "is_contract": None, "nonce": None}
        async with self.sem:
            if self.pace_sec > 0:
                await asyncio.sleep(self.pace_sec)
            try:
                resp = await self._client.post(POLYGON_RPC_URL, json=payload, timeout=10.0)
                if resp.status_code != 200:
                    return out
                items = resp.json()
                if not isinstance(items, list):
                    return out
                by_id = {it.get("id"): it.get("result") for it in items if isinstance(it, dict)}
                raw_bal = by_id.get(1)
                if isinstance(raw_bal, str) and raw_bal.startswith("0x"):
                    out["usdc_e"] = round(int(raw_bal, 16) / 1_000_000.0, 2)
                raw_code = by_id.get(2)
                if isinstance(raw_code, str) and raw_code.startswith("0x"):
                    out["is_contract"] = len(raw_code) > 2
                raw_nonce = by_id.get(3)
                if isinstance(raw_nonce, str) and raw_nonce.startswith("0x"):
                    out["nonce"] = int(raw_nonce, 16)
                self.cache.set(ckey, out)
            except Exception:
                return out
        return out


# ---------------------------------------------------------------------------
# Live Orchestration
# ---------------------------------------------------------------------------


def parse_gamma_market(raw: dict[str, Any]) -> MarketInfo | None:
    cid = str(raw.get("conditionId") or "").strip()
    if not cid:
        return None
    question = str(raw.get("question") or cid).strip()
    evs = raw.get("events") or []
    ev_slug = ""
    if isinstance(evs, list) and evs and isinstance(evs[0], dict):
        ev_slug = str(evs[0].get("slug") or "").strip()
    slug = str(raw.get("slug") or "").strip()
    final_ev_slug = ev_slug or slug
    try:
        vol24 = float(raw.get("volume24hr") or 0.0)
    except (TypeError, ValueError):
        vol24 = 0.0
    try:
        liq = float(raw.get("liquidityNum") or raw.get("liquidity") or 0.0)
    except (TypeError, ValueError):
        liq = 0.0
    outcomes = [str(o).strip() for o in _parse_json_list(raw.get("outcomes"))]
    prices: list[float] = []
    for p in _parse_json_list(raw.get("outcomePrices")):
        try:
            prices.append(float(p))
        except (TypeError, ValueError):
            prices.append(0.0)
    tids = [str(t).strip() for t in _parse_json_list(raw.get("clobTokenIds"))]
    return MarketInfo(
        condition_id=cid,
        question=question,
        slug=slug,
        event_slug=final_ev_slug,
        category=classify_market_category(question, final_ev_slug),
        vol_24h=vol24,
        liquidity=liq,
        end_date=str(raw.get("endDate") or ""),
        outcomes=outcomes,
        outcome_prices=prices,
        clob_token_ids=tids,
        active=bool(raw.get("active", True)),
        closed=bool(raw.get("closed", False)),
    )


def select_target_markets(
    raw_markets: list[dict[str, Any]],
    now: float,
    max_markets: int = 40,
    max_per_event: int = 3,
) -> tuple[list[MarketInfo], dict[str, MarketInfo], dict[str, int]]:
    """Filter active non-sports/non-ladder markets and balance high-vol & mid-cap niche markets."""
    counts = {"fetched": len(raw_markets), "sports": 0, "ladders": 0, "expired": 0}
    eligible: list[MarketInfo] = []
    all_valid_map: dict[str, MarketInfo] = {}
    seen_cids: set[str] = set()

    for raw in raw_markets:
        cid = str(raw.get("conditionId") or "").strip()
        if not cid or cid in seen_cids:
            continue
        seen_cids.add(cid)
        if raw.get("closed") is True or raw.get("active") is False:
            counts["expired"] += 1
            continue
        end_ts = parse_iso_ts(raw.get("endDate"))
        if end_ts is not None and end_ts <= now:
            counts["expired"] += 1
            continue
        if is_sports_market(raw):
            counts["sports"] += 1
            continue
        m = parse_gamma_market(raw)
        if m is None:
            continue
        if is_crypto_price_ladder(m.question, m.event_slug or m.slug):
            counts["ladders"] += 1
            continue
        all_valid_map[m.condition_id] = m
        # Skip effectively settled markets (e.g., 99% vs 1%) for active scanning
        p0 = m.outcome_prices[0] if m.outcome_prices else 0.5
        if not (0.03 <= p0 <= 0.97):
            continue
        if m.liquidity < 1500.0 and m.vol_24h < 2500.0:
            continue
        eligible.append(m)

    # Balance: half top high-volume active markets, half mid-cap niche markets (where stealth impact pops!)
    niche = [m for m in eligible if 2_500.0 <= m.vol_24h <= 150_000.0 and m.liquidity >= 2_000.0]
    majors = [m for m in eligible if m.vol_24h > 150_000.0]

    # Prefer REG/CORP / TECH/AI / CRYPTO / GEOPOL / MACRO diversity inside niche pool
    prio_cats = {"REG/CORP": 0, "TECH/AI": 1, "CRYPTO": 2, "GEOPOL": 3, "MACRO": 4, "WORLD": 5}
    niche.sort(key=lambda m: (prio_cats.get(m.category, 5), -m.vol_24h))
    majors.sort(key=lambda m: -m.vol_24h)

    half = max(1, max_markets // 2)
    selected: list[MarketInfo] = []
    seen_sel: set[str] = set()
    event_counts: dict[str, int] = defaultdict(int)

    def _fill_from(pool: list[MarketInfo], cap: int, enforce_event_cap: bool) -> None:
        added = 0
        for m in pool:
            if len(selected) >= max_markets or added >= cap:
                break
            if m.condition_id in seen_sel:
                continue
            ev_key = m.event_slug or m.slug or m.condition_id
            if enforce_event_cap and event_counts[ev_key] >= max_per_event:
                continue
            seen_sel.add(m.condition_id)
            event_counts[ev_key] += 1
            selected.append(m)
            added += 1

    _fill_from(majors, half, enforce_event_cap=True)
    _fill_from(niche, max_markets - len(selected), enforce_event_cap=True)
    _fill_from(eligible, max_markets - len(selected), enforce_event_cap=True)
    _fill_from(eligible, max_markets - len(selected), enforce_event_cap=False)

    return selected, all_valid_map, counts


async def run_live_scan(
    max_markets: int = 40,
    max_wallets: int = 45,
    min_bet_usd: float = 1500.0,
    use_cache: bool = True,
    cache_dir: Path = DEFAULT_CACHE_DIR,
) -> ScanSummary:
    now = time.time()
    summary = ScanSummary(
        scanned_at_utc=datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    )
    cache = DiskCache(root=cache_dir, ttl_sec=1800, enabled=use_cache)

    async with PolymarketForensicsClient(cache=cache, concurrency=4, pace_sec=0.05) as client:
        # 1. Discover active non-sports/non-ladder markets + global recent large trades
        raw_markets, global_trades = await asyncio.gather(
            client.fetch_active_markets_pages(pages=4),
            client.fetch_global_large_trades(min_cash=int(min_bet_usd), max_pages=3, limit=500),
        )

        selected_markets, market_map, counts = select_target_markets(raw_markets, now=now, max_markets=max_markets)
        summary.markets_fetched = counts["fetched"]
        summary.excluded_sports = counts["sports"]
        summary.excluded_ladders = counts["ladders"]
        summary.excluded_expired = counts["expired"]
        summary.markets_scanned = len(selected_markets)
        summary.markets = selected_markets
        summary.global_trades_seen = len(global_trades)

        # Aggregate candidate entries keyed by (wallet, condition_id, outcome_norm)
        cand_map: dict[tuple[str, str, str], CandidateEntry] = {}

        def _upsert_trade_row(r: dict[str, Any], market_info: MarketInfo | None = None) -> None:
            if str(r.get("side") or "").strip().upper() != "BUY":
                return
            if is_sports_market(r):
                return
            title_r = str(r.get("title") or (market_info.question if market_info else "") or "").strip()
            ev_slug_r = str(r.get("event_slug") or r.get("slug") or (market_info.event_slug if market_info else "") or "").strip()
            if is_crypto_price_ladder(title_r, ev_slug_r):
                return
            w = str(r.get("proxy_wallet") or "").strip().lower()
            cid = str(r.get("condition_id") or "").strip()
            if not VALID_EVM_RE.match(w) or not cid:
                return
            try:
                sz = float(r.get("size") or 0.0)
                px = float(r.get("price") or 0.0)
                ts = int(r.get("timestamp") or 0)
            except (TypeError, ValueError):
                return
            if sz <= 0.0 or not (0.01 <= px <= 0.99):
                return
            usd = sz * px
            if usd < 100.0:
                return
            oidx_raw = r.get("outcome_index")
            oidx = int(oidx_raw) if isinstance(oidx_raw, (int, float)) else None
            out_n = norm_outcome(str(r.get("outcome") or ""), oidx)
            k = (w, cid, out_n)
            cur = cand_map.get(k)
            if cur is None:
                cand_map[k] = CandidateEntry(
                    wallet=w,
                    condition_id=cid,
                    outcome=out_n,
                    outcome_index=oidx,
                    token_id=str(r.get("token_id") or (market_info.token_for_outcome(out_n, oidx) if market_info else "")),
                    bet_usd=usd,
                    price=px,
                    first_ts=ts if ts > 0 else None,
                    last_ts=ts if ts > 0 else None,
                    fills=1,
                    source="trade",
                    trader_name=str(r.get("name") or r.get("pseudonym") or "").strip(),
                    market_question=market_info.question if market_info else title_r,
                    event_slug=market_info.event_slug if market_info else ev_slug_r,
                    market_vol_24h=market_info.vol_24h if market_info else 0.0,
                    market_liq=market_info.liquidity if market_info else 0.0,
                    category=market_info.category if market_info else classify_market_category(title_r, ev_slug_r),
                    end_date=market_info.end_date if market_info else "",
                )
            else:
                prev_usd = cur.bet_usd
                new_usd = prev_usd + usd
                if new_usd > 0:
                    cur.price = ((cur.price * prev_usd) + (px * usd)) / new_usd if prev_usd > 0 else px
                cur.bet_usd = new_usd
                cur.fills += 1
                if ts > 0:
                    cur.first_ts = ts if (cur.first_ts is None or ts < cur.first_ts) else cur.first_ts
                    cur.last_ts = ts if (cur.last_ts is None or ts > cur.last_ts) else cur.last_ts
                if cur.source == "holder":
                    cur.source = "both"

        # Process global large trades first
        missing_cids: set[str] = set()
        for r in global_trades:
            cid = str(r.get("condition_id") or "").strip()
            mi = market_map.get(cid)
            _upsert_trade_row(r, market_info=mi)
            if cid and mi is None and not is_sports_market(r):
                title_r = str(r.get("title") or "")
                slug_r = str(r.get("event_slug") or r.get("slug") or "")
                if not is_crypto_price_ladder(title_r, slug_r):
                    missing_cids.add(cid)

        # Enrich metadata for active non-sports markets found in global trades (capped for speed)
        extra_cids = list(missing_cids)[:25]
        if extra_cids:
            extra_raws = await asyncio.gather(*(client.fetch_market_by_condition_id(c) for c in extra_cids))
            for raw_m in extra_raws:
                if not isinstance(raw_m, dict):
                    continue
                if raw_m.get("closed") is True or raw_m.get("active") is False or is_sports_market(raw_m):
                    continue
                end_ts = parse_iso_ts(raw_m.get("endDate"))
                if end_ts is not None and end_ts <= now:
                    continue
                pm = parse_gamma_market(raw_m)
                if pm and not is_crypto_price_ladder(pm.question, pm.event_slug or pm.slug):
                    market_map[pm.condition_id] = pm

        # Update global candidates with fetched market metadata & drop closed/expired markets
        drop_keys: list[tuple[str, str, str]] = []
        for k, entry in cand_map.items():
            mi = market_map.get(entry.condition_id)
            if mi is not None:
                entry.market_question = mi.question
                entry.event_slug = mi.event_slug
                entry.market_vol_24h = mi.vol_24h
                entry.market_liq = mi.liquidity
                entry.category = mi.category
                entry.end_date = mi.end_date
                if not entry.token_id:
                    entry.token_id = mi.token_for_outcome(entry.outcome, entry.outcome_index)
            elif entry.condition_id in extra_cids:
                # We checked it and it was closed, expired, sports, or crypto ladder
                drop_keys.append(k)
        for k in drop_keys:
            cand_map.pop(k, None)

        # 2. Per-market recent BUY trades & top holders for selected markets
        async def _scan_one_market(mi: MarketInfo) -> tuple[MarketInfo, list[dict[str, Any]], list[dict[str, Any]]]:
            buys, holders = await asyncio.gather(
                client.fetch_market_buys(mi.condition_id, limit=60),
                client.fetch_market_holders(mi.condition_id, limit=12),
            )
            return mi, buys, holders

        market_results = await asyncio.gather(*(_scan_one_market(m) for m in selected_markets))

        for mi, buys, holder_groups in market_results:
            for r in buys:
                _upsert_trade_row(r, market_info=mi)

            for grp in holder_groups:
                grp_tid = str(grp.get("token_id") or "").strip()
                for h in grp.get("holders") or []:
                    if not isinstance(h, dict):
                        continue
                    w = str(h.get("proxy_wallet") or "").strip().lower()
                    if not VALID_EVM_RE.match(w):
                        continue
                    try:
                        amt = float(h.get("amount") or 0.0)
                        oidx = int(h.get("outcome_index"))
                    except (TypeError, ValueError):
                        continue
                    if amt <= 0.0:
                        continue
                    out_n = mi.outcomes[oidx] if (0 <= oidx < len(mi.outcomes)) else norm_outcome("", oidx)
                    out_n = norm_outcome(out_n, oidx)
                    px = mi.price_for_outcome(out_n, oidx)
                    if px is None or not (0.03 <= px <= 0.92):
                        continue
                    h_usd = amt * px
                    if h_usd < 750.0:
                        continue
                    k = (w, mi.condition_id, out_n)
                    cur = cand_map.get(k)
                    if cur is None:
                        cand_map[k] = CandidateEntry(
                            wallet=w,
                            condition_id=mi.condition_id,
                            outcome=out_n,
                            outcome_index=oidx,
                            token_id=grp_tid or mi.token_for_outcome(out_n, oidx),
                            bet_usd=0.0,
                            holder_usd=round(h_usd, 2),
                            price=px,
                            source="holder",
                            trader_name=str(h.get("name") or h.get("pseudonym") or "").strip(),
                            market_question=mi.question,
                            event_slug=mi.event_slug,
                            market_vol_24h=mi.vol_24h,
                            market_liq=mi.liquidity,
                            category=mi.category,
                            end_date=mi.end_date,
                        )
                    else:
                        cur.holder_usd = max(cur.holder_usd, round(h_usd, 2))
                        if cur.source == "trade":
                            cur.source = "both"

        all_candidates = list(cand_map.values())
        summary.candidates_found = len(all_candidates)

        # 3. Smart wallet prioritization up to max_wallets (live BUY flow first, then niche co-holders)
        wallet_snapshot_mkts: dict[str, set[str]] = defaultdict(set)
        outcome_trade_buyers: dict[tuple[str, str], list[CandidateEntry]] = defaultdict(list)
        outcome_holder_buyers: dict[tuple[str, str], list[CandidateEntry]] = defaultdict(list)
        for e in all_candidates:
            wallet_snapshot_mkts[e.wallet].add(e.condition_id)
            if 0.04 <= e.price <= 0.85:
                if e.bet_usd >= 500.0 and e.first_ts is not None:
                    outcome_trade_buyers[(e.condition_id, e.outcome)].append(e)
                if e.holder_usd >= 1500.0:
                    outcome_holder_buyers[(e.condition_id, e.outcome)].append(e)

        # Tier 1: Live <= 6h BUY trade clusters (highest real-time insider signal!)
        trade_cluster_wallets: list[tuple[float, str]] = []
        for (_, _), grp_entries in outcome_trade_buyers.items():
            focused = [e for e in grp_entries if len(wallet_snapshot_mkts[e.wallet]) <= 3]
            if len(focused) < 2:
                continue
            focused.sort(key=lambda e: int(e.first_ts or 0))
            best_w_slice: list[CandidateEntry] = []
            for i in range(len(focused)):
                t0 = int(focused[i].first_ts or 0)
                win = [e for e in focused[i:] if int(e.first_ts or 0) - t0 <= 21_600]
                if len(win) > len(best_w_slice):
                    best_w_slice = win
            if len(best_w_slice) >= 2:
                tot = sum(e.bet_usd for e in best_w_slice)
                vol = max(best_w_slice[0].market_vol_24h, 1000.0)
                grp_prio = min(80.0, (tot / vol) * 150.0) + len(best_w_slice) * 15.0 + math.log10(max(tot, 1000.0)) * 5.0
                for e in sorted(best_w_slice, key=lambda x: x.bet_usd, reverse=True)[:4]:
                    trade_cluster_wallets.append((grp_prio, e.wallet))

        # Tier 2: Live recent BUY stealth buyers (bet_usd >= min_bet_usd)
        trade_stealth_wallets: list[tuple[float, str]] = []
        holder_cluster_wallets: list[tuple[float, str]] = []
        holder_stealth_wallets: list[tuple[float, str]] = []
        sniper_candidate_wallets: list[tuple[float, str]] = []

        for (_, _), grp_entries in outcome_holder_buyers.items():
            focused = [e for e in grp_entries if len(wallet_snapshot_mkts[e.wallet]) <= 2]
            if len(focused) >= 2:
                tot = sum(e.holder_usd for e in focused)
                vol = max(focused[0].market_vol_24h, 1000.0)
                grp_prio = min(60.0, (tot / vol) * 100.0) + math.log10(max(tot, 1000.0)) * 5.0
                for e in sorted(focused, key=lambda x: x.holder_usd, reverse=True)[:3]:
                    holder_cluster_wallets.append((grp_prio, e.wallet))

        for e in all_candidates:
            snap_mkts = len(wallet_snapshot_mkts[e.wallet])
            focus_bonus = 22.0 if snap_mkts == 1 else (10.0 if snap_mkts == 2 else 0.0)
            if e.bet_usd >= min_bet_usd and 0.04 <= e.price <= 0.78:
                imp = compute_stealth_impact(e.bet_usd, e.market_vol_24h)
                prio = min(60.0, imp * 200.0) + math.log10(max(e.bet_usd, 1000.0) / 1000.0) * 15.0 + focus_bonus
                trade_stealth_wallets.append((prio, e.wallet))
            elif e.holder_usd >= max(min_bet_usd, 3000.0) and 0.04 <= e.price <= 0.78 and snap_mkts <= 2:
                imp = compute_stealth_impact(e.holder_usd, e.market_vol_24h)
                prio = min(50.0, imp * 150.0) + math.log10(max(e.holder_usd, 1000.0) / 1000.0) * 12.0 + focus_bonus
                holder_stealth_wallets.append((prio, e.wallet))
            stake = max(e.bet_usd, e.holder_usd)
            if stake >= 2500.0 and 0.04 <= e.price <= 0.82 and snap_mkts <= 5:
                sniper_prio = stake * (1.5 if e.bet_usd >= 1500.0 else 1.0)
                sniper_candidate_wallets.append((sniper_prio, e.wallet))

        for lst in (
            trade_cluster_wallets,
            trade_stealth_wallets,
            holder_cluster_wallets,
            holder_stealth_wallets,
            sniper_candidate_wallets,
        ):
            lst.sort(key=lambda x: x[0], reverse=True)

        chosen_wallets: list[str] = []
        chosen_set: set[str] = set()

        def _add_wallets(scored_list: list[tuple[float, str]], cap: int) -> None:
            added = 0
            for _, w in scored_list:
                if len(chosen_wallets) >= max_wallets or added >= cap:
                    break
                if w not in chosen_set:
                    chosen_set.add(w)
                    chosen_wallets.append(w)
                    added += 1

        _add_wallets(trade_cluster_wallets, max(6, int(max_wallets * 0.30)))
        _add_wallets(trade_stealth_wallets, max(10, int(max_wallets * 0.35)))
        _add_wallets(holder_cluster_wallets, max(4, int(max_wallets * 0.15)))
        _add_wallets(sniper_candidate_wallets, max(4, int(max_wallets * 0.12)))
        _add_wallets(holder_stealth_wallets, max_wallets)
        _add_wallets(trade_stealth_wallets, max_wallets)
        _add_wallets(trade_cluster_wallets, max_wallets)
        _add_wallets(sniper_candidate_wallets, max_wallets)

        summary.wallets_profiled = len(chosen_wallets)

        # 4. Fetch raw wallet bundles in parallel (cached per wallet!)
        bundles_list = await asyncio.gather(*(client.fetch_wallet_raw_bundle(w) for w in chosen_wallets))
        raw_bundles = dict(zip(chosen_wallets, bundles_list))

        # Parse WalletIntel per (wallet, condition_id, outcome)
        intel_map: dict[tuple[str, str, str], WalletIntel] = {}
        rejected_wallets_seen: dict[str, dict[str, Any]] = {}
        profiled_entries = [e for e in all_candidates if e.wallet in raw_bundles]

        for entry in profiled_entries:
            bundle = raw_bundles[entry.wallet]
            out_n = norm_outcome(entry.outcome, entry.outcome_index)
            intel = parse_wallet_intel(
                wallet=entry.wallet,
                target_cond_id=entry.condition_id,
                target_outcome=out_n,
                act_rows=bundle.get("act"),
                pos_rows=bundle.get("pos"),
                val_data=bundle.get("val"),
                lb_data=bundle.get("lb"),
                now=now,
                recent_bet_usd=entry.bet_usd,
                last_trade_ts=entry.last_ts,
            )
            intel_map[(entry.wallet, entry.condition_id, out_n)] = intel
            if intel.is_rejected and entry.wallet not in rejected_wallets_seen:
                rejected_wallets_seen[entry.wallet] = {
                    "wallet": entry.wallet,
                    "name": intel.name or entry.trader_name or short_addr(entry.wallet),
                    "reason": intel.reject_reason,
                    "n_acts": intel.n_acts,
                    "n_mkts": intel.n_mkts,
                    "all_time_pnl": intel.all_time_pnl,
                    "target_side_usd": round(intel.target_side_usd, 1),
                    "opposite_side_usd": round(intel.opposite_side_usd, 1),
                    "split_merge_total": intel.split_merge_total,
                    "market": entry.market_question[:72],
                }

        rej_counts: dict[str, int] = defaultdict(int)
        for rec in rejected_wallets_seen.values():
            rej_counts[str(rec["reason"])] += 1
        summary.rejected_total = len(rejected_wallets_seen)
        summary.rejected_by_reason = dict(rej_counts)
        summary.rejected_samples = sorted(
            rejected_wallets_seen.values(),
            key=lambda r: (r["reason"], -(r["n_acts"] or 0)),
        )[:15]

        # 5. Run the 3 pure-Python forensic detectors
        stealth_signals = detect_stealth_fresh_insiders(
            profiled_entries,
            intel_map,
            min_bet_usd=min_bet_usd,
        )
        cluster_signals = detect_same_outcome_clusters(
            profiled_entries,
            intel_map,
        )
        sniper_signals = detect_niche_snipers(
            profiled_entries,
            intel_map,
        )

        # 6. Enrich top flagged tokens with CLOB book spread/depth & top wallets with Polygon USDC.e
        top_token_ids: set[str] = set()
        top_wallets: set[str] = set()
        for s in stealth_signals[:12]:
            if s.entry.token_id:
                top_token_ids.add(s.entry.token_id)
            top_wallets.add(s.intel.wallet)
        for c in cluster_signals[:8]:
            mi = market_map.get(c.condition_id)
            if mi:
                tid = mi.token_for_outcome(c.outcome)
                if tid:
                    top_token_ids.add(tid)
            for m in c.members[:4]:
                top_wallets.add(str(m["wallet"]))
        for sn in sniper_signals[:12]:
            if sn.entry.token_id:
                top_token_ids.add(sn.entry.token_id)
            top_wallets.add(sn.intel.wallet)

        tid_list = list(top_token_ids)[:20]
        wal_list = list(top_wallets)[:18]
        book_res, poly_res = await asyncio.gather(
            asyncio.gather(*(client.fetch_clob_book(tid) for tid in tid_list)),
            asyncio.gather(*(client.fetch_polygon_wallet_meta(w) for w in wal_list)),
        )
        book_map = dict(zip(tid_list, book_res))
        poly_map = dict(zip(wal_list, poly_res))

        for s in stealth_signals:
            bk = book_map.get(s.entry.token_id)
            if bk:
                s.clob_spread_c = bk.get("spread_c")
                s.clob_depth_5c_usd = bk.get("depth_5c_usd")
            pm = poly_map.get(s.intel.wallet)
            if pm:
                s.intel.polygon_usdc_e = pm.get("usdc_e")
                s.intel.polygon_is_contract = pm.get("is_contract")
                s.intel.polygon_nonce = pm.get("nonce")

        for c in cluster_signals:
            mi = market_map.get(c.condition_id)
            tid = mi.token_for_outcome(c.outcome) if mi else ""
            bk = book_map.get(tid)
            if bk:
                c.clob_spread_c = bk.get("spread_c")
                c.clob_depth_5c_usd = bk.get("depth_5c_usd")
            for m in c.members:
                pm = poly_map.get(str(m["wallet"]))
                if pm:
                    m["polygon_usdc_e"] = pm.get("usdc_e")

        for sn in sniper_signals:
            bk = book_map.get(sn.entry.token_id)
            if bk:
                sn.clob_spread_c = bk.get("spread_c")
                sn.clob_depth_5c_usd = bk.get("depth_5c_usd")
            pm = poly_map.get(sn.intel.wallet)
            if pm:
                sn.intel.polygon_usdc_e = pm.get("usdc_e")
                sn.intel.polygon_is_contract = pm.get("is_contract")
                sn.intel.polygon_nonce = pm.get("nonce")

        summary.stealth_signals = stealth_signals
        summary.cluster_signals = cluster_signals
        summary.sniper_signals = sniper_signals

    return summary


# ---------------------------------------------------------------------------
# Obsidian Markdown Renderer
# ---------------------------------------------------------------------------


def _md_escape(text: str) -> str:
    return str(text or "").replace("|", "\\|").replace("\n", " ").strip()


def _pm_event_link(title: str, slug: str, max_len: int = 58) -> str:
    label = _md_escape(title[:max_len] + ("…" if len(title) > max_len else ""))
    if slug:
        return f"[{label}](https://polymarket.com/event/{quote(slug, safe='')})"
    return label


def _clean_display_name(name: str, wallet: str) -> str:
    raw = str(name or "").strip()
    if not raw or (raw.lower().startswith("0x") and len(raw) >= 18):
        return short_addr(wallet)
    return raw[:24]


def _pm_profile_link(name: str, wallet: str) -> str:
    disp = _md_escape(_clean_display_name(name, wallet))
    return f"[`{disp}`](https://polymarket.com/profile/{quote(wallet, safe='')})"


def render_obsidian_report(summary: ScanSummary) -> str:
    lines: list[str] = [
        "---",
        "tags: [hex-oracle, forensics, polymarket, insiders, step1]",
        f"updated: {summary.scanned_at_utc}",
        "---",
        "",
        "# 🎯 Polymarket Инсайдеры — Deep Forensics (Шаг 1)",
        "",
        f"> Собрано скриптом `tools/polymarket_insiders.py` ({summary.scanned_at_utc}, **0% ИИ — чистый Polymarket Data API v2 + Gamma + CLOB + Polygon PublicNode RPC**).  ",
        "> Фильтр шума: спорт и крипто-лестницы исключены; маркет-мейкеры (`SPLIT`/`MERGE`), двусторонние хеджеры и high-churn spray отсечены.",
        "",
        "Навигация: [[00 🏠 Главная]] · [[01 📊 Статистика]] · [[🕵️ Форензика/2026-12-26 — Аудит инсайдеров (Шаг 3)]]",
        "",
        "## 1. Сводка живого скана и анти-шум фильтрации",
        "",
        f"- Просмотрено рынков Gamma API: **{summary.markets_fetched}** · Исключено спорт/погода/медиа: **{summary.excluded_sports}** · Исключено крипто-лестниц: **{summary.excluded_ladders}** · Исключено закрытых/истёкших: **{summary.excluded_expired}**",
        f"- Просканировано активных не-спортивных рынков: **{summary.markets_scanned}** · Крупных сделок из global firehose: **{summary.global_trades_seen}** · Кандидатов (кошелёк × исход): **{summary.candidates_found}**",
        f"- Профилировано уникальных кошельков (`v2/activity` + `v2/positions` + `v2/value` + `v2/leaderboard`): **{summary.wallets_profiled}**",
        f"- Отсечено шумовых/MM-кошельков: **{summary.rejected_total}** (`split_merge_mm`: **{summary.rejected_by_reason.get('split_merge_mm', 0)}**, `two_sided_hedge`: **{summary.rejected_by_reason.get('two_sided_hedge', 0)}**, `high_churn_spray`: **{summary.rejected_by_reason.get('high_churn_spray', 0)}**)",
        f"- Найдено сигналов: 🕵️ **Detector A (Stealth Fresh):** `{len(summary.stealth_signals)}` · 🕸 **Detector B (Same-Outcome Clusters):** `{len(summary.cluster_signals)}` · 🎯 **Detector C (Niche Snipers):** `{len(summary.sniper_signals)}`",
        "",
    ]

    # Detector A
    lines.append("## 2. 🕵️ Detector A — Stealth Fresh / Concentrated Insiders")
    lines.append("")
    lines.append("_Критерии: не-MM, `n_mkts <= 3`, `conviction >= 65%`, `4¢ <= price <= 78¢`, ставка `>= $1.5K`, ранжирование по Stealth Impact Ratio (`bet / max(vol_24h, $1K)`)._")
    lines.append("")
    if summary.stealth_signals:
        lines.append("| Score | Кошелёк | Рынок | Исход @ Цена | Ставка / Поз | Impact (Vol24h) | Conv | Mkts / Acts / Age | Источник | Книга (5¢ / Spread) |")
        lines.append("|---:|---|---|---|---:|---:|---:|---|---|---|")
        for s in summary.stealth_signals[:20]:
            age_s = fmt_duration(s.intel.wallet_age_sec)
            if s.intel.age_is_lower_bound and age_s != "—":
                age_s = f">{age_s}"
            book_s = (
                f"{fmt_usd(s.clob_depth_5c_usd)} / {s.clob_spread_c:.1f}¢"
                if (s.clob_depth_5c_usd is not None and s.clob_spread_c is not None)
                else "—"
            )
            px_val = s.entry.price or s.intel.market_avg_px
            out_txt = f"**{_md_escape(s.entry.outcome)}** @ {fmt_cents(px_val)}"
            mkt_link = _pm_event_link(s.entry.market_question, s.entry.event_slug)
            wal_link = _pm_profile_link(s.intel.name or s.entry.trader_name, s.intel.wallet)
            imp_pct = f"{s.impact_ratio * 100.0:.1f}% ({fmt_usd(s.entry.market_vol_24h)})"
            usdc_note = f" · USDC.e {fmt_usd(s.intel.polygon_usdc_e)}" if (s.intel.polygon_usdc_e or 0.0) >= 50.0 else ""
            src_txt = f"`{s.entry.source}`{usdc_note}"
            lines.append(
                f"| **{s.stealth_score:.1f}** | {wal_link} | `{s.entry.category}` {mkt_link} | {out_txt} | "
                f"{fmt_usd(s.effective_usd)} | {imp_pct} | {s.intel.conviction_pct:.0f}% | "
                f"{s.intel.n_mkts} / {s.intel.n_acts} / {age_s} | {src_txt} | {book_s} |"
            )
    else:
        lines.append("_В этом живом окне не найдено новых non-MM кошельков, прошедших все пороги Detector A._")
    lines.append("")

    # Detector B
    lines.append("## 3. 🕸 Detector B — Same-Outcome Fresh Clusters (Sybil / Split-Order Coordination)")
    lines.append("")
    lines.append("_Критерии: `>= 2` свежих/концентрированных не-MM кошельков (`n_mkts <= 4`) на одном `(condition_id, outcome)` в окне `<= 6h` или совместные топ-холдеры (`v2/holders`)._")
    lines.append("")
    if summary.cluster_signals:
        lines.append("| Score | Режим | Рынок | Исход | Кошельков | Сумма | Impact | Диапазон цен | Разброс времени | Книга |")
        lines.append("|---:|---|---|---|---:|---:|---:|---|---|---|")
        for c in summary.cluster_signals[:15]:
            px_rng = (
                f"{fmt_cents(c.price_min)}–{fmt_cents(c.price_max)}"
                if abs(c.price_max - c.price_min) >= 0.002
                else fmt_cents(c.weighted_avg_price)
            )
            spread_t = fmt_duration(c.timing_spread_sec)
            book_s = (
                f"{fmt_usd(c.clob_depth_5c_usd)} / {c.clob_spread_c:.1f}¢"
                if (c.clob_depth_5c_usd is not None and c.clob_spread_c is not None)
                else "—"
            )
            mkt_link = _pm_event_link(c.market_question, c.event_slug)
            lines.append(
                f"| **{c.cluster_score:.1f}** | `{c.mode}` | `{c.category}` {mkt_link} | **{_md_escape(c.outcome)}** | "
                f"{c.wallet_count} | {fmt_usd(c.combined_usd)} | {c.impact_ratio * 100.0:.1f}% | "
                f"{px_rng} | {spread_t} | {book_s} |"
            )
        lines.append("")
        lines.append("### Состав топ-кластеров")
        lines.append("")
        for c in summary.cluster_signals[:8]:
            mkt_link = _pm_event_link(c.market_question, c.event_slug, max_len=80)
            lines.append(
                f"- **{mkt_link}** — **{_md_escape(c.outcome)}** · `{c.mode}` · **{c.wallet_count} кош.** · **{fmt_usd(c.combined_usd)}** (разброс времени: {fmt_duration(c.timing_spread_sec)})"
            )
            for m in c.members[:6]:
                w_link = _pm_profile_link(str(m.get("name") or ""), str(m.get("wallet") or ""))
                usdc_bit = f" · USDC.e {fmt_usd(m.get('polygon_usdc_e'))}" if m.get("polygon_usdc_e") is not None else ""
                lines.append(
                    f"  - {w_link}: {fmt_usd(float(m['usd']))} @ {fmt_cents(float(m['price']))} · "
                    f"`{m['n_mkts']} mkts` · conv `{float(m['conviction_pct']):.0f}%` · `{m['source']}`{usdc_bit}"
                )
    else:
        lines.append("_В этом живом окне скоординированных fresh-кластеров по Detector B не выявлено._")
    lines.append("")

    # Detector C
    lines.append("## 4. 🎯 Detector C — High-Calibration Niche Snipers")
    lines.append("")
    lines.append("_Критерии: не-MM, `n_mkts <= 12`, подтверждённый профит `All-Time PnL >= $5K` или `ROI >= 15%`, вход в активный не-спортивный рынок с `conviction >= 40%`._")
    lines.append("")
    if summary.sniper_signals:
        lines.append("| Score | Кошелёк | All-Time PnL | Vol / ROI | Mkts | Conv | Рынок | Исход @ Цена | Ставка / Поз | Idle USDC.e |")
        lines.append("|---:|---|---:|---|---:|---:|---|---|---:|---:|")
        for sn in summary.sniper_signals[:20]:
            wal_link = _pm_profile_link(sn.intel.name or sn.entry.trader_name, sn.intel.wallet)
            mkt_link = _pm_event_link(sn.entry.market_question, sn.entry.event_slug)
            roi_s = f"{sn.roi * 100.0:.1f}%" if sn.roi is not None else "—"
            vol_roi = f"{fmt_usd(sn.intel.all_time_vol)} / {roi_s}"
            px_val = sn.entry.price or sn.intel.market_avg_px
            usdc_s = fmt_usd(sn.intel.polygon_usdc_e) if sn.intel.polygon_usdc_e is not None else "—"
            lines.append(
                f"| **{sn.sniper_score:.1f}** | {wal_link} | **+{fmt_usd(sn.intel.all_time_pnl)}** | {vol_roi} | "
                f"{sn.intel.n_mkts} | {sn.intel.conviction_pct:.0f}% | `{sn.entry.category}` {mkt_link} | "
                f"**{_md_escape(sn.entry.outcome)}** @ {fmt_cents(px_val)} | {fmt_usd(sn.effective_usd)} | {usdc_s} |"
            )
    else:
        lines.append("_В этом живом окне высококалиброванных нишевых снайперов по Detector C не найдено._")
    lines.append("")

    # Section 5: Anti-MM / Anti-Noise transparency
    lines.append("## 5. 🚫 Отсечённые Market Makers, Хеджеры и Spray-аккаунты")
    lines.append("")
    if summary.rejected_samples:
        lines.append("| Кошелёк | Причина отсева | Acts | Mkts | Split/Merge | Target vs Opp ($) | All-Time PnL | Рынок |")
        lines.append("|---|---|---:|---:|---:|---|---:|---|")
        for r in summary.rejected_samples[:12]:
            w_link = _pm_profile_link(str(r.get("name") or ""), str(r.get("wallet") or ""))
            sides_s = f"{fmt_usd(r.get('target_side_usd'))} / {fmt_usd(r.get('opposite_side_usd'))}"
            pnl_s = fmt_usd(r.get("all_time_pnl"))
            lines.append(
                f"| {w_link} | `{r['reason']}` | {r['n_acts']} | {r['n_mkts']} | {r['split_merge_total']} | "
                f"{sides_s} | {pnl_s} | {_md_escape(str(r.get('market') or ''))} |"
            )
    else:
        lines.append("_Отсечённых MM/хеджеров среди профилированных кошельков не встретилось._")
    lines.append("")

    # Section 6: Market Coverage
    lines.append("## 6. 📊 Покрытие активных не-спортивных рынков")
    lines.append("")
    cat_counts: dict[str, int] = defaultdict(int)
    for m in summary.markets:
        cat_counts[m.category] += 1
    if cat_counts:
        cat_bits = [f"`{k}`: **{v}**" for k, v in sorted(cat_counts.items(), key=lambda x: -x[1])]
        lines.append("- Категории в скане: " + " · ".join(cat_bits))
    if summary.markets:
        lines.append("")
        lines.append("| Категория | Рынок | Vol 24h | Liq | YES Цена | Экспирация |")
        lines.append("|---|---|---:|---:|---:|---|")
        for m in summary.markets[:12]:
            p0 = m.outcome_prices[0] if m.outcome_prices else 0.0
            end_s = m.end_date[:10] if len(m.end_date) >= 10 else (m.end_date or "—")
            lines.append(
                f"| `{m.category}` | {_pm_event_link(m.question, m.event_slug, max_len=64)} | "
                f"{fmt_usd(m.vol_24h)} | {fmt_usd(m.liquidity)} | {fmt_cents(p0)} | {end_s} |"
            )
    lines.append("")
    return "\n".join(lines)


def _print_console_summary(summary: ScanSummary) -> None:
    print(f"=== Polymarket Deep Insiders Forensics ({summary.scanned_at_utc}) ===")
    print(
        f"Markets: fetched={summary.markets_fetched} | excluded_sports={summary.excluded_sports} "
        f"| excluded_ladders={summary.excluded_ladders} | scanned={summary.markets_scanned}"
    )
    print(
        f"Trades/Wallets: global_trades={summary.global_trades_seen} | candidates={summary.candidates_found} "
        f"| profiled={summary.wallets_profiled} | rejected={summary.rejected_total} {summary.rejected_by_reason}"
    )
    print(
        f"Signals: Stealth(A)={len(summary.stealth_signals)} | Clusters(B)={len(summary.cluster_signals)} "
        f"| Snipers(C)={len(summary.sniper_signals)}"
    )
    if summary.stealth_signals:
        print("\n[Top Detector A — Stealth Fresh]")
        for s in summary.stealth_signals[:6]:
            print(
                f"  score={s.stealth_score:5.1f} | {short_addr(s.intel.wallet)} ({s.intel.name or 'anon'}) | "
                f"{s.entry.outcome} @ {fmt_cents(s.entry.price)} | {fmt_usd(s.effective_usd)} | "
                f"impact={s.impact_ratio*100:.1f}% | conv={s.intel.conviction_pct:.0f}% | "
                f"mkts={s.intel.n_mkts} | {s.entry.market_question[:60]}"
            )
    if summary.cluster_signals:
        print("\n[Top Detector B — Same-Outcome Clusters]")
        for c in summary.cluster_signals[:6]:
            print(
                f"  score={c.cluster_score:5.1f} | {c.mode} | {c.wallet_count} wallets | {fmt_usd(c.combined_usd)} | "
                f"impact={c.impact_ratio*100:.1f}% | {c.outcome} @ {fmt_cents(c.price_min)}-{fmt_cents(c.price_max)} | "
                f"spread={fmt_duration(c.timing_spread_sec)} | {c.market_question[:60]}"
            )
    if summary.sniper_signals:
        print("\n[Top Detector C — High-Calibration Niche Snipers]")
        for sn in summary.sniper_signals[:6]:
            roi_s = f"{sn.roi*100:.1f}%" if sn.roi is not None else "—"
            print(
                f"  score={sn.sniper_score:5.1f} | {short_addr(sn.intel.wallet)} ({sn.intel.name or 'anon'}) | "
                f"PnL=+{fmt_usd(sn.intel.all_time_pnl)} (ROI {roi_s}) | mkts={sn.intel.n_mkts} | "
                f"conv={sn.intel.conviction_pct:.0f}% | {sn.entry.outcome} @ {fmt_cents(sn.entry.price)} "
                f"{fmt_usd(sn.effective_usd)} | {sn.entry.market_question[:55]}"
            )


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="HEX // ORACLE Polymarket Deep Insiders Forensics (Step 1)")
    sub = p.add_subparsers(dest="command", required=True)

    sc = sub.add_parser("scan-live", help="Run live read-only Polymarket deep insider scan")
    sc.add_argument("--max-markets", type=int, default=40, help="Max non-sports active markets to scan (default: 40)")
    sc.add_argument("--max-wallets", type=int, default=45, help="Max unique candidate wallets to profile (default: 45)")
    sc.add_argument("--min-bet-usd", type=float, default=1500.0, help="Min USD threshold for Detector A & firehose")
    sc.add_argument("--write-obsidian", action="store_true", help="Write Markdown report to Obsidian Vault")
    sc.add_argument("--obsidian-path", type=str, default="", help="Custom Obsidian report path")
    sc.add_argument("--json-out", type=str, default="", help="Optional JSON output file path")
    sc.add_argument("--no-cache", action="store_true", help="Bypass local DiskCache")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.command == "scan-live":
        summary = asyncio.run(
            run_live_scan(
                max_markets=max(1, int(args.max_markets)),
                max_wallets=max(1, int(args.max_wallets)),
                min_bet_usd=max(100.0, float(args.min_bet_usd)),
                use_cache=not bool(args.no_cache),
            )
        )
        _print_console_summary(summary)

        if args.json_out:
            jpath = Path(args.json_out).expanduser()
            jpath.parent.mkdir(parents=True, exist_ok=True)
            jpath.write_text(json.dumps(asdict(summary), ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"JSON saved: {jpath}")

        if args.write_obsidian:
            date_tag = summary.scanned_at_utc[:10]
            out_path = (
                Path(args.obsidian_path).expanduser()
                if args.obsidian_path
                else (DEFAULT_OBSIDIAN_DIR / f"{date_tag} — Polymarket Инсайдеры (Шаг 1).md")
            )
            out_path.parent.mkdir(parents=True, exist_ok=True)
            md = render_obsidian_report(summary)
            out_path.write_text(md, encoding="utf-8")
            print(f"Obsidian report written: {out_path} ({len(md)} bytes)")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
