#!/usr/bin/env python3
"""Standalone Step-2 Hyperliquid Fresh-Deposit & Dormant Event Insiders Forensics CLI.

Read-only on-chain Arbitrum One -> Hyperliquid Bridge2 + Hyperliquid Info API scanner.
Zero edits to live bot state, zero Telegram messages, zero secret output.

Usage:
  ./.venv/bin/python tools/hyperliquid_insiders.py scan-live --hours 8 --min-deposit 15000 --max-wallets 50 --write-obsidian
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# ---------------------------------------------------------------------------
# Verified On-Chain & Hyperliquid Constants
# ---------------------------------------------------------------------------

# Official Hyperliquid Bridge2 on Arbitrum One (verified from official docs & live logs)
HL_BRIDGE2_ADDR = "0x2df1c51e09aecf9cacb7bc98cb1742757f163df7"
# Native Arbitrum One USDC (6 decimals)
ARB_NATIVE_USDC_ADDR = "0xaf88d065e77c8cc2239327c5edb3a432268e5831"
# ERC-20 Transfer(address indexed from, address indexed to, uint256 value)
ERC20_TRANSFER_TOPIC0 = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)
HL_BRIDGE2_TOPIC = "0x" + ("0" * 24) + HL_BRIDGE2_ADDR[2:]
USDC_DECIMALS = 1_000_000.0

# Verified live 2026-12-26:
# - https://arb1.arbitrum.io/rpc supports wide eth_getLogs (50k-100k+ blocks, $0)
# - https://arbitrum-one-rpc.publicnode.com requires a personal token for archive/getLogs
#   but works for eth_blockNumber/eth_getBlockByNumber fallback or when tokenized.
DEFAULT_ARB_RPCS: list[str] = [
    "https://arb1.arbitrum.io/rpc",
    "https://arbitrum-one-rpc.publicnode.com",
]
HL_INFO_URL = "https://api.hyperliquid.xyz/info"

DEFAULT_CACHE_DIR = Path.home() / ".cache" / "hex_hl_insiders"
DEFAULT_VAULT = Path.home() / "Documents" / "HEX-Oracle-Brain"
DEFAULT_OBSIDIAN_SUBDIR = "🕵️ Форензика"

# Classification thresholds
MAJOR_COINS: set[str] = {"BTC", "ETH"}
FRESH_MAX_FILLS = 30
FRESH_MAX_AGE_HOURS = 72.0
DORMANT_MIN_SILENCE_DAYS = 14.0
CONCENTRATED_MIN_PCT = 70.0
CONCENTRATED_MIN_NOTIONAL_USD = 25_000.0
CONCENTRATED_MAX_POSITIONS = 2
ARMED_MIN_DEPOSIT_USD = 50_000.0
ARMED_MIN_IDLE_USDC = 25_000.0
ROUTINE_MIN_RECENT_FILLS = 100
ROUTINE_MIN_RECENT_COINS = 3
ROUTINE_ABS_RECENT_FILLS = 300
SOLVER_MIN_SENDS = 20
SOLVER_MIN_UNIQUE_DESTS = 10


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass
class DepositEvent:
    wallet: str
    amount_usd: float
    block_number: int
    tx_hash: str
    log_index: int = 0
    timestamp: int | None = None
    source: str = "arb_bridge2"  # arb_bridge2 | relay_send | hl_forward
    via_wallet: str = ""


@dataclass
class AggregatedDepositor:
    wallet: str
    total_deposit_usd: float
    deposit_count: int
    first_deposit_ts: int | None = None
    last_deposit_ts: int | None = None
    first_block: int = 0
    last_block: int = 0
    tx_hashes: list[str] = field(default_factory=list)
    source: str = "arb_bridge2"
    via_wallet: str = ""
    via_dormancy_days: float = 0.0


@dataclass
class CoinMarketInfo:
    coin: str
    mark_px: float
    oracle_px: float
    open_interest_coins: float
    open_interest_usd: float
    day_ntl_vlm: float
    funding: float
    max_leverage: int = 0

    @property
    def is_major(self) -> bool:
        return self.coin.upper() in MAJOR_COINS


@dataclass
class PerpPosition:
    coin: str
    direction: str  # LONG | SHORT
    size_coins: float
    notional_usd: float
    entry_px: float
    mark_px: float
    unrealized_pnl: float
    margin_used: float
    leverage: float
    leverage_type: str
    liquidation_px: float | None = None
    oi_impact_pct: float | None = None
    coin_oi_usd: float = 0.0
    coin_day_vlm_usd: float = 0.0
    is_major: bool = False


@dataclass
class ForwardRoute:
    sender: str
    destination: str
    amount_usd: float
    timestamp: int
    kind: str  # bridge_solver | split_forward
    sender_dormancy_days: float = 0.0


@dataclass
class WalletForensicResult:
    wallet: str
    verdict: str  # FRESH_INSIDER | DORMANT_INSIDER | ARMED_FRESH | ROUTINE_OR_MM | ACTIVE_TRADER | BRIDGE_SOLVER
    reasons: list[str] = field(default_factory=list)
    deposit_usd: float = 0.0
    deposit_count: int = 0
    source: str = "arb_bridge2"
    via_wallet: str = ""
    first_deposit_ts: int | None = None
    last_deposit_ts: int | None = None
    account_value_usd: float = 0.0
    total_margin_used_usd: float = 0.0
    withdrawable_usd: float = 0.0
    spot_usdc: float = 0.0
    idle_usdc: float = 0.0
    total_notional_usd: float = 0.0
    positions: list[PerpPosition] = field(default_factory=list)
    top_coin: str = ""
    top_direction: str = ""
    top_notional_usd: float = 0.0
    top_coin_notional_pct: float = 0.0
    top_oi_impact_pct: float | None = None
    total_fills: int = 0
    fills_capped: bool = False
    recent_fills_14d: int = 0
    recent_fill_coins_14d: int = 0
    distinct_fill_coins: int = 0
    ledger_count: int = 0
    first_activity_ts: int | None = None
    account_age_hours: float | None = None
    prior_dormancy_days: float = 0.0
    is_fresh_account: bool = False
    is_dormant_reawakened: bool = False
    error: str = ""


@dataclass
class CoordinatedCluster:
    coin: str
    direction: str  # LONG | SHORT
    is_altcoin: bool
    wallet_count: int
    wallets: list[str]
    verdicts: list[str]
    total_notional_usd: float
    total_deposit_usd: float
    coin_oi_usd: float
    coin_day_vlm_usd: float
    oi_impact_pct: float | None
    severity: str  # CRITICAL | HIGH | MEDIUM


@dataclass
class ScanReport:
    scanned_at_ts: int
    hours: float
    min_deposit_usd: float
    rpc_url: str
    from_block: int
    to_block: int
    total_bridge2_logs: int
    total_bridge2_usd: float
    unique_bridge2_senders: int
    qualifying_direct_senders: int
    relay_unwrapped_count: int
    forward_unwrapped_count: int
    profiled_wallets: list[WalletForensicResult] = field(default_factory=list)
    clusters: list[CoordinatedCluster] = field(default_factory=list)
    forward_routes: list[ForwardRoute] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Pure Helpers & Formatting
# ---------------------------------------------------------------------------


def short_addr(addr: str) -> str:
    a = str(addr or "").strip()
    if len(a) <= 12:
        return a
    return f"{a[:6]}..{a[-4:]}"


def fmt_usd(val: float | None) -> str:
    if val is None or val < 0.5:
        return "—"
    if val >= 1_000_000_000:
        return f"${val / 1_000_000_000:.2f}B"
    if val >= 1_000_000:
        return f"${val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"${val / 1_000:.1f}K"
    return f"${val:.0f}"


def fmt_price(px: float | None) -> str:
    if px is None or px <= 0:
        return "—"
    if px >= 1_000:
        return f"${px:,.0f}"
    if px >= 1.0:
        return f"${px:,.2f}"
    return f"${px:.4f}"


def fmt_signed_usd(val: float | None) -> str:
    if val is None:
        return "—"
    sign = "+" if val >= 0 else "-"
    av = abs(val)
    if av >= 1_000_000:
        return f"{sign}${av / 1_000_000:.2f}M"
    if av >= 1_000:
        return f"{sign}${av / 1_000:.1f}K"
    return f"{sign}${av:.0f}"


def fmt_age_hours(hours: float | None) -> str:
    if hours is None:
        return "—"
    if hours < 24.0:
        return f"{hours:.1f}h"
    return f"{hours / 24.0:.1f}d"


def hl_explorer_url(addr: str) -> str:
    return f"https://app.hyperliquid.xyz/explorer/address/{addr}"


def arbiscan_addr_url(addr: str) -> str:
    return f"https://arbiscan.io/address/{addr}"


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if isinstance(val, str) and val.startswith("0x"):
            return int(val, 16)
        return int(val)
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Disk Cache
# ---------------------------------------------------------------------------


class DiskCache:
    def __init__(self, root: Path = DEFAULT_CACHE_DIR, ttl_sec: int = 1_800) -> None:
        self.root = root
        self.ttl_sec = ttl_sec
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        digest = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return self.root / f"{digest}.json"

    def get(self, key: str, *, ttl_override: int | None = None) -> Any | None:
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
        p = self._path(key)
        try:
            p.write_text(json.dumps(value), encoding="utf-8")
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Pure Parsing & Forensic Logic (100% Unit-Tested)
# ---------------------------------------------------------------------------


def decode_usdc_transfer_log(
    log: dict[str, Any],
    *,
    expected_to: str = HL_BRIDGE2_ADDR,
    expected_token: str = ARB_NATIVE_USDC_ADDR,
) -> DepositEvent | None:
    """Decode a raw Arbitrum ERC-20 USDC Transfer log into a DepositEvent."""
    if not isinstance(log, dict):
        return None
    if log.get("removed"):
        return None

    addr = str(log.get("address") or "").lower()
    if expected_token and addr and addr != expected_token.lower():
        return None

    topics = log.get("topics") or []
    if not isinstance(topics, list) or len(topics) < 3:
        return None
    if str(topics[0] or "").lower() != ERC20_TRANSFER_TOPIC0:
        return None

    from_topic = str(topics[1] or "").lower()
    to_topic = str(topics[2] or "").lower()
    if len(from_topic) < 42 or len(to_topic) < 42:
        return None

    sender = "0x" + from_topic[-40:]
    recipient = "0x" + to_topic[-40:]
    if expected_to and recipient != expected_to.lower():
        return None

    data_hex = str(log.get("data") or "0x0")
    raw_amount = _safe_int(data_hex, 0)
    if raw_amount <= 0:
        return None

    amount_usd = raw_amount / USDC_DECIMALS
    block_num = _safe_int(log.get("blockNumber"), 0)
    log_idx = _safe_int(log.get("logIndex"), 0)
    tx_hash = str(log.get("transactionHash") or "")
    ts_raw = log.get("blockTimestamp")
    ts = _safe_int(ts_raw, 0) if ts_raw is not None else None
    if ts == 0:
        ts = None

    return DepositEvent(
        wallet=sender,
        amount_usd=amount_usd,
        block_number=block_num,
        tx_hash=tx_hash,
        log_index=log_idx,
        timestamp=ts,
        source="arb_bridge2",
    )


def aggregate_deposits(
    events: list[DepositEvent],
    *,
    min_deposit_usd: float = 15_000.0,
) -> list[AggregatedDepositor]:
    """Aggregate DepositEvents per sender wallet and filter by min_deposit_usd."""
    grouped: dict[str, list[DepositEvent]] = defaultdict(list)
    for ev in events:
        w = ev.wallet.lower().strip()
        if w and ev.amount_usd > 0:
            grouped[w].append(ev)

    out: list[AggregatedDepositor] = []
    for wallet, items in grouped.items():
        total_usd = sum(x.amount_usd for x in items)
        if total_usd < min_deposit_usd:
            continue
        blocks = [x.block_number for x in items if x.block_number > 0]
        timestamps = [x.timestamp for x in items if x.timestamp is not None and x.timestamp > 0]
        txs = list(dict.fromkeys(x.tx_hash for x in items if x.tx_hash))
        # Preserve non-default source/via_wallet if all events share it
        sources = {x.source for x in items}
        src = items[0].source if len(sources) == 1 else "arb_bridge2"
        via = next((x.via_wallet for x in items if x.via_wallet), "")
        out.append(
            AggregatedDepositor(
                wallet=wallet,
                total_deposit_usd=round(total_usd, 2),
                deposit_count=len(items),
                first_deposit_ts=min(timestamps) if timestamps else None,
                last_deposit_ts=max(timestamps) if timestamps else None,
                first_block=min(blocks) if blocks else 0,
                last_block=max(blocks) if blocks else 0,
                tx_hashes=txs,
                source=src,
                via_wallet=via,
            )
        )
    out.sort(key=lambda x: (-x.total_deposit_usd, x.wallet))
    return out


def parse_meta_and_asset_ctxs(payload: Any) -> dict[str, CoinMarketInfo]:
    """Parse Hyperliquid `metaAndAssetCtxs` into coin -> CoinMarketInfo map."""
    out: dict[str, CoinMarketInfo] = {}
    if not isinstance(payload, list) or len(payload) < 2:
        return out
    meta, ctxs = payload[0], payload[1]
    if not isinstance(meta, dict) or not isinstance(ctxs, list):
        return out
    universe = meta.get("universe") or []
    for item, ctx in zip(universe, ctxs):
        if not isinstance(item, dict) or not isinstance(ctx, dict):
            continue
        coin = str(item.get("name") or "").strip()
        if not coin:
            continue
        mark_px = _safe_float(ctx.get("markPx") or ctx.get("midPx") or ctx.get("oraclePx"))
        oracle_px = _safe_float(ctx.get("oraclePx") or mark_px)
        oi_coins = _safe_float(ctx.get("openInterest"))
        oi_usd = oi_coins * mark_px if mark_px > 0 else 0.0
        out[coin] = CoinMarketInfo(
            coin=coin,
            mark_px=mark_px,
            oracle_px=oracle_px,
            open_interest_coins=oi_coins,
            open_interest_usd=oi_usd,
            day_ntl_vlm=_safe_float(ctx.get("dayNtlVlm")),
            funding=_safe_float(ctx.get("funding")),
            max_leverage=_safe_int(item.get("maxLeverage"), 0),
        )
    return out


def parse_perp_positions(
    clearinghouse_state: dict[str, Any],
    coin_markets: dict[str, CoinMarketInfo] | None = None,
) -> list[PerpPosition]:
    """Extract active non-zero perp positions sorted by notional USD descending."""
    markets = coin_markets or {}
    raw_positions = (clearinghouse_state or {}).get("assetPositions") or []
    positions: list[PerpPosition] = []
    for entry in raw_positions:
        if not isinstance(entry, dict):
            continue
        pos = entry.get("position") if isinstance(entry.get("position"), dict) else entry
        coin = str(pos.get("coin") or "").strip()
        szi = _safe_float(pos.get("szi"))
        if not coin or abs(szi) <= 1e-12:
            continue

        mkt = markets.get(coin)
        mark_px = mkt.mark_px if mkt and mkt.mark_px > 0 else _safe_float(pos.get("entryPx"))
        pos_val = abs(_safe_float(pos.get("positionValue")))
        if pos_val <= 0 and mark_px > 0:
            pos_val = abs(szi) * mark_px
        if pos_val <= 0:
            continue

        lev_obj = pos.get("leverage") if isinstance(pos.get("leverage"), dict) else {}
        lev_val = _safe_float(lev_obj.get("value"), 0.0)
        lev_type = str(lev_obj.get("type") or "cross")
        liq_raw = pos.get("liquidationPx")
        liq_px = _safe_float(liq_raw) if liq_raw not in (None, "", "null") else None
        if liq_px is not None and liq_px <= 0:
            liq_px = None

        coin_oi_usd = mkt.open_interest_usd if mkt else 0.0
        coin_day_vlm = mkt.day_ntl_vlm if mkt else 0.0
        oi_impact_pct = (pos_val / coin_oi_usd * 100.0) if coin_oi_usd > 0 else None

        positions.append(
            PerpPosition(
                coin=coin,
                direction="LONG" if szi > 0 else "SHORT",
                size_coins=szi,
                notional_usd=pos_val,
                entry_px=_safe_float(pos.get("entryPx")),
                mark_px=mark_px,
                unrealized_pnl=_safe_float(pos.get("unrealizedPnl")),
                margin_used=_safe_float(pos.get("marginUsed")),
                leverage=lev_val,
                leverage_type=lev_type,
                liquidation_px=liq_px,
                oi_impact_pct=oi_impact_pct,
                coin_oi_usd=coin_oi_usd,
                coin_day_vlm_usd=coin_day_vlm,
                is_major=coin.upper() in MAJOR_COINS,
            )
        )
    positions.sort(key=lambda p: (-p.notional_usd, p.coin))
    return positions


def compute_prior_dormancy_days(
    ledger: list[dict[str, Any]],
    fills: list[dict[str, Any]],
    *,
    now_ts: int,
    wakeup_window_hours: float = 72.0,
) -> tuple[int | None, float]:
    """Return `(first_activity_ts, max_prior_dormancy_days)` before the recent wakeup.

    Looks at all activity timestamps (ledger updates + fills) sorted ascending and finds
    the largest consecutive silence gap `t[i] - t[i-1]` whose end `t[i]` lies within
    `[now_ts - wakeup_window_hours*3600, now_ts]`.
    """
    ts_list: list[int] = []
    for item in ledger or []:
        t_ms = _safe_int((item or {}).get("time"), 0)
        if t_ms > 0:
            ts_list.append(t_ms // 1000)
    for item in fills or []:
        t_ms = _safe_int((item or {}).get("time"), 0)
        if t_ms > 0:
            ts_list.append(t_ms // 1000)

    if not ts_list:
        return None, 0.0

    ts_list.sort()
    first_ts = ts_list[0]
    wakeup_cutoff = int(now_ts - max(wakeup_window_hours, 24.0) * 3600.0)

    max_gap_days = 0.0
    for idx in range(1, len(ts_list)):
        if ts_list[idx] >= wakeup_cutoff:
            gap_days = (ts_list[idx] - ts_list[idx - 1]) / 86_400.0
            if gap_days > max_gap_days:
                max_gap_days = gap_days
    return first_ts, round(max_gap_days, 2)


def extract_outgoing_hl_sends(
    wallet: str,
    ledger: list[dict[str, Any]],
    *,
    since_ts: int,
) -> list[dict[str, Any]]:
    """Extract outgoing internal Hyperliquid USDC `send` / `subAccountTransfer` entries."""
    w_low = wallet.lower()
    out: list[dict[str, Any]] = []
    for item in ledger or []:
        if not isinstance(item, dict):
            continue
        t_sec = _safe_int(item.get("time"), 0) // 1000
        if t_sec < since_ts:
            continue
        delta = item.get("delta") or {}
        if not isinstance(delta, dict):
            continue
        dtype = str(delta.get("type") or "")
        if dtype == "send":
            src = str(delta.get("user") or "").lower()
            dst = str(delta.get("destination") or "").lower()
            token = str(delta.get("token") or "USDC").upper()
            amt = _safe_float(delta.get("usdcValue") or delta.get("amount"))
            if src == w_low and dst and dst != w_low and token == "USDC" and amt > 0:
                out.append({"destination": dst, "amount_usd": amt, "timestamp": t_sec, "type": dtype})
        elif dtype == "subAccountTransfer":
            src = str(delta.get("user") or "").lower()
            dst = str(delta.get("destination") or "").lower()
            amt = _safe_float(delta.get("usdc"))
            if src == w_low and dst and dst != w_low and amt > 0:
                out.append({"destination": dst, "amount_usd": amt, "timestamp": t_sec, "type": dtype})
    return out


def is_bridge_solver_wallet(
    wallet: str,
    ledger: list[dict[str, Any]],
    *,
    since_ts: int,
) -> bool:
    """Detect cross-chain bridge solvers / relayers fanning out USDC to many HL users."""
    sends = extract_outgoing_hl_sends(wallet, ledger, since_ts=since_ts)
    unique_dests = {s["destination"] for s in sends}
    return len(sends) >= SOLVER_MIN_SENDS and len(unique_dests) >= SOLVER_MIN_UNIQUE_DESTS


def classify_hl_wallet(
    depositor: AggregatedDepositor,
    clearinghouse_state: dict[str, Any],
    fills: list[dict[str, Any]],
    ledger: list[dict[str, Any]],
    coin_markets: dict[str, CoinMarketInfo] | None = None,
    *,
    spot_usdc: float = 0.0,
    now_ts: int | None = None,
    scan_hours: float = 8.0,
) -> WalletForensicResult:
    """Pure deterministic classification of a bridged Hyperliquid wallet."""
    now = int(now_ts if now_ts is not None else time.time())
    since_ts = int(now - max(scan_hours, 1.0) * 3600.0)

    ms = (clearinghouse_state or {}).get("marginSummary") or {}
    account_val = _safe_float(ms.get("accountValue"))
    margin_used = _safe_float(ms.get("totalMarginUsed"))
    withdrawable = _safe_float((clearinghouse_state or {}).get("withdrawable"))
    free_perp_margin = max(0.0, account_val - margin_used)
    # In Hyperliquid Unified Account mode, spot USDC mirrors perp equity — take max() to avoid double counting.
    idle_usdc = max(free_perp_margin, withdrawable, max(0.0, spot_usdc))

    positions = parse_perp_positions(clearinghouse_state, coin_markets=coin_markets)
    total_notional = sum(p.notional_usd for p in positions)
    top_pos = positions[0] if positions else None
    top_pct = (top_pos.notional_usd / total_notional * 100.0) if (top_pos and total_notional > 0) else 0.0

    total_fills = len(fills or [])
    fills_capped = total_fills >= 2000
    distinct_fill_coins = len({str(f.get("coin") or "") for f in (fills or []) if isinstance(f, dict) and f.get("coin")})

    cutoff_14d_ms = (now - 14 * 86_400) * 1000
    recent_14d = [f for f in (fills or []) if isinstance(f, dict) and _safe_int(f.get("time"), 0) >= cutoff_14d_ms]
    recent_fills_14d = len(recent_14d)
    recent_fill_coins_14d = len({str(f.get("coin") or "") for f in recent_14d if f.get("coin")})

    ledger_count = len(ledger or [])
    first_ts, prior_dormancy_days = compute_prior_dormancy_days(
        ledger,
        fills,
        now_ts=now,
        wakeup_window_hours=max(scan_hours, FRESH_MAX_AGE_HOURS),
    )
    if first_ts is None:
        first_ts = depositor.first_deposit_ts or depositor.last_deposit_ts
    account_age_hours = max(0.0, (now - first_ts) / 3600.0) if first_ts else None

    # 1. Bridge Solver / Relayer check
    if is_bridge_solver_wallet(depositor.wallet, ledger, since_ts=since_ts):
        return WalletForensicResult(
            wallet=depositor.wallet,
            verdict="BRIDGE_SOLVER",
            reasons=["High-fanout outgoing HL USDC sends (cross-chain solver/relayer)"],
            deposit_usd=depositor.total_deposit_usd,
            deposit_count=depositor.deposit_count,
            source=depositor.source,
            via_wallet=depositor.via_wallet,
            first_deposit_ts=depositor.first_deposit_ts,
            last_deposit_ts=depositor.last_deposit_ts,
            account_value_usd=account_val,
            total_margin_used_usd=margin_used,
            withdrawable_usd=withdrawable,
            spot_usdc=spot_usdc,
            idle_usdc=idle_usdc,
            total_notional_usd=total_notional,
            positions=positions,
            total_fills=total_fills,
            fills_capped=fills_capped,
            recent_fills_14d=recent_fills_14d,
            recent_fill_coins_14d=recent_fill_coins_14d,
            distinct_fill_coins=distinct_fill_coins,
            ledger_count=ledger_count,
            first_activity_ts=first_ts,
            account_age_hours=account_age_hours,
            prior_dormancy_days=prior_dormancy_days,
        )

    # 2. Fresh vs Dormant account identity
    # Dormant takes precedence over low-fill count when the account is >72h old and had >=14d silence.
    is_dormant = (
        account_age_hours is not None
        and account_age_hours > FRESH_MAX_AGE_HOURS
        and prior_dormancy_days >= DORMANT_MIN_SILENCE_DAYS
    )
    is_fresh = (not is_dormant) and (
        (account_age_hours is not None and account_age_hours <= FRESH_MAX_AGE_HOURS)
        or total_fills <= FRESH_MAX_FILLS
    )
    # Stricter freshness guard for ARMED_FRESH (avoids flagging old non-trading deposit proxies with 100+ ledger ops)
    is_fresh_for_armed = (not is_dormant) and (
        (account_age_hours is not None and account_age_hours <= FRESH_MAX_AGE_HOURS)
        or (total_fills <= FRESH_MAX_FILLS and ledger_count <= 10)
    )

    # 3. Routine / HFT / MM check (based on recent 14d fills or hedged multi-coin book)
    routine_reasons: list[str] = []
    if recent_fills_14d > ROUTINE_MIN_RECENT_FILLS and recent_fill_coins_14d >= ROUTINE_MIN_RECENT_COINS:
        routine_reasons.append(f"high recent cadence ({recent_fills_14d} fills/14d across {recent_fill_coins_14d} coins)")
    elif recent_fills_14d >= ROUTINE_ABS_RECENT_FILLS:
        routine_reasons.append(f"high recent fill volume ({recent_fills_14d} fills/14d)")
    if len(positions) > CONCENTRATED_MAX_POSITIONS:
        routine_reasons.append(f"multi-coin book ({len(positions)} active positions)")
    elif len(positions) == 2 and top_pct < CONCENTRATED_MIN_PCT:
        routine_reasons.append(f"hedged/split 2-coin book (top coin {top_pct:.0f}% < {CONCENTRATED_MIN_PCT:.0f}%)")
    is_routine_or_mm = len(routine_reasons) > 0

    # 4. Unhedged concentrated directional perp check
    is_concentrated_directional = (
        top_pos is not None
        and 1 <= len(positions) <= CONCENTRATED_MAX_POSITIONS
        and top_pct >= CONCENTRATED_MIN_PCT
        and top_pos.notional_usd >= CONCENTRATED_MIN_NOTIONAL_USD
    )

    # 5. Deterministic Verdict Assignment
    reasons: list[str] = []
    if is_dormant and is_concentrated_directional and not is_routine_or_mm:
        verdict = "DORMANT_INSIDER"
        reasons.append(f"silent {prior_dormancy_days:.1f}d then bridged {fmt_usd(depositor.total_deposit_usd)}")
        reasons.append(
            f"concentrated {top_pos.direction} {top_pos.coin} {fmt_usd(top_pos.notional_usd)} ({top_pct:.0f}%)"
        )
    elif is_fresh and is_concentrated_directional and not is_routine_or_mm:
        verdict = "FRESH_INSIDER"
        age_txt = fmt_age_hours(account_age_hours)
        reasons.append(f"fresh HL account (age {age_txt}, {total_fills} fills)")
        reasons.append(
            f"concentrated {top_pos.direction} {top_pos.coin} {fmt_usd(top_pos.notional_usd)} ({top_pct:.0f}%)"
        )
    elif (
        (is_fresh_for_armed or is_dormant)
        and not is_routine_or_mm
        and not is_concentrated_directional
        and depositor.total_deposit_usd >= ARMED_MIN_DEPOSIT_USD
        and idle_usdc >= ARMED_MIN_IDLE_USDC
    ):
        verdict = "ARMED_FRESH"
        tag = f"dormant {prior_dormancy_days:.1f}d" if is_dormant else f"fresh age {fmt_age_hours(account_age_hours)}"
        reasons.append(f"{tag}, bridged {fmt_usd(depositor.total_deposit_usd)}, idle USDC {fmt_usd(idle_usdc)}")
    elif is_routine_or_mm:
        verdict = "ROUTINE_OR_MM"
        reasons.extend(routine_reasons)
    else:
        verdict = "ACTIVE_TRADER"
        if not positions:
            reasons.append("no open perp positions")
        elif top_pos and top_pos.notional_usd < CONCENTRATED_MIN_NOTIONAL_USD:
            reasons.append(f"small position ({fmt_usd(top_pos.notional_usd)} < $25K)")
        else:
            reasons.append(f"established account (age {fmt_age_hours(account_age_hours)}, gap {prior_dormancy_days:.1f}d)")

    return WalletForensicResult(
        wallet=depositor.wallet,
        verdict=verdict,
        reasons=reasons,
        deposit_usd=depositor.total_deposit_usd,
        deposit_count=depositor.deposit_count,
        source=depositor.source,
        via_wallet=depositor.via_wallet,
        first_deposit_ts=depositor.first_deposit_ts,
        last_deposit_ts=depositor.last_deposit_ts,
        account_value_usd=account_val,
        total_margin_used_usd=margin_used,
        withdrawable_usd=withdrawable,
        spot_usdc=spot_usdc,
        idle_usdc=idle_usdc,
        total_notional_usd=total_notional,
        positions=positions,
        top_coin=top_pos.coin if top_pos else "",
        top_direction=top_pos.direction if top_pos else "",
        top_notional_usd=top_pos.notional_usd if top_pos else 0.0,
        top_coin_notional_pct=round(top_pct, 1),
        top_oi_impact_pct=top_pos.oi_impact_pct if top_pos else None,
        total_fills=total_fills,
        fills_capped=fills_capped,
        recent_fills_14d=recent_fills_14d,
        recent_fill_coins_14d=recent_fill_coins_14d,
        distinct_fill_coins=distinct_fill_coins,
        ledger_count=ledger_count,
        first_activity_ts=first_ts,
        account_age_hours=round(account_age_hours, 2) if account_age_hours is not None else None,
        prior_dormancy_days=prior_dormancy_days,
        is_fresh_account=is_fresh,
        is_dormant_reawakened=is_dormant,
    )


def detect_coordinated_clusters(
    results: list[WalletForensicResult],
    coin_markets: dict[str, CoinMarketInfo] | None = None,
) -> list[CoordinatedCluster]:
    """Detect >=2 FRESH_INSIDER / DORMANT_INSIDER wallets on the same coin & direction."""
    markets = coin_markets or {}
    buckets: dict[tuple[str, str], list[WalletForensicResult]] = defaultdict(list)
    for r in results:
        if r.verdict not in ("FRESH_INSIDER", "DORMANT_INSIDER"):
            continue
        if not r.top_coin or not r.top_direction:
            continue
        buckets[(r.top_coin, r.top_direction)].append(r)

    clusters: list[CoordinatedCluster] = []
    for (coin, direction), members in buckets.items():
        if len(members) < 2:
            continue
        members_sorted = sorted(members, key=lambda x: -x.top_notional_usd)
        total_ntl = sum(m.top_notional_usd for m in members_sorted)
        total_dep = sum(m.deposit_usd for m in members_sorted)
        mkt = markets.get(coin)
        oi_usd = mkt.open_interest_usd if mkt else 0.0
        day_vlm = mkt.day_ntl_vlm if mkt else 0.0
        oi_pct = (total_ntl / oi_usd * 100.0) if oi_usd > 0 else None
        is_alt = coin.upper() not in MAJOR_COINS

        if is_alt and ((oi_pct is not None and oi_pct >= 1.0) or total_ntl >= 200_000.0 or len(members) >= 3):
            sev = "CRITICAL"
        elif is_alt or len(members) >= 3 or total_ntl >= 500_000.0:
            sev = "HIGH"
        else:
            sev = "MEDIUM"

        clusters.append(
            CoordinatedCluster(
                coin=coin,
                direction=direction,
                is_altcoin=is_alt,
                wallet_count=len(members_sorted),
                wallets=[m.wallet for m in members_sorted],
                verdicts=[m.verdict for m in members_sorted],
                total_notional_usd=total_ntl,
                total_deposit_usd=total_dep,
                coin_oi_usd=oi_usd,
                coin_day_vlm_usd=day_vlm,
                oi_impact_pct=round(oi_pct, 4) if oi_pct is not None else None,
                severity=sev,
            )
        )

    clusters.sort(
        key=lambda c: (
            0 if c.is_altcoin else 1,
            -(c.oi_impact_pct if c.oi_impact_pct is not None else -1.0),
            -c.total_notional_usd,
        )
    )
    return clusters


# ---------------------------------------------------------------------------
# Live Network Clients (Arbitrum One JSON-RPC + Hyperliquid Info API)
# ---------------------------------------------------------------------------


class ArbitrumBridgeScanner:
    def __init__(
        self,
        rpc_urls: list[str] | None = None,
        cache: DiskCache | None = None,
        timeout: float = 25.0,
        pace_sec: float = 0.12,
    ) -> None:
        env_rpc = os.getenv("ARB_RPC_URL", "").strip()
        urls = list(rpc_urls) if rpc_urls else list(DEFAULT_ARB_RPCS)
        if env_rpc and env_rpc not in urls:
            urls.insert(0, env_rpc)
        self.rpc_urls = urls
        self.active_rpc = urls[0]
        self.cache = cache
        self.pace_sec = pace_sec
        self._client = httpx.Client(timeout=timeout)
        self._req_id = 0

    def close(self) -> None:
        self._client.close()

    def _rpc_call(self, method: str, params: list[Any], *, allow_failover: bool = True) -> Any:
        urls = [self.active_rpc] + [u for u in self.rpc_urls if u != self.active_rpc]
        if not allow_failover:
            urls = [self.active_rpc]
        last_err = ""
        for url in urls:
            for attempt in range(3):
                self._req_id += 1
                try:
                    resp = self._client.post(
                        url,
                        json={"jsonrpc": "2.0", "id": self._req_id, "method": method, "params": params},
                    )
                    if resp.status_code in (429, 502, 503, 504):
                        time.sleep(0.5 * (attempt + 1))
                        continue
                    data = resp.json()
                    if "result" in data:
                        self.active_rpc = url
                        return data["result"]
                    err = data.get("error") or {}
                    last_err = f"{url}: {err.get('code')} {err.get('message')}"
                    # Non-retryable range/archive error — let caller shrink chunk or switch RPC
                    msg_low = str(err.get("message") or "").lower()
                    if any(k in msg_low for k in ("archive", "token", "range", "limit", "too many", "exceed")):
                        break
                    time.sleep(0.35 * (attempt + 1))
                except Exception as exc:
                    last_err = f"{url}: {type(exc).__name__}: {exc}"
                    time.sleep(0.35 * (attempt + 1))
        raise RuntimeError(f"Arbitrum RPC {method} failed: {last_err}")

    def get_latest_block(self) -> tuple[int, int]:
        blk_hex = self._rpc_call("eth_blockNumber", [])
        latest = _safe_int(blk_hex, 0)
        ts = self.get_block_timestamp(latest)
        return latest, ts

    def get_block_timestamp(self, block_num: int) -> int:
        ckey = f"arb_blk_ts:{block_num}"
        if self.cache:
            cached = self.cache.get(ckey, ttl_override=86_400)
            if isinstance(cached, int) and cached > 0:
                return cached
        blk = self._rpc_call("eth_getBlockByNumber", [hex(block_num), False])
        ts = _safe_int((blk or {}).get("timestamp"), 0)
        if self.cache and ts > 0:
            self.cache.set(ckey, ts)
        return ts

    def find_start_block(self, latest_block: int, latest_ts: int, hours: float) -> tuple[int, int]:
        """Calibrate Arbitrum start block for `hours` lookback using live block time."""
        target_ts = int(latest_ts - hours * 3600.0)
        probe_span = min(20_000, max(1_000, latest_block - 1))
        probe_ts = self.get_block_timestamp(latest_block - probe_span)
        sec_per_block = max(0.15, min(2.0, (latest_ts - probe_ts) / float(probe_span))) if probe_ts > 0 else 0.26
        est_blocks = int(round((hours * 3600.0) / sec_per_block))
        start_block = max(1, latest_block - est_blocks)

        # One refinement step to land within ~2-5 minutes of requested hours
        start_ts = self.get_block_timestamp(start_block)
        if start_ts > 0:
            diff_sec = start_ts - target_ts
            if abs(diff_sec) > 300:
                adjust = int(round(diff_sec / sec_per_block))
                start_block = max(1, min(latest_block - 100, start_block - adjust))
                start_ts = self.get_block_timestamp(start_block)
        return start_block, start_ts

    def fetch_usdc_bridge2_deposits(
        self,
        from_block: int,
        to_block: int,
        *,
        from_ts: int,
        to_ts: int,
        initial_chunk: int = 20_000,
        min_chunk: int = 2_000,
        verbose: bool = False,
    ) -> list[DepositEvent]:
        """Scan Arbitrum USDC Transfer logs to Bridge2 using adaptive chunking."""
        events: list[DepositEvent] = []
        chunk = max(min_chunk, initial_chunk)
        cur = from_block
        block_span = max(1, to_block - from_block)

        while cur <= to_block:
            end = min(cur + chunk - 1, to_block)
            ckey = f"arb_b2_logs:{cur}:{end}"
            raw_logs = self.cache.get(ckey, ttl_override=3_600) if (self.cache and end < to_block - 500) else None

            if raw_logs is None:
                try:
                    raw_logs = self._rpc_call(
                        "eth_getLogs",
                        [
                            {
                                "address": ARB_NATIVE_USDC_ADDR,
                                "fromBlock": hex(cur),
                                "toBlock": hex(end),
                                "topics": [ERC20_TRANSFER_TOPIC0, None, HL_BRIDGE2_TOPIC],
                            }
                        ],
                    )
                    if self.cache and end < to_block - 500 and isinstance(raw_logs, list):
                        self.cache.set(ckey, raw_logs)
                except RuntimeError:
                    if chunk > min_chunk:
                        chunk = max(min_chunk, chunk // 2)
                        if verbose:
                            print(f"[arb] shrinking chunk to {chunk} blocks at {cur}", file=sys.stderr, flush=True)
                        continue
                    raise
                if self.pace_sec > 0:
                    time.sleep(self.pace_sec)

            for lg in raw_logs or []:
                ev = decode_usdc_transfer_log(lg)
                if ev is None:
                    continue
                if ev.timestamp is None and from_ts > 0 and to_ts >= from_ts:
                    frac = max(0.0, min(1.0, (ev.block_number - from_block) / float(block_span)))
                    ev.timestamp = int(round(from_ts + frac * (to_ts - from_ts)))
                events.append(ev)

            if verbose:
                print(
                    f"[arb] blocks {cur}..{end} ({len(raw_logs or [])} logs, total={len(events)})",
                    file=sys.stderr,
                    flush=True,
                )
            cur = end + 1

        return events


class HyperliquidInfoClient:
    def __init__(
        self,
        url: str = HL_INFO_URL,
        cache: DiskCache | None = None,
        timeout: float = 20.0,
        pace_sec: float = 0.12,
    ) -> None:
        self.url = url
        self.cache = cache
        self.pace_sec = pace_sec
        self._client = httpx.Client(timeout=timeout)

    def close(self) -> None:
        self._client.close()

    def _post(self, payload: dict[str, Any], *, cache_key: str | None = None, ttl: int = 300) -> Any:
        if cache_key and self.cache:
            cached = self.cache.get(cache_key, ttl_override=ttl)
            if cached is not None:
                return cached
        last_err = ""
        for attempt in range(4):
            try:
                resp = self._client.post(self.url, json=payload)
                if resp.status_code in (429, 502, 503, 504):
                    time.sleep(0.7 * (attempt + 1))
                    continue
                resp.raise_for_status()
                data = resp.json()
                if cache_key and self.cache:
                    self.cache.set(cache_key, data)
                if self.pace_sec > 0:
                    time.sleep(self.pace_sec)
                return data
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {exc}"
                time.sleep(0.5 * (attempt + 1))
        raise RuntimeError(f"Hyperliquid API {payload.get('type')} failed: {last_err}")

    def fetch_meta_and_asset_ctxs(self) -> dict[str, CoinMarketInfo]:
        raw = self._post({"type": "metaAndAssetCtxs"}, cache_key="hl_meta_ctxs", ttl=120)
        return parse_meta_and_asset_ctxs(raw)

    def fetch_clearinghouse_state(self, user: str) -> dict[str, Any]:
        u = user.lower()
        res = self._post({"type": "clearinghouseState", "user": u}, cache_key=f"hl_ch:{u}", ttl=120)
        return res if isinstance(res, dict) else {}

    def fetch_spot_usdc(self, user: str) -> float:
        u = user.lower()
        res = self._post({"type": "spotClearinghouseState", "user": u}, cache_key=f"hl_spot:{u}", ttl=120)
        if not isinstance(res, dict):
            return 0.0
        for bal in res.get("balances") or []:
            if isinstance(bal, dict) and str(bal.get("coin") or "").upper() == "USDC":
                return _safe_float(bal.get("total"))
        return 0.0

    def fetch_user_fills(self, user: str) -> list[dict[str, Any]]:
        u = user.lower()
        res = self._post({"type": "userFills", "user": u}, cache_key=f"hl_fills:{u}", ttl=180)
        return res if isinstance(res, list) else []

    def fetch_ledger_updates(
        self,
        user: str,
        *,
        start_time_ms: int = 0,
        paginate: bool = False,
        max_pages: int = 5,
    ) -> list[dict[str, Any]]:
        u = user.lower()
        if not paginate:
            res = self._post(
                {"type": "userNonFundingLedgerUpdates", "user": u, "startTime": start_time_ms},
                cache_key=f"hl_ledger:{u}:{start_time_ms}",
                ttl=180,
            )
            return res if isinstance(res, list) else []

        # Paginate forward (oldest-first) for high-volume wallets such as Relay Solver
        merged: list[dict[str, Any]] = []
        seen_keys: set[tuple[int, str]] = set()
        cursor_ms = start_time_ms
        for page in range(max_pages):
            batch = self._post(
                {"type": "userNonFundingLedgerUpdates", "user": u, "startTime": cursor_ms},
                cache_key=f"hl_ledger_pg:{u}:{cursor_ms}",
                ttl=180,
            )
            if not isinstance(batch, list) or not batch:
                break
            added = 0
            last_t = cursor_ms
            for item in batch:
                t_ms = _safe_int((item or {}).get("time"), 0)
                h = str((item or {}).get("hash") or "")
                key = (t_ms, h)
                if key not in seen_keys:
                    seen_keys.add(key)
                    merged.append(item)
                    added += 1
                if t_ms > last_t:
                    last_t = t_ms
            if len(batch) < 2000 or added == 0 or last_t <= cursor_ms:
                break
            cursor_ms = last_t + 1
        return merged

    def fetch_full_wallet_history(
        self,
        user: str,
        *,
        now_ts: int,
        scan_hours: float = 8.0,
    ) -> list[dict[str, Any]]:
        """Fetch ledger updates from epoch 0, merging recent windows if 2000-entry cap hit."""
        base = self.fetch_ledger_updates(user, start_time_ms=0, paginate=False)
        if len(base) < 2000:
            return base
        # Cap hit: fetch the active scan window (catches high-frequency solvers & forwards)
        # AND the 15-day lookback (prevents false dormancy gaps).
        win_start_ms = max(0, int((now_ts - max(scan_hours, 1.0) * 3600.0) * 1000))
        d15_start_ms = max(0, (now_ts - 15 * 86_400) * 1000)
        recent_win = self.fetch_ledger_updates(user, start_time_ms=win_start_ms, paginate=False)
        recent_15d = self.fetch_ledger_updates(user, start_time_ms=d15_start_ms, paginate=False)
        seen: set[tuple[int, str]] = set()
        merged: list[dict[str, Any]] = []
        for item in base + recent_15d + recent_win:
            key = (_safe_int((item or {}).get("time"), 0), str((item or {}).get("hash") or ""))
            if key not in seen:
                seen.add(key)
                merged.append(item)
        merged.sort(key=lambda x: _safe_int((x or {}).get("time"), 0))
        return merged


# ---------------------------------------------------------------------------
# End-to-End Live Scan Orchestrator
# ---------------------------------------------------------------------------


def run_live_scan(
    *,
    hours: float = 8.0,
    min_deposit_usd: float = 15_000.0,
    max_wallets: int = 50,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    verbose: bool = True,
) -> ScanReport:
    cache = DiskCache(cache_dir)
    arb = ArbitrumBridgeScanner(cache=cache)
    hl = HyperliquidInfoClient(cache=cache)
    notes: list[str] = []

    try:
        latest_block, latest_ts = arb.get_latest_block()
        now_ts = latest_ts or int(time.time())
        from_block, from_ts = arb.find_start_block(latest_block, now_ts, hours)
        if verbose:
            print(
                f"[scan] Arbitrum RPC={arb.active_rpc} blocks {from_block}..{latest_block} "
                f"({latest_block - from_block:,} blocks, ~{(now_ts - from_ts)/3600:.2f}h)",
                file=sys.stderr,
                flush=True,
            )

        raw_events = arb.fetch_usdc_bridge2_deposits(
            from_block,
            latest_block,
            from_ts=from_ts,
            to_ts=now_ts,
            initial_chunk=20_000,
            verbose=verbose,
        )
        total_bridge2_usd = sum(e.amount_usd for e in raw_events)
        unique_senders = len({e.wallet for e in raw_events})
        direct_depositors = aggregate_deposits(raw_events, min_deposit_usd=min_deposit_usd)

        if verbose:
            print(
                f"[scan] Bridge2 logs={len(raw_events)}, unique={unique_senders}, "
                f"total=${total_bridge2_usd:,.0f}, >={fmt_usd(min_deposit_usd)}={len(direct_depositors)}",
                file=sys.stderr,
                flush=True,
            )

        coin_markets = hl.fetch_meta_and_asset_ctxs()
        since_ts = int(now_ts - hours * 3600.0)

        profiled: list[WalletForensicResult] = []
        seen_wallets: set[str] = set()
        extra_queue: list[AggregatedDepositor] = []
        forward_routes: list[ForwardRoute] = []
        relay_unwrapped = 0
        forward_unwrapped = 0

        def _profile_one(
            dep: AggregatedDepositor,
            idx_label: str,
        ) -> tuple[WalletForensicResult, list[dict[str, Any]]]:
            if verbose:
                print(
                    f"[hl {idx_label}] {short_addr(dep.wallet)} ({dep.source}) dep={fmt_usd(dep.total_deposit_usd)}",
                    file=sys.stderr,
                    flush=True,
                )
            ch_state = hl.fetch_clearinghouse_state(dep.wallet)
            spot_usdc = hl.fetch_spot_usdc(dep.wallet)
            fills = hl.fetch_user_fills(dep.wallet)
            ledger = hl.fetch_full_wallet_history(dep.wallet, now_ts=now_ts, scan_hours=hours)
            res = classify_hl_wallet(
                dep,
                ch_state,
                fills,
                ledger,
                coin_markets=coin_markets,
                spot_usdc=spot_usdc,
                now_ts=now_ts,
                scan_hours=hours,
            )
            return res, ledger

        # Pass 1: Direct Arbitrum -> Bridge2 depositors
        direct_cap = direct_depositors[:max_wallets]
        for idx, dep in enumerate(direct_cap, 1):
            seen_wallets.add(dep.wallet)
            try:
                res, ledger = _profile_one(dep, f"direct {idx}/{len(direct_cap)}")
            except Exception as exc:
                profiled.append(
                    WalletForensicResult(
                        wallet=dep.wallet,
                        verdict="ACTIVE_TRADER",
                        reasons=[f"API error: {exc}"],
                        deposit_usd=dep.total_deposit_usd,
                        deposit_count=dep.deposit_count,
                        source=dep.source,
                        error=str(exc),
                    )
                )
                continue
            profiled.append(res)

            # Unwrap Bridge Solver / Relayer outgoing HL sends in the scan window
            if res.verdict == "BRIDGE_SOLVER":
                solver_ledger = hl.fetch_ledger_updates(
                    dep.wallet,
                    start_time_ms=since_ts * 1000,
                    paginate=True,
                    max_pages=6,
                )
                sends = extract_outgoing_hl_sends(dep.wallet, solver_ledger, since_ts=since_ts)
                by_dst: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for s in sends:
                    by_dst[s["destination"]].append(s)
                for dst, items in sorted(by_dst.items(), key=lambda kv: -sum(x["amount_usd"] for x in kv[1])):
                    amt = sum(x["amount_usd"] for x in items)
                    if amt < min_deposit_usd or dst in seen_wallets:
                        continue
                    ts_list = [x["timestamp"] for x in items]
                    extra_queue.append(
                        AggregatedDepositor(
                            wallet=dst,
                            total_deposit_usd=round(amt, 2),
                            deposit_count=len(items),
                            first_deposit_ts=min(ts_list),
                            last_deposit_ts=max(ts_list),
                            source="relay_send",
                            via_wallet=dep.wallet,
                        )
                    )
                    forward_routes.append(
                        ForwardRoute(
                            sender=dep.wallet,
                            destination=dst,
                            amount_usd=round(amt, 2),
                            timestamp=max(ts_list),
                            kind="bridge_solver",
                        )
                    )
                    relay_unwrapped += 1

            # Unwrap 1-hop HL internal split/forward wallets when depositor holds 0 open positions
            elif not res.positions:
                sends = extract_outgoing_hl_sends(dep.wallet, ledger, since_ts=since_ts)
                if sends:
                    by_dst = defaultdict(list)
                    for s in sends:
                        by_dst[s["destination"]].append(s)
                    total_sent = sum(s["amount_usd"] for s in sends)
                    if total_sent >= dep.total_deposit_usd * 0.5 and len(by_dst) <= 4:
                        for dst, items in sorted(by_dst.items(), key=lambda kv: -sum(x["amount_usd"] for x in kv[1])):
                            amt = sum(x["amount_usd"] for x in items)
                            if amt < min_deposit_usd or dst in seen_wallets:
                                continue
                            ts_list = [x["timestamp"] for x in items]
                            extra_queue.append(
                                AggregatedDepositor(
                                    wallet=dst,
                                    total_deposit_usd=round(amt, 2),
                                    deposit_count=len(items),
                                    first_deposit_ts=min(ts_list),
                                    last_deposit_ts=max(ts_list),
                                    source="hl_forward",
                                    via_wallet=dep.wallet,
                                    via_dormancy_days=res.prior_dormancy_days,
                                )
                            )
                            forward_routes.append(
                                ForwardRoute(
                                    sender=dep.wallet,
                                    destination=dst,
                                    amount_usd=round(amt, 2),
                                    timestamp=max(ts_list),
                                    kind="split_forward",
                                    sender_dormancy_days=res.prior_dormancy_days,
                                )
                            )
                            forward_unwrapped += 1

        # Pass 2: Profile unwrapped relay/forward recipients within remaining budget
        remaining = max(0, max_wallets - len(profiled))
        extra_queue.sort(key=lambda x: (-x.total_deposit_usd, x.wallet))
        dedup_extra: list[AggregatedDepositor] = []
        for item in extra_queue:
            if item.wallet not in seen_wallets:
                seen_wallets.add(item.wallet)
                dedup_extra.append(item)
        for idx, dep in enumerate(dedup_extra[:remaining], 1):
            try:
                res, _ = _profile_one(dep, f"unwrapped {idx}/{min(remaining, len(dedup_extra))}")
                profiled.append(res)
            except Exception as exc:
                profiled.append(
                    WalletForensicResult(
                        wallet=dep.wallet,
                        verdict="ACTIVE_TRADER",
                        reasons=[f"API error: {exc}"],
                        deposit_usd=dep.total_deposit_usd,
                        deposit_count=dep.deposit_count,
                        source=dep.source,
                        via_wallet=dep.via_wallet,
                        error=str(exc),
                    )
                )

        clusters = detect_coordinated_clusters(profiled, coin_markets=coin_markets)

        if arb.active_rpc != "https://arbitrum-one-rpc.publicnode.com":
            notes.append(
                f"RPC Arbitrum One: `{arb.active_rpc}` (`publicnode.com` требует персональный токен для `eth_getLogs`)."
            )

        return ScanReport(
            scanned_at_ts=now_ts,
            hours=hours,
            min_deposit_usd=min_deposit_usd,
            rpc_url=arb.active_rpc,
            from_block=from_block,
            to_block=latest_block,
            total_bridge2_logs=len(raw_events),
            total_bridge2_usd=round(total_bridge2_usd, 2),
            unique_bridge2_senders=unique_senders,
            qualifying_direct_senders=len(direct_depositors),
            relay_unwrapped_count=relay_unwrapped,
            forward_unwrapped_count=forward_unwrapped,
            profiled_wallets=profiled,
            clusters=clusters,
            forward_routes=forward_routes,
            notes=notes,
        )
    finally:
        arb.close()
        hl.close()


# ---------------------------------------------------------------------------
# Obsidian Markdown Rendering
# ---------------------------------------------------------------------------


def render_obsidian_report(report: ScanReport) -> str:
    """Render live scan results into clean Russian Obsidian Markdown."""
    now_dt = datetime.fromtimestamp(report.scanned_at_ts, tz=timezone.utc)
    now_utc = now_dt.strftime("%Y-%m-%d %H:%M UTC")

    verdict_counts: dict[str, int] = defaultdict(int)
    for w in report.profiled_wallets:
        verdict_counts[w.verdict] += 1

    insiders = [
        w for w in report.profiled_wallets if w.verdict in ("FRESH_INSIDER", "DORMANT_INSIDER")
    ]
    insiders.sort(
        key=lambda x: (
            0 if (x.top_coin and x.top_coin.upper() not in MAJOR_COINS) else 1,
            -(x.top_oi_impact_pct if x.top_oi_impact_pct is not None else -1.0),
            -x.top_notional_usd,
        )
    )

    armed = [w for w in report.profiled_wallets if w.verdict == "ARMED_FRESH"]
    armed.sort(key=lambda x: -x.idle_usdc)

    others = [
        w for w in report.profiled_wallets
        if w.verdict not in ("FRESH_INSIDER", "DORMANT_INSIDER", "ARMED_FRESH")
    ]
    others.sort(key=lambda x: (-x.deposit_usd, -x.total_notional_usd))

    lines: list[str] = [
        "---",
        "tags: [hex-oracle, forensics, hyperliquid, insiders, step2]",
        f"updated: {now_utc}",
        "---",
        "",
        "# 🕵️ Hyperliquid Инсайдеры — Fresh-Deposit & Dormant Forensics (Шаг 2)",
        "",
        f"> Собрано скриптом `tools/hyperliquid_insiders.py` ({now_utc}, **0% ИИ — чистый ончейн Arbitrum One + Hyperliquid Info API**).  ",
        f"> Источники: Arbitrum USDC (`0xaf88..5831`) → Bridge2 (`0x2df1..3df7`) через `{report.rpc_url}` + `api.hyperliquid.xyz/info`.",
        "",
        "Навигация: [[00 🏠 Главная]] · [[01 📊 Статистика]] · [[🕵️ Форензика/2026-12-26 — Аудит инсайдеров (Шаг 3)]]",
        "",
        "## 1. Сводка живого скана",
        "",
        f"- Окно скана: последние **{report.hours:g}ч** · блоки Arbitrum One `{report.from_block:,}..{report.to_block:,}` (`{report.to_block - report.from_block:,}` блоков)",
        f"- Всего трансферов USDC → Bridge2: **{report.total_bridge2_logs}** от **{report.unique_bridge2_senders}** адресов на сумму **{fmt_usd(report.total_bridge2_usd)}**",
        f"- Порог отбора: `>= {fmt_usd(report.min_deposit_usd)}` · прямых депозиторов: **{report.qualifying_direct_senders}** · раскрыто через Relay Solver: **{report.relay_unwrapped_count}** · 1-hop форвардов: **{report.forward_unwrapped_count}** · всего проверено в HL: **{len(report.profiled_wallets)}**",
        (
            f"- Классификация: 🎯 **FRESH_INSIDER:** `{verdict_counts['FRESH_INSIDER']}` · "
            f"💤 **DORMANT_INSIDER:** `{verdict_counts['DORMANT_INSIDER']}` · "
            f"💣 **ARMED_FRESH:** `{verdict_counts['ARMED_FRESH']}` · "
            f"🤖 **ROUTINE_OR_MM:** `{verdict_counts['ROUTINE_OR_MM']}` · "
            f"👤 **ACTIVE_TRADER:** `{verdict_counts['ACTIVE_TRADER']}` · "
            f"🌉 **BRIDGE_SOLVER:** `{verdict_counts['BRIDGE_SOLVER']}`"
        ),
        "",
    ]

    for note in report.notes:
        lines.append(f"> [!NOTE] {note}")
    if report.notes:
        lines.append("")

    # Section 2: Coordinated Coin / Altcoin Clusters
    lines.append("## 2. 🚨 Координированные кластеры (2+ fresh/dormant на одну монету и сторону)")
    lines.append("")
    if not report.clusters:
        lines.append("_В текущем окне координированных кластеров (2+ fresh/dormant депозиторов в одном направлении на одной монете) не обнаружено._")
        lines.append("")
    else:
        lines.append("| Важность | Монета | Сторона | Тип | Кошельков | Суммарный Notional | Суммарный Депозит | OI монеты | Доля от OI | Участники |")
        lines.append("|---|---|---|---|---:|---:|---:|---:|---:|---|")
        for c in report.clusters:
            sev_icon = "🔴" if c.severity == "CRITICAL" else ("🟠" if c.severity == "HIGH" else "🟡")
            ctype = "ALT" if c.is_altcoin else "MAJOR"
            oi_pct_txt = f"{c.oi_impact_pct:.3f}%" if c.oi_impact_pct is not None else "—"
            members_txt = ", ".join(f"[`{short_addr(w)}`]({hl_explorer_url(w)})" for w in c.wallets)
            lines.append(
                f"| {sev_icon} `{c.severity}` | **{c.coin}** | `{c.direction}` | `{ctype}` | {c.wallet_count} | "
                f"{fmt_usd(c.total_notional_usd)} | {fmt_usd(c.total_deposit_usd)} | {fmt_usd(c.coin_oi_usd)} | "
                f"`{oi_pct_txt}` | {members_txt} |"
            )
        lines.append("")

    # Section 3: Fresh & Dormant Insiders
    lines.append("## 3. 🎯 Fresh & Dormant Insiders (Концентрированные направленные ставки)")
    lines.append("")
    if not insiders:
        lines.append("_В этом окне не найдено fresh/dormant кошельков с активной концентрированной позицией >= $25K._")
        lines.append("")
    else:
        lines.append("| Вердикт | Кошелёк | Маршрут | Депозит | Возраст / Тишина | Fills (14d/всего) | Позиция | Notional | Конц. | % от OI | uPnL | Liq |")
        lines.append("|---|---|---|---:|---|---:|---|---:|---:|---:|---:|---:|")
        for w in insiders:
            v_icon = "🎯" if w.verdict == "FRESH_INSIDER" else "💤"
            top_p = w.positions[0] if w.positions else None
            pos_txt = (
                f"**{top_p.direction} {top_p.coin}** {top_p.leverage:.0f}x"
                if top_p and top_p.leverage > 0
                else (f"**{w.top_direction} {w.top_coin}**" if w.top_coin else "—")
            )
            age_col = (
                f"тишина {w.prior_dormancy_days:.1f}d (age {fmt_age_hours(w.account_age_hours)})"
                if w.verdict == "DORMANT_INSIDER"
                else f"age {fmt_age_hours(w.account_age_hours)}"
            )
            fills_col = f"{w.recent_fills_14d}/{'2000+' if w.fills_capped else w.total_fills}"
            oi_col = f"{w.top_oi_impact_pct:.3f}%" if w.top_oi_impact_pct is not None else "—"
            pnl_col = fmt_signed_usd(top_p.unrealized_pnl) if top_p else "—"
            liq_col = fmt_price(top_p.liquidation_px) if top_p else "—"
            src_col = w.source if not w.via_wallet else f"{w.source} ({short_addr(w.via_wallet)})"
            lines.append(
                f"| {v_icon} `{w.verdict}` | [`{short_addr(w.wallet)}`]({hl_explorer_url(w.wallet)}) ([Arb]({arbiscan_addr_url(w.wallet)})) | "
                f"`{src_col}` | {fmt_usd(w.deposit_usd)} | {age_col} | {fills_col} | {pos_txt} | "
                f"{fmt_usd(w.top_notional_usd)} | {w.top_coin_notional_pct:.0f}% | `{oi_col}` | {pnl_col} | {liq_col} |"
            )
        lines.append("")

    # Section 4: Armed Fresh Watchlist
    lines.append("## 4. 💣 Armed Fresh Watchlist (Свежие/проснувшиеся депозиты ≥ $50K на паузе)")
    lines.append("")
    if not armed:
        lines.append("_Свежих/проснувшихся депозитов >= $50K, лежащих в свободном USDC-марже без открытой ставки, в этом окне нет._")
        lines.append("")
    else:
        lines.append("| Кошелёк | Маршрут | Депозит | Свободный USDC | Equity | Возраст / Тишина | Fills | Примечание |")
        lines.append("|---|---|---:|---:|---:|---|---:|---|")
        for w in armed:
            age_col = (
                f"тишина {w.prior_dormancy_days:.1f}d"
                if w.is_dormant_reawakened
                else f"age {fmt_age_hours(w.account_age_hours)}"
            )
            src_col = w.source if not w.via_wallet else f"{w.source} ({short_addr(w.via_wallet)})"
            reason_txt = "; ".join(w.reasons)
            lines.append(
                f"| [`{short_addr(w.wallet)}`]({hl_explorer_url(w.wallet)}) | `{src_col}` | {fmt_usd(w.deposit_usd)} | "
                f"**{fmt_usd(w.idle_usdc)}** | {fmt_usd(w.account_value_usd)} | {age_col} | {w.total_fills} | {reason_txt} |"
            )
        lines.append("")

    # Section 5: Unwrapped Relay & 1-Hop Forward Routes
    if report.forward_routes:
        lines.append("## 5. 🔀 Раскрытые Relay- и 1-Hop маршруты внутри Hyperliquid")
        lines.append("")
        lines.append("| Тип | Отправитель (Arbitrum Bridge2) | Получатель (HL) | Сумма USDC | Тишина отправителя |")
        lines.append("|---|---|---|---:|---:|")
        for rt in sorted(report.forward_routes, key=lambda x: -x.amount_usd)[:25]:
            dorm = f"{rt.sender_dormancy_days:.1f}d" if rt.sender_dormancy_days > 0 else "—"
            lines.append(
                f"| `{rt.kind}` | [`{short_addr(rt.sender)}`]({hl_explorer_url(rt.sender)}) | "
                f"[`{short_addr(rt.destination)}`]({hl_explorer_url(rt.destination)}) | {fmt_usd(rt.amount_usd)} | {dorm} |"
            )
        lines.append("")

    # Section 6: Filtered Routine / MM / Active Traders (Audit Trail)
    sec_num = 6 if report.forward_routes else 5
    lines.append(f"## {sec_num}. 📊 Прочие проверенные крупные депозиторы (отсеянный шум / MM / активные)")
    lines.append("")
    if not others:
        lines.append("_Прочих депозиторов нет._")
        lines.append("")
    else:
        lines.append("| Вердикт | Кошелёк | Маршрут | Депозит | Equity | Топ-позиция | Notional | Fills (14d/всего) | Причина отсева |")
        lines.append("|---|---|---|---:|---:|---|---:|---:|---|")
        for w in others:
            v_icon = "🤖" if w.verdict == "ROUTINE_OR_MM" else ("🌉" if w.verdict == "BRIDGE_SOLVER" else "👤")
            top_txt = f"{w.top_direction} {w.top_coin}" if w.top_coin else "—"
            fills_col = f"{w.recent_fills_14d}/{'2000+' if w.fills_capped else w.total_fills}"
            reason_txt = "; ".join(w.reasons[:2]) if w.reasons else "—"
            lines.append(
                f"| {v_icon} `{w.verdict}` | [`{short_addr(w.wallet)}`]({hl_explorer_url(w.wallet)}) | `{w.source}` | "
                f"{fmt_usd(w.deposit_usd)} | {fmt_usd(max(w.account_value_usd, w.spot_usdc))} | {top_txt} | "
                f"{fmt_usd(w.top_notional_usd)} | {fills_col} | {reason_txt} |"
            )
        lines.append("")

    return "\n".join(lines)


def write_obsidian_report(report: ScanReport, vault_path: Path = DEFAULT_VAULT) -> Path:
    date_str = datetime.fromtimestamp(report.scanned_at_ts, tz=timezone.utc).strftime("%Y-%m-%d")
    out_dir = vault_path / DEFAULT_OBSIDIAN_SUBDIR
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{date_str} — Hyperliquid Инсайдеры (Шаг 2).md"
    out_path.write_text(render_obsidian_report(report), encoding="utf-8")
    return out_path


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Hyperliquid Fresh-Deposit & Dormant Event Insiders Forensics (Step 2)"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    s_live = sub.add_parser("scan-live", help="Run live Arbitrum Bridge2 -> Hyperliquid scan")
    s_live.add_argument("--hours", type=float, default=8.0, help="Lookback window in hours (default: 8)")
    s_live.add_argument(
        "--min-deposit",
        type=float,
        default=15_000.0,
        help="Minimum aggregated USDC deposit per wallet (default: 15000)",
    )
    s_live.add_argument(
        "--max-wallets",
        type=int,
        default=50,
        help="Maximum unique depositors to profile via Hyperliquid Info API (default: 50)",
    )
    s_live.add_argument(
        "--write-obsidian",
        action="store_true",
        help="Write Markdown report into ~/Documents/HEX-Oracle-Brain/🕵️ Форензика/",
    )
    s_live.add_argument("--vault", type=str, default=str(DEFAULT_VAULT), help="Obsidian vault path")
    s_live.add_argument("--json", action="store_true", help="Print full JSON report to stdout")
    s_live.add_argument("--quiet", action="store_true", help="Suppress progress logs on stderr")
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.cmd == "scan-live":
        report = run_live_scan(
            hours=args.hours,
            min_deposit_usd=args.min_deposit,
            max_wallets=args.max_wallets,
            verbose=not args.quiet,
        )
        out_path: Path | None = None
        if args.write_obsidian:
            out_path = write_obsidian_report(report, vault_path=Path(args.vault))

        if args.json:
            print(json.dumps(asdict(report), indent=2, default=str))
        else:
            insiders = [w for w in report.profiled_wallets if w.verdict in ("FRESH_INSIDER", "DORMANT_INSIDER")]
            armed = [w for w in report.profiled_wallets if w.verdict == "ARMED_FRESH"]
            print(
                f"Hyperliquid Step-2 Scan ({report.hours:g}h, blocks {report.from_block}..{report.to_block}): "
                f"{report.total_bridge2_logs} Bridge2 logs ({fmt_usd(report.total_bridge2_usd)}), "
                f"{len(report.profiled_wallets)} profiled -> "
                f"FRESH/DORMANT={len(insiders)}, ARMED={len(armed)}, CLUSTERS={len(report.clusters)}"
            )
            for c in report.clusters:
                oi_txt = f"{c.oi_impact_pct:.3f}% OI" if c.oi_impact_pct is not None else "OI n/a"
                print(
                    f"  [CLUSTER {c.severity}] {c.coin} {c.direction}: {c.wallet_count} wallets, "
                    f"notional={fmt_usd(c.total_notional_usd)} ({oi_txt})"
                )
            for w in insiders:
                oi_txt = f"{w.top_oi_impact_pct:.3f}% OI" if w.top_oi_impact_pct is not None else "OI n/a"
                print(
                    f"  [{w.verdict}] {w.wallet} ({w.source}) dep={fmt_usd(w.deposit_usd)} -> "
                    f"{w.top_direction} {w.top_coin} {fmt_usd(w.top_notional_usd)} "
                    f"({w.top_coin_notional_pct:.0f}%, {oi_txt}, age={fmt_age_hours(w.account_age_hours)}, "
                    f"gap={w.prior_dormancy_days:.1f}d, fills={w.recent_fills_14d}/{w.total_fills})"
                )
            for w in armed:
                print(
                    f"  [ARMED_FRESH] {w.wallet} ({w.source}) dep={fmt_usd(w.deposit_usd)} "
                    f"idle={fmt_usd(w.idle_usdc)} age={fmt_age_hours(w.account_age_hours)} gap={w.prior_dormancy_days:.1f}d"
                )
            if out_path is not None:
                print(f"Obsidian report written: {out_path}")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
