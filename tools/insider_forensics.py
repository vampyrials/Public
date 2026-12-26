#!/usr/bin/env python3
"""Standalone Step-3 On-Chain Insider Precision & CEX-Cluster Forensics CLI.

Read-only research & audit engine for Solana, Base, BSC, and Ethereum.
Zero edits to live bot state, zero Telegram messages, zero secret output.

Usage:
  ./.venv/bin/python tools/insider_forensics.py audit-wallets --max-wallets 40
  ./.venv/bin/python tools/insider_forensics.py scan-token --chain solana --ca <CA>
  ./.venv/bin/python tools/insider_forensics.py scan-runners --max-runners 6
  ./.venv/bin/python tools/insider_forensics.py full-audit --write-obsidian
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import statistics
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

DEFAULT_VAULT = Path.home() / "Documents" / "HEX-Oracle-Brain"
DEFAULT_CACHE_DIR = Path.home() / ".cache" / "hex_insider_forensics"

# ---------------------------------------------------------------------------
# Verified Entity & Program Registries (zero unverified addresses)
# ---------------------------------------------------------------------------

SYSTEM_PROGRAM = "11111111111111111111111111111111"
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
SPL_TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

SOLANA_BURN_ADDRESSES: set[str] = {
    "1nc1nerator11111111111111111111111111111111",
    "1111111111111111111111111111111111111111111",
    SYSTEM_PROGRAM,
}

# Verified in solana_explorer.py (lines 45-70)
SOLANA_AMM_AND_PROGRAMS: set[str] = {
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
    "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg",
    "Ce6TQqeHC9p8KetsN6JsjHK7UTZk7nasjjnr7XxXp9F1",
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
    "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",
    "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",
    "GpMZbSM2GgvTKHJirzeGfMFoaZ8UR2X7F4v8vHTvxFbL",
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",
    "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj",
    "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",
    "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG",
    "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN",
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",
    "6m2CDdhRgxpH4WjvdzxAYbGxwdGUz5MziiL5jek2kBma",
    "DF1ow4tspfHX9JwWJsAb9epbkA8hmpSEAtxXy1V27QBH",
    "MoonCVVNZFSYkqNXP6bxHLPL6QQJiMagDL3qcqUQTrG",
    "boop8hVGQGqehUK2iVEMEnMrL5RbjywRzHKBmBE7ry4",
}

# Verified in solana_explorer.py (lines 72-86)
SOLANA_CEX_LABELS: dict[str, str] = {
    "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9": "Binance 2",
    "2ojv9BAiHUrvsm9gxDe7fJSzbNZSJcxZvf8dqmWGHG8S": "Binance 3",
    "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM": "Binance",
    "H8sMJSCQxfKiFTCfDR3DUMLPwcRbM61LGFJ8N4dK3WjS": "Coinbase 1",
    "2AQdpHJ2JpcEgPiATUXjQxA8QmafFegfQwSLWSprPicm": "Coinbase 2",
    "GJRs4FwHtemZ5ZE9x3FNvJ8TMwitKTh21yxdRPqn7npE": "Coinbase Hot",
    "5VCwKtCXgCJ6kit5FybXjvriW3xELsFDhYrPSqtJNmcD": "OKX",
    "AC5RDfQFmDS1deWZos921JfqscXdByf8BKHs5ACWjtW2": "Bybit",
    "FWznbcNXWQuHTawe9RxvQ2LdCENssh12dsznf4RiouN5": "Kraken",
    "BmFdpraQhkiDQE6SnfG5omcA1VwzqfXrwtNYBwWTymy6": "KuCoin",
    "u6PJ8DtQuPFnfmwHbGFULQ4u4EgjDiyYKjVEsynXq2w": "Gate.io",
    "ASTyfSima4LLAdDgoFGkgqoKowG1LZFDr9fAQrg7iaJZ": "MEXC",
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4": "Jupiter",
}

# Verified EVM routers / infrastructure from launch_check_pkg
EVM_IGNORE_ADDRS: set[str] = {
    "0x0000000000000000000000000000000000000000",
    "0x000000000000000000000000000000000000dead",
    "0x7a250d5630b4cf539739df2c5dacb4c659f2488d",  # UniV2 ETH
    "0x4752ba5dbc23f44d87826276bf6fd6b1c372ad24",  # UniV2 Base
    "0x10ed43c718714eb63d5aa57b78b54704e256024e",  # PancakeV2 BSC
    "0x3fc91a3afd70395cd496c647d5a6cc9d4b2b7fad",  # Uni Universal Router ETH
    "0x66a9893cc07d91d95644aedd05d03f95e1dba8af",  # Uni Universal Router v2 ETH
    "0x3fc91a3afd70395cd496c647d5a6cc9d4b2b7fad",
    "0x6ff5693b99212da76ad316178a184ab56d299b43",  # Uni Universal Router Base
    "0xd9c500dff816a1da21a48a732d3498bf09dc9aeb",  # Pancake Universal BSC
}

EVM_RPC_URLS: dict[str, str] = {
    "ethereum": "https://ethereum-rpc.publicnode.com",
    "base": "https://base-rpc.publicnode.com",
    "bsc": "https://bsc-rpc.publicnode.com",
}

GECKO_NET_MAP: dict[str, str] = {
    "solana": "solana",
    "base": "base",
    "bsc": "bsc",
    "ethereum": "eth",
}

SOL_PUBLIC_RPCS: list[str] = [
    "https://api.mainnet-beta.solana.com",
    "https://solana-rpc.publicnode.com",
]

# Precision & clustering thresholds
SOL_EXCHANGE_SPAN_S = 86_400
EVM_BUSY_NONCE = 1_000
EVM_EXCHANGE_NONCE = 20_000
CEX_CLUSTER_WINDOW_S = 900       # 15 min same-CEX withdrawal window
MULTI_CEX_WAVE_WINDOW_S = 600    # 10 min multi-CEX synchronized wave
CEX_AMOUNT_MAX_RATIO = 1.35      # within ~+-15-18% of median


# ---------------------------------------------------------------------------
# Data Models
# ---------------------------------------------------------------------------


@dataclass
class WalletProfile:
    wallet: str
    chain: str
    tx_count: int | None = None
    tx_capped: bool = False
    tx_24h: int = 0
    tx_7d: int = 0
    tx_per_day: float | None = None
    first_seen_ts: int | None = None
    last_seen_ts: int | None = None
    age_days: float | None = None
    open_mints: int | None = None
    nonzero_mints: int | None = None
    is_contract: bool = False
    funder: str = ""
    funder_label: str = ""
    funder_kind: str = "unknown"  # cex | busy_eoa | private | program | unknown
    funding_ts: int | None = None
    funding_native: float | None = None
    funder_status: str = "unchecked"  # ok | history_gt_1000_needs_helius | needs_archive_rpc | not_found | rpc_error
    rpc_error: str = ""


@dataclass
class WalletAuditResult:
    wallet: str
    chain: str
    source: str
    d1_status: str
    verdict: str  # HIGH_PRECISION | WATCH | SPRAY_BOT | TOXIC | LEGACY_NOISE | UNVERIFIED
    reasons: list[str] = field(default_factory=list)
    real_wins: list[str] = field(default_factory=list)
    legacy_4x_wins: int = 0
    ledger_calls: int = 0
    ledger_wins_2x: int = 0
    ledger_alive: int = 0
    ledger_rugs: int = 0
    profile: WalletProfile | None = None


@dataclass
class BuyerRecord:
    wallet: str
    chain: str
    source: str  # top_holder | pool_trade | both
    supply_pct: float = 0.0
    buy_usd: float = 0.0
    buy_ts: int | None = None
    tx_hash: str = ""
    profile: WalletProfile | None = None
    verdict: str = "UNVERIFIED"


@dataclass
class TokenScanResult:
    chain: str
    ca: str
    symbol: str
    pair_address: str = ""
    launch_ts: int | None = None
    cur_mcap: float = 0.0
    liq_usd: float = 0.0
    buyers: list[BuyerRecord] = field(default_factory=list)
    private_clusters: list[dict[str, Any]] = field(default_factory=list)
    cex_clusters: list[dict[str, Any]] = field(default_factory=list)
    multi_cex_waves: list[dict[str, Any]] = field(default_factory=list)
    spray_bots_filtered: int = 0
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers & Pure Utilities
# ---------------------------------------------------------------------------


def load_dotenv_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.exists():
        return out
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def get_env_var(name: str, dotenv: dict[str, str]) -> str:
    return (os.getenv(name) or dotenv.get(name) or "").strip()


def short_addr(addr: str) -> str:
    a = str(addr or "").strip()
    if len(a) <= 12:
        return a
    return f"{a[:6]}..{a[-4:]}"


def explorer_wallet_url(chain: str, addr: str) -> str:
    ch = chain.lower()
    if ch == "solana":
        return f"https://solscan.io/account/{addr}"
    if ch == "base":
        return f"https://basescan.org/address/{addr}"
    if ch == "bsc":
        return f"https://bscscan.com/address/{addr}"
    return f"https://etherscan.io/address/{addr}"


def gmgn_wallet_url(chain: str, addr: str) -> str:
    ch_map = {"solana": "sol", "base": "base", "bsc": "bsc", "ethereum": "eth"}
    slug = ch_map.get(chain.lower(), "sol")
    return f"https://gmgn.ai/{slug}/address/{addr}"


def gmgn_token_url(chain: str, ca: str) -> str:
    ch_map = {"solana": "sol", "base": "base", "bsc": "bsc", "ethereum": "eth"}
    slug = ch_map.get(chain.lower(), "sol")
    return f"https://gmgn.ai/{slug}/token/{ca}"


def fmt_usd(val: float | None) -> str:
    if val is None or val <= 0:
        return "—"
    if val >= 1_000_000:
        return f"${val / 1_000_000:.2f}M"
    if val >= 1_000:
        return f"${val / 1_000:.1f}K"
    return f"${val:.0f}"


def fmt_dt_short(sec: float | None) -> str:
    if sec is None:
        return "—"
    s = int(round(sec))
    sign = "-" if s < 0 else ""
    s = abs(s)
    if s < 60:
        return f"{sign}{s}s"
    if s < 3600:
        return f"{sign}{s // 60}m"
    if s < 86400:
        return f"{sign}{s / 3600:.1f}h"
    return f"{sign}{s / 86400:.1f}d"


def is_legacy_4x_stamp(win: dict[str, Any]) -> bool:
    """Detect pre-v3 hardcoded $50K / x4.00 stamps in D1 runner_wins."""
    if not isinstance(win, dict):
        return True
    try:
        mult = float(win.get("mult") or win.get("peak_mult") or 0.0)
    except (TypeError, ValueError):
        mult = 0.0
    try:
        entry = float(win.get("entry_mc") or win.get("entry_mcap") or 0.0)
    except (TypeError, ValueError):
        entry = 0.0
    if abs(mult - 4.0) < 0.015 and (entry <= 0.0 or abs(entry - 50_000.0) <= 500.0):
        return True
    return False


class UnionFind:
    def __init__(self) -> None:
        self.parent: dict[str, str] = {}

    def find(self, x: str) -> str:
        if x not in self.parent:
            self.parent[x] = x
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a: str, b: str) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            if ra < rb:
                self.parent[rb] = ra
            else:
                self.parent[ra] = rb


class DiskCache:
    def __init__(self, root: Path = DEFAULT_CACHE_DIR, ttl_sec: int = 21_600) -> None:
        self.root = root
        self.ttl_sec = ttl_sec
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, key: str) -> Path:
        h = hashlib.sha256(key.encode("utf-8")).hexdigest()[:24]
        return self.root / f"{h}.json"

    def get(self, key: str) -> Any | None:
        p = self._path(key)
        if not p.exists():
            return None
        try:
            if time.time() - p.stat().st_mtime > self.ttl_sec:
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
# Pure Transaction Parsing & Forensic Classification (100% Unit-Tested)
# ---------------------------------------------------------------------------


def parse_solana_early_buyers_from_txs(
    txs: list[dict[str, Any]],
    mint: str,
    *,
    max_buyers: int = 20,
) -> list[dict[str, Any]]:
    """Extract earliest human token buyers from Helius asc transactions on a mint.

    Finds non-AMM/non-burn owners whose token balance for `mint` increased in early txs,
    recording exact earliest `buy_ts`, `tx_hash`, and raw token delta.
    """
    seen: dict[str, dict[str, Any]] = {}
    for tx in txs or []:
        if not isinstance(tx, dict):
            continue
        meta = tx.get("meta") or {}
        if meta.get("err") is not None:
            continue
        ts_raw = tx.get("blockTime")
        bts = int(ts_raw) if isinstance(ts_raw, (int, float)) and ts_raw > 0 else None
        body = tx.get("transaction") or {}
        sigs = body.get("signatures") or []
        tx_hash = str(sigs[0]) if sigs else ""

        deltas: dict[str, float] = defaultdict(float)
        for sign, key in ((-1.0, "preTokenBalances"), (1.0, "postTokenBalances")):
            for bal in meta.get(key) or []:
                if not isinstance(bal, dict) or str(bal.get("mint") or "") != mint:
                    continue
                owner = str(bal.get("owner") or "")
                if not owner or owner in SOLANA_AMM_AND_PROGRAMS or owner in SOLANA_BURN_ADDRESSES:
                    continue
                ui = bal.get("uiTokenAmount") or {}
                try:
                    amt = float(ui.get("uiAmount") or 0.0)
                except (TypeError, ValueError):
                    amt = 0.0
                deltas[owner] += sign * amt

        for owner, delta in deltas.items():
            if delta <= 0:
                continue
            if owner not in seen:
                seen[owner] = {
                    "wallet": owner,
                    "buy_ts": bts,
                    "tx_hash": tx_hash,
                    "token_ui_delta": round(delta, 4),
                }
                if len(seen) >= max_buyers:
                    return list(seen.values())
    return list(seen.values())


def parse_solana_funding_from_tx(
    tx: dict[str, Any],
    target_wallet: str,
) -> tuple[str, float | None, int | None]:
    """Extract (funder_pubkey, amount_sol, block_time) from a jsonParsed Solana tx.

    Checks BOTH parsed system instructions (transfer / transferWithSeed / createAccount)
    and lamport balance deltas (fallback when wrapped/complex).
    """
    if not isinstance(tx, dict):
        return "", None, None
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return "", None, None
    ts_raw = tx.get("blockTime")
    block_time = int(ts_raw) if isinstance(ts_raw, (int, float)) and ts_raw > 0 else None
    body = tx.get("transaction") or {}
    msg = body.get("message") or {}

    # 1. Parsed system transfers into target_wallet
    all_ins: list[dict[str, Any]] = list(msg.get("instructions") or [])
    for inner in meta.get("innerInstructions") or []:
        if isinstance(inner, dict):
            all_ins.extend(inner.get("instructions") or [])

    best_src = ""
    best_lamports = 0
    for ins in all_ins:
        if not isinstance(ins, dict):
            continue
        if ins.get("program") != "system":
            continue
        parsed = ins.get("parsed")
        if not isinstance(parsed, dict):
            continue
        itype = str(parsed.get("type") or "")
        if itype not in ("transfer", "transferWithSeed", "createAccount", "createAccountWithSeed"):
            continue
        info = parsed.get("info") or {}
        dst = str(info.get("destination") or info.get("newAccount") or "")
        src = str(info.get("source") or "")
        try:
            lamports = int(info.get("lamports") or 0)
        except (TypeError, ValueError):
            lamports = 0
        if dst == target_wallet and src and src != target_wallet and lamports > best_lamports:
            if src not in SOLANA_AMM_AND_PROGRAMS and src not in SOLANA_BURN_ADDRESSES:
                best_src = src
                best_lamports = lamports

    if best_src and best_lamports >= 1_000_000:  # >= 0.001 SOL
        return best_src, round(best_lamports / 1e9, 4), block_time

    # 2. Fallback: largest SOL outflow sender via preBalances - postBalances
    raw_keys = msg.get("accountKeys") or []
    keys = [k.get("pubkey") if isinstance(k, dict) else str(k) for k in raw_keys]
    pre_b = meta.get("preBalances") or []
    post_b = meta.get("postBalances") or []
    if len(keys) == len(pre_b) == len(post_b) and target_wallet in keys:
        t_idx = keys.index(target_wallet)
        t_gain = int(post_b[t_idx]) - int(pre_b[t_idx])
        if t_gain >= 1_000_000:
            for idx, addr in enumerate(keys):
                if addr == target_wallet or addr in SOLANA_AMM_AND_PROGRAMS or addr in SOLANA_BURN_ADDRESSES:
                    continue
                drop = int(pre_b[idx]) - int(post_b[idx])
                if drop >= max(5_000_000, t_gain) and drop > best_lamports:
                    best_src = addr
                    best_lamports = drop
            if best_src:
                return best_src, round(t_gain / 1e9, 4), block_time

    return "", None, block_time


def classify_wallet_precision(
    profile: WalletProfile | None,
    *,
    d1_rec: dict[str, Any] | None = None,
    ledger_stats: dict[str, int] | None = None,
) -> tuple[str, list[str], list[str], int]:
    """Return (verdict, reasons, real_win_labels, legacy_4x_count)."""
    reasons: list[str] = []
    real_wins: list[str] = []
    legacy_4x = 0

    wins_list = (d1_rec or {}).get("runner_wins") or []
    if isinstance(wins_list, list):
        for w in wins_list:
            if not isinstance(w, dict):
                continue
            sym = str(w.get("symbol") or w.get("sym") or "?")
            try:
                mult = float(w.get("mult") or w.get("peak_mult") or 0.0)
            except (TypeError, ValueError):
                mult = 0.0
            try:
                peak_mc = float(w.get("peak_mc") or w.get("peak_mcap") or 0.0)
            except (TypeError, ValueError):
                peak_mc = 0.0
            if is_legacy_4x_stamp(w):
                legacy_4x += 1
            else:
                if mult >= 4.0 or peak_mc >= 250_000:
                    real_wins.append(f"{sym} x{mult:.1f}" if mult > 0 else sym)

    lstats = ledger_stats or {}
    calls = int(lstats.get("calls") or 0)
    wins_2x = int(lstats.get("wins_2x") or 0)
    alive = int(lstats.get("alive") or 0)
    rugs = int(lstats.get("rugs") or 0)
    fast_exits = int(lstats.get("fast_exits") or 0)

    # 1. Hard toxic / rugger check
    wr_2x = (wins_2x / calls * 100.0) if calls > 0 else 0.0
    if rugs >= 2 or fast_exits >= 2 or (calls >= 3 and alive == 0 and wr_2x < 35.0):
        reasons.append(f"ledger toxic: calls={calls}, rugs={rugs}, alive={alive}, fast_exits={fast_exits}")
        return "TOXIC", reasons, real_wins, legacy_4x

    if profile is None or (profile.tx_count is None and profile.rpc_error):
        reasons.append(profile.rpc_error if profile else "no_profile")
        return "UNVERIFIED", reasons, real_wins, legacy_4x

    if profile.is_contract:
        reasons.append("smart_contract_or_program")
        return "SPRAY_BOT", reasons, real_wins, legacy_4x

    # 2. Spray-bot detection (volume / cadence / mint sprawl)
    is_spray = False
    if profile.tx_per_day is not None and profile.tx_per_day >= 30.0:
        is_spray = True
        reasons.append(f"high cadence {profile.tx_per_day:.1f} tx/day")
    if profile.tx_capped and profile.age_days is not None and profile.age_days < 14.0:
        is_spray = True
        reasons.append(f"1000+ tx in {profile.age_days:.1f}d")
    if profile.chain != "solana" and (profile.tx_count or 0) >= EVM_BUSY_NONCE:
        is_spray = True
        reasons.append(f"EVM nonce {profile.tx_count} >= {EVM_BUSY_NONCE}")
    if profile.open_mints is not None and profile.open_mints >= 60:
        is_spray = True
        reasons.append(f"mint sprawl ({profile.open_mints} token accounts)")
    if profile.tx_24h >= 40:
        is_spray = True
        reasons.append(f"burst {profile.tx_24h} tx/24h")

    if is_spray:
        return "SPRAY_BOT", reasons, real_wins, legacy_4x

    # 3. Selective cadence check
    low_cadence = (
        (profile.tx_per_day is not None and profile.tx_per_day <= 12.0)
        or (profile.chain != "solana" and profile.tx_count is not None and profile.tx_count <= 250)
    )
    fresh_focused = (
        profile.age_days is not None
        and profile.age_days <= 14.0
        and (profile.tx_count or 0) <= 80
        and (profile.open_mints is None or profile.open_mints <= 15)
    )

    # 4. High-precision insider verdict
    if len(real_wins) >= 2 and low_cadence and rugs == 0:
        reasons.append(f"{len(real_wins)} verified runners + low cadence")
        return "HIGH_PRECISION", reasons, real_wins, legacy_4x

    if len(real_wins) >= 1 and fresh_focused and rugs == 0:
        reasons.append(f"fresh focused ({profile.age_days:.1f}d, {profile.tx_count} tx) + verified runner")
        return "HIGH_PRECISION", reasons, real_wins, legacy_4x

    if calls >= 2 and alive >= 1 and rugs == 0 and wr_2x >= 50.0 and low_cadence:
        reasons.append(f"clean ledger {wins_2x}/{calls} 2x+, {alive} alive, low cadence")
        return "HIGH_PRECISION", reasons, real_wins, legacy_4x

    # 5. Pure legacy / unbacked noise (when auditing D1 database)
    if d1_rec is not None and len(real_wins) == 0 and calls == 0:
        if legacy_4x > 0:
            reasons.append(f"only legacy x4.00 stamps ({legacy_4x}), 0 real runners")
        else:
            reasons.append("0 verified runners in D1")
        if fresh_focused and profile.funder:
            reasons.append("fresh wallet w/ donor — keep on watchlist only")
            return "WATCH", reasons, real_wins, legacy_4x
        return "LEGACY_NOISE", reasons, real_wins, legacy_4x

    # 6. Watchlist candidate (selective wallet with partial proof or fresh runner buyer)
    if low_cadence or fresh_focused:
        if len(real_wins) >= 1:
            reasons.append(f"1 verified runner ({real_wins[0]}), selective cadence")
        elif fresh_focused:
            reasons.append(f"fresh selective ({profile.age_days:.1f}d, {profile.tx_count} tx)")
        else:
            txd = f"{profile.tx_per_day:.1f} tx/d" if profile.tx_per_day is not None else f"tx={profile.tx_count}"
            reasons.append(f"selective ({txd})")
        return "WATCH", reasons, real_wins, legacy_4x

    reasons.append("moderate activity, insufficient precision proof")
    return "WATCH", reasons, real_wins, legacy_4x


def detect_insider_clusters(
    buyers: list[BuyerRecord],
    *,
    launch_ts: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]], int]:
    """Detect Private Funder Clusters, Same-CEX Withdrawal Clusters, and Multi-CEX Waves.

    Spray bots are excluded BEFORE clustering so bot swarms cannot fabricate clusters.
    """
    spray_filtered = 0
    eligible: list[BuyerRecord] = []
    for b in buyers:
        if b.verdict == "SPRAY_BOT":
            spray_filtered += 1
            continue
        eligible.append(b)

    # 1. Deterministic Private Funder Clusters (UnionFind)
    by_private_funder: dict[str, list[BuyerRecord]] = defaultdict(list)
    for b in eligible:
        p = b.profile
        if p and p.funder and p.funder_kind == "private":
            by_private_funder[p.funder].append(b)

    uf = UnionFind()
    for members in by_private_funder.values():
        if len(members) >= 2:
            lead = members[0].wallet
            for m in members[1:]:
                uf.union(lead, m.wallet)

    priv_groups: dict[str, list[BuyerRecord]] = defaultdict(list)
    wallet_to_buyer = {b.wallet: b for b in eligible}
    for funder, members in by_private_funder.items():
        if len(members) >= 2:
            root = uf.find(members[0].wallet)
            for m in members:
                if m not in priv_groups[root]:
                    priv_groups[root].append(m)

    private_clusters: list[dict[str, Any]] = []
    for members in priv_groups.values():
        funders = sorted({m.profile.funder for m in members if m.profile and m.profile.funder})
        total_pct = round(sum(m.supply_pct for m in members), 2)
        total_usd = round(sum(m.buy_usd for m in members), 1)
        private_clusters.append(
            {
                "type": "private_funder",
                "funders": funders,
                "wallets": [m.wallet for m in members],
                "count": len(members),
                "total_supply_pct": total_pct,
                "total_buy_usd": total_usd,
            }
        )
    private_clusters.sort(key=lambda x: (-x["count"], -x["total_supply_pct"], -x["total_buy_usd"]))

    # 2. Same-CEX Withdrawal Clusters (time window + amount similarity + funding->buy latency)
    by_cex_funder: dict[str, list[BuyerRecord]] = defaultdict(list)
    all_cex_events: list[BuyerRecord] = []
    for b in eligible:
        p = b.profile
        if not p or not p.funder or p.funding_ts is None:
            continue
        if p.funder_kind in ("cex", "busy_eoa"):
            # Only cluster non-ancient / reasonably selective wallets (<=300 tx or age <=30d)
            if (p.tx_count or 0) <= 350 or (p.age_days is not None and p.age_days <= 30.0):
                by_cex_funder[p.funder].append(b)
                all_cex_events.append(b)

    cex_clusters: list[dict[str, Any]] = []
    for funder, members in by_cex_funder.items():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=lambda x: int(x.profile.funding_ts or 0))
        i = 0
        while i < len(ordered):
            t0 = int(ordered[i].profile.funding_ts or 0)
            j = i + 1
            while j < len(ordered) and int(ordered[j].profile.funding_ts or 0) - t0 <= CEX_CLUSTER_WINDOW_S:
                j += 1
            window = ordered[i:j]
            uniq = {w.wallet: w for w in window}
            if len(uniq) >= 2:
                wlist = list(uniq.values())
                amounts = [float(w.profile.funding_native) for w in wlist if w.profile and w.profile.funding_native and w.profile.funding_native > 0]
                amt_match = False
                amt_ratio = None
                if len(amounts) >= 2:
                    lo, hi = min(amounts), max(amounts)
                    amt_ratio = round(hi / lo, 2) if lo > 0 else None
                    amt_match = amt_ratio is not None and amt_ratio <= CEX_AMOUNT_MAX_RATIO
                ts_vals = [int(w.profile.funding_ts or 0) for w in wlist if w.profile]
                span_s = max(ts_vals) - min(ts_vals)
                phase = "UNKNOWN"
                if launch_ts is not None:
                    phase = "PRE-LAUNCH" if max(ts_vals) <= launch_ts else "POST-LAUNCH"
                latencies = [
                    int(w.buy_ts) - int(w.profile.funding_ts)
                    for w in wlist
                    if w.buy_ts and w.profile and w.profile.funding_ts and w.buy_ts >= w.profile.funding_ts
                ]
                med_lat = int(statistics.median(latencies)) if latencies else None
                label = wlist[0].profile.funder_label or short_addr(funder)
                confidence = "HIGH" if (amt_match and span_s <= 300) else ("MEDIUM" if (amt_match or len(wlist) >= 3) else "LOW")
                cex_clusters.append(
                    {
                        "type": "same_cex_withdrawal",
                        "funder": funder,
                        "funder_label": label,
                        "wallets": [w.wallet for w in wlist],
                        "count": len(wlist),
                        "window_sec": span_s,
                        "amounts_native": [round(a, 3) for a in amounts],
                        "amount_ratio": amt_ratio,
                        "amount_similar": amt_match,
                        "phase": phase,
                        "median_fund_to_buy_sec": med_lat,
                        "confidence": confidence,
                        "total_supply_pct": round(sum(w.supply_pct for w in wlist), 2),
                        "total_buy_usd": round(sum(w.buy_usd for w in wlist), 1),
                    }
                )
                i = j
            else:
                i += 1

    cex_clusters.sort(key=lambda x: (0 if x["confidence"] == "HIGH" else 1, -x["count"], x["window_sec"]))

    # 3. Multi-CEX Synchronized Funding Waves (>=3 wallets from >=2 distinct CEXs within 10m)
    multi_cex_waves: list[dict[str, Any]] = []
    ordered_all = sorted(all_cex_events, key=lambda x: int(x.profile.funding_ts or 0))
    i = 0
    while i < len(ordered_all):
        t0 = int(ordered_all[i].profile.funding_ts or 0)
        j = i + 1
        while j < len(ordered_all) and int(ordered_all[j].profile.funding_ts or 0) - t0 <= MULTI_CEX_WAVE_WINDOW_S:
            j += 1
        window = ordered_all[i:j]
        uniq = {w.wallet: w for w in window}
        funders_in_win = {w.profile.funder for w in uniq.values() if w.profile and w.profile.funder}
        if len(uniq) >= 3 and len(funders_in_win) >= 2:
            wlist = list(uniq.values())
            ts_vals = [int(w.profile.funding_ts or 0) for w in wlist if w.profile]
            phase = "UNKNOWN"
            if launch_ts is not None:
                phase = "PRE-LAUNCH" if max(ts_vals) <= launch_ts else "POST-LAUNCH"
            labels = sorted({w.profile.funder_label or short_addr(w.profile.funder) for w in wlist if w.profile})
            multi_cex_waves.append(
                {
                    "type": "multi_cex_wave",
                    "funder_labels": labels,
                    "wallets": [w.wallet for w in wlist],
                    "count": len(wlist),
                    "distinct_funders": len(funders_in_win),
                    "window_sec": max(ts_vals) - min(ts_vals),
                    "phase": phase,
                    "total_supply_pct": round(sum(w.supply_pct for w in wlist), 2),
                }
            )
            i = j
        else:
            i += 1

    return private_clusters, cex_clusters, multi_cex_waves, spray_filtered


# ---------------------------------------------------------------------------
# Live Network Clients (Solana + EVM + Market Data)
# ---------------------------------------------------------------------------


class SolanaForensicsClient:
    def __init__(self, http: httpx.Client, cache: DiskCache, helius_api_key: str = "", custom_rpc: str = "") -> None:
        self.http = http
        self.cache = cache
        self.helius_api_key = helius_api_key.strip()
        self.has_helius = bool(self.helius_api_key)
        if custom_rpc:
            self.endpoints = [custom_rpc]
        elif self.has_helius:
            self.endpoints = [f"https://mainnet.helius-rpc.com/?api-key={self.helius_api_key}"]
        else:
            self.endpoints = list(SOL_PUBLIC_RPCS)
        self._ep_idx = 0
        self._last_call = 0.0
        self._min_gap = 0.14 if self.has_helius else 0.45
        self._funder_kind_cache: dict[str, tuple[str, str]] = {}

    def _pace(self) -> None:
        now = time.monotonic()
        wait = self._min_gap - (now - self._last_call)
        if wait > 0:
            time.sleep(wait)
        self._last_call = time.monotonic()

    def rpc(self, method: str, params: Any, *, cache_key: str | None = None) -> Any:
        if cache_key:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return cached
        payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        last_err = ""
        for attempt in range(4):
            url = self.endpoints[self._ep_idx % len(self.endpoints)]
            self._pace()
            try:
                r = self.http.post(url, json=payload, timeout=15.0)
                if r.status_code == 429:
                    self._ep_idx += 1
                    time.sleep(0.8 * (attempt + 1))
                    last_err = "HTTP 429 rate limit"
                    continue
                if r.status_code >= 500:
                    self._ep_idx += 1
                    time.sleep(0.6 * (attempt + 1))
                    last_err = f"HTTP {r.status_code}"
                    continue
                data = r.json()
                if "error" in data and data["error"]:
                    err = data["error"]
                    code = err.get("code") if isinstance(err, dict) else None
                    msg = err.get("message") if isinstance(err, dict) else str(err)
                    if code in (-32005, 429) or "rate" in str(msg).lower():
                        self._ep_idx += 1
                        time.sleep(0.8 * (attempt + 1))
                        last_err = f"RPC {code}: {msg}"
                        continue
                    raise RuntimeError(f"Solana RPC {method} error: {msg}")
                res = data.get("result")
                if cache_key and res is not None:
                    self.cache.set(cache_key, res)
                return res
            except httpx.HTTPError as exc:
                self._ep_idx += 1
                last_err = str(exc)
                time.sleep(0.6 * (attempt + 1))
        raise RuntimeError(f"Solana RPC {method} failed after retries: {last_err}")

    def classify_funder(self, funder: str) -> tuple[str, str]:
        """Return (funder_kind, label)."""
        if not funder:
            return "unknown", ""
        if funder in SOLANA_CEX_LABELS:
            return "cex", SOLANA_CEX_LABELS[funder]
        if funder in SOLANA_AMM_AND_PROGRAMS or funder in SOLANA_BURN_ADDRESSES:
            return "program", short_addr(funder)
        if funder in self._funder_kind_cache:
            return self._funder_kind_cache[funder]
        try:
            sigs = self.rpc(
                "getSignaturesForAddress",
                [funder, {"limit": 1000}],
                cache_key=f"sol:funder_sigs:{funder}",
            )
            if isinstance(sigs, list):
                times = [int(s["blockTime"]) for s in sigs if isinstance(s, dict) and s.get("blockTime")]
                if len(sigs) >= 1000 and times and (max(times) - min(times)) < SOL_EXCHANGE_SPAN_S:
                    res = ("cex", f"CEX/Supernode ({short_addr(funder)})")
                elif len(sigs) >= 1000:
                    res = ("busy_eoa", f"Busy ({short_addr(funder)})")
                else:
                    res = ("private", short_addr(funder))
                self._funder_kind_cache[funder] = res
                return res
        except Exception:
            pass
        return "unknown", short_addr(funder)

    def resolve_first_funder(
        self,
        wallet: str,
        *,
        oldest_sigs: list[str] | None = None,
        tx_capped: bool = False,
    ) -> tuple[str, str, str, int | None, float | None, str]:
        """Return (funder, label, kind, funding_ts, funding_sol, status)."""
        ck = f"sol:first_funder:v2:{wallet}"
        cached = self.cache.get(ck)
        if isinstance(cached, dict):
            return (
                cached.get("funder", ""),
                cached.get("label", ""),
                cached.get("kind", "unknown"),
                cached.get("ts"),
                cached.get("sol"),
                cached.get("status", "ok"),
            )

        # Path A: Helius getTransactionsForAddress(sortOrder="asc") — works for ANY tx count!
        if self.has_helius:
            try:
                res = self.rpc(
                    "getTransactionsForAddress",
                    [
                        wallet,
                        {
                            "transactionDetails": "full",
                            "sortOrder": "asc",
                            "limit": 5,
                            "encoding": "jsonParsed",
                            "maxSupportedTransactionVersion": 1,
                            "filters": {"status": "succeeded"},
                        },
                    ],
                )
                txs = (res or {}).get("data") if isinstance(res, dict) else []
                for tx in txs or []:
                    funder, sol_amt, bts = parse_solana_funding_from_tx(tx, wallet)
                    if funder:
                        kind, label = self.classify_funder(funder)
                        out = {"funder": funder, "label": label, "kind": kind, "ts": bts, "sol": sol_amt, "status": "ok"}
                        self.cache.set(ck, out)
                        return funder, label, kind, bts, sol_amt, "ok"
                return "", "", "unknown", None, None, "not_found"
            except Exception:
                pass

        # Path B: Public RPC (check oldest up to 3 txs to bypass dust-spam / ATA init)
        sigs_to_try = [s for s in (oldest_sigs or []) if s][:3]
        if tx_capped or not sigs_to_try:
            return "", "", "unknown", None, None, "history_gt_1000_needs_helius"

        had_rpc_err = False
        for sig in sigs_to_try:
            try:
                tx = self.rpc(
                    "getTransaction",
                    [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"}],
                    cache_key=f"sol:tx:{sig}",
                )
                funder, sol_amt, bts = parse_solana_funding_from_tx(tx or {}, wallet)
                if funder:
                    kind, label = self.classify_funder(funder)
                    out = {"funder": funder, "label": label, "kind": kind, "ts": bts, "sol": sol_amt, "status": "ok"}
                    self.cache.set(ck, out)
                    return funder, label, kind, bts, sol_amt, "ok"
            except Exception:
                had_rpc_err = True
        return "", "", "unknown", None, None, ("rpc_error" if had_rpc_err else "not_found")

    def profile_wallet(self, wallet: str, *, resolve_funder: bool = True, check_mints: bool = True) -> WalletProfile:
        prof = WalletProfile(wallet=wallet, chain="solana")
        now = int(time.time())
        try:
            sigs = self.rpc(
                "getSignaturesForAddress",
                [wallet, {"limit": 1000}],
                cache_key=f"sol:sigs1000:{wallet}",
            )
        except Exception as exc:
            prof.rpc_error = str(exc)[:120]
            prof.funder_status = "rpc_error"
            return prof

        if not isinstance(sigs, list):
            prof.tx_count = 0
            prof.funder_status = "not_found"
            return prof

        prof.tx_count = len(sigs)
        prof.tx_capped = len(sigs) >= 1000
        times = [int(s["blockTime"]) for s in sigs if isinstance(s, dict) and s.get("blockTime")]
        if times:
            newest = max(times)
            oldest = min(times)
            prof.last_seen_ts = newest
            prof.tx_24h = sum(1 for t in times if now - t <= 86_400)
            prof.tx_7d = sum(1 for t in times if now - t <= 7 * 86_400)
            span_sec = max(3600, newest - oldest)
            if not prof.tx_capped:
                prof.first_seen_ts = oldest
                prof.age_days = round(max(0.01, (now - oldest) / 86_400.0), 2)
                active_span_days = max(0.5, (now - oldest) / 86_400.0)
                prof.tx_per_day = round(len(sigs) / active_span_days, 2)
            else:
                span_days = max(0.05, span_sec / 86_400.0)
                prof.age_days = round(span_days, 2)  # lower bound (span of latest 1000 txs)
                prof.tx_per_day = round(len(sigs) / span_days, 2)

        if check_mints:
            try:
                accs = self.rpc(
                    "getTokenAccountsByOwner",
                    [wallet, {"programId": SPL_TOKEN_PROGRAM}, {"encoding": "jsonParsed"}],
                    cache_key=f"sol:spl_accs:{wallet}",
                )
                rows = (accs or {}).get("value") if isinstance(accs, dict) else []
                if isinstance(rows, list):
                    mints_all: set[str] = set()
                    mints_nz: set[str] = set()
                    for row in rows:
                        info = (((row or {}).get("account") or {}).get("data") or {}).get("parsed", {}).get("info", {})
                        mint = str(info.get("mint") or "")
                        if not mint:
                            continue
                        mints_all.add(mint)
                        amt = float(((info.get("tokenAmount") or {}).get("uiAmount")) or 0.0)
                        if amt > 0:
                            mints_nz.add(mint)
                    prof.open_mints = len(mints_all)
                    prof.nonzero_mints = len(mints_nz)
            except Exception:
                pass

        if resolve_funder and sigs:
            oldest_sigs = [
                str(s.get("signature") or "")
                for s in reversed(sigs[-3:])
                if isinstance(s, dict) and s.get("signature")
            ]
            funder, label, kind, fts, fsol, status = self.resolve_first_funder(
                wallet, oldest_sigs=oldest_sigs, tx_capped=prof.tx_capped
            )
            prof.funder = funder
            prof.funder_label = label
            prof.funder_kind = kind
            prof.funding_ts = fts
            prof.funding_native = fsol
            prof.funder_status = status
            if fts and prof.first_seen_ts is None:
                prof.first_seen_ts = fts
                prof.age_days = round(max(0.01, (now - fts) / 86_400.0), 2)

        return prof

    def get_early_launch_buyers(self, mint: str, limit: int = 16) -> list[dict[str, Any]]:
        """Helius-only: read the earliest 100 transactions on `mint` to catch true 0-30m buyers."""
        if not self.has_helius:
            return []
        try:
            res = self.rpc(
                "getTransactionsForAddress",
                [
                    mint,
                    {
                        "transactionDetails": "full",
                        "sortOrder": "asc",
                        "limit": 100,
                        "encoding": "jsonParsed",
                        "maxSupportedTransactionVersion": 1,
                        "filters": {"status": "succeeded"},
                    },
                ],
                cache_key=f"sol:early_buyers_asc:{mint}",
            )
            txs = (res or {}).get("data") if isinstance(res, dict) else []
            raw = parse_solana_early_buyers_from_txs(txs or [], mint, max_buyers=limit + 6)
            if not raw:
                return []
            # Verify SystemProgram owners (exclude vault/pool PDAs)
            owners = [r["wallet"] for r in raw]
            try:
                accs = self.rpc(
                    "getMultipleAccounts",
                    [owners, {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0}}],
                    cache_key=f"sol:early_owner_kinds:{mint}",
                )
                vals = (accs or {}).get("value") if isinstance(accs, dict) else []
            except Exception:
                vals = [None] * len(owners)
            out: list[dict[str, Any]] = []
            for rec, val in zip(raw, vals):
                if isinstance(val, dict) and val.get("owner") not in (None, SYSTEM_PROGRAM):
                    continue
                out.append(rec)
                if len(out) >= limit:
                    break
            return out
        except Exception:
            return []

    def get_top_human_holders(self, mint: str, limit: int = 16) -> list[tuple[str, float]]:
        """Return [(owner_wallet, supply_pct), ...] excluding AMMs/burns/off-curve programs.

        Uses Helius DAS `getTokenAccounts` when `HELIUS_API_KEY` is set (deep, zero 20-ATA blind spot),
        falling back to `getTokenLargestAccounts` on public RPC.
        """
        try:
            supply_res = self.rpc("getTokenSupply", [mint], cache_key=f"sol:supply:{mint}")
            total_ui = float(((supply_res or {}).get("value") or {}).get("uiAmount") or 0.0)
            decimals = int(((supply_res or {}).get("value") or {}).get("decimals") or 6)
        except Exception:
            return []

        owner_totals: dict[str, float] = defaultdict(float)
        if self.has_helius:
            try:
                das = self.rpc(
                    "getTokenAccounts",
                    {"mint": mint, "limit": 1000, "page": 1},
                    cache_key=f"sol:das_holders:{mint}",
                )
                rows = (das or {}).get("token_accounts") if isinstance(das, dict) else []
                scale = 10.0 ** decimals
                for row in rows or []:
                    if not isinstance(row, dict):
                        continue
                    owner = str(row.get("owner") or "")
                    if not owner or owner in SOLANA_AMM_AND_PROGRAMS or owner in SOLANA_BURN_ADDRESSES:
                        continue
                    try:
                        amt_ui = float(row.get("amount") or 0) / scale
                    except (TypeError, ValueError):
                        amt_ui = 0.0
                    if amt_ui > 0:
                        owner_totals[owner] += amt_ui
            except Exception:
                owner_totals.clear()

        if not owner_totals:
            try:
                largest = self.rpc("getTokenLargestAccounts", [mint], cache_key=f"sol:largest:{mint}")
            except Exception:
                return []
            rows = (largest or {}).get("value") if isinstance(largest, dict) else []
            if not isinstance(rows, list) or not rows:
                return []

            ata_addrs = [str(r.get("address") or "") for r in rows[:20] if isinstance(r, dict) and r.get("address")]
            ata_amounts = {
                str(r.get("address") or ""): float(r.get("uiAmount") or 0.0)
                for r in rows[:20]
                if isinstance(r, dict)
            }
            try:
                acct_res = self.rpc(
                    "getMultipleAccounts",
                    [ata_addrs, {"encoding": "jsonParsed"}],
                    cache_key=f"sol:multi_ata:{mint}",
                )
            except Exception:
                return []
            vals = (acct_res or {}).get("value") if isinstance(acct_res, dict) else []
            for ata, val in zip(ata_addrs, vals or []):
                if not isinstance(val, dict):
                    continue
                info = ((val.get("data") or {}).get("parsed") or {}).get("info") or {}
                owner = str(info.get("owner") or "")
                if not owner or owner in SOLANA_AMM_AND_PROGRAMS or owner in SOLANA_BURN_ADDRESSES:
                    continue
                owner_totals[owner] += ata_amounts.get(ata, 0.0)

        # Verify owners are SystemProgram wallets (filter out Pool/Vault PDAs)
        cand_owners = [o for o, _ in sorted(owner_totals.items(), key=lambda x: -x[1])[:limit + 6]]
        if not cand_owners:
            return []
        try:
            owner_accs = self.rpc(
                "getMultipleAccounts",
                [cand_owners, {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0}}],
                cache_key=f"sol:owner_kinds:{mint}",
            )
            ovals = (owner_accs or {}).get("value") if isinstance(owner_accs, dict) else []
        except Exception:
            ovals = [None] * len(cand_owners)

        out: list[tuple[str, float]] = []
        for owner, oval in zip(cand_owners, ovals):
            if isinstance(oval, dict) and oval.get("owner") not in (None, SYSTEM_PROGRAM):
                continue
            pct = (owner_totals[owner] / total_ui * 100.0) if total_ui > 0 else 0.0
            if pct >= 0.05:
                out.append((owner, round(pct, 3)))
            if len(out) >= limit:
                break
        return out


class EvmForensicsClient:
    def __init__(self, http: httpx.Client, cache: DiskCache, publicnode_token: str = "", dotenv: dict[str, str] | None = None) -> None:
        self.http = http
        self.cache = cache
        self.publicnode_token = publicnode_token.strip()
        self.dotenv = dotenv or {}

    def _rpc_url(self, chain: str) -> str:
        override = get_env_var(f"RPC_{chain.upper()}", self.dotenv)
        if override:
            return override
        base = EVM_RPC_URLS[chain]
        if self.publicnode_token:
            return f"{base}/{self.publicnode_token}"
        return base

    def rpc(self, chain: str, method: str, params: list[Any], *, cache_key: str | None = None) -> Any:
        if cache_key:
            cached = self.cache.get(cache_key)
            if cached is not None:
                return cached
        url = self._rpc_url(chain)
        r = self.http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout=12.0)
        r.raise_for_status()
        data = r.json()
        if "error" in data and data["error"]:
            raise RuntimeError(str(data["error"]))
        res = data.get("result")
        if cache_key and res is not None:
            self.cache.set(cache_key, res)
        return res

    def classify_funder(self, chain: str, funder: str) -> tuple[str, str]:
        f = funder.lower()
        if f in EVM_IGNORE_ADDRS:
            return "program", short_addr(f)
        try:
            code = self.rpc(chain, "eth_getCode", [f, "latest"], cache_key=f"evm:{chain}:code:{f}")
            if isinstance(code, str) and len(code) > 2:
                return "program", f"Contract ({short_addr(f)})"
            nonce_hex = self.rpc(chain, "eth_getTransactionCount", [f, "latest"], cache_key=f"evm:{chain}:nonce:{f}")
            nonce = int(nonce_hex, 16) if isinstance(nonce_hex, str) else 0
            if nonce >= EVM_EXCHANGE_NONCE:
                return "cex", f"CEX/Exchange (nonce {nonce:,})"
            if nonce >= EVM_BUSY_NONCE:
                return "busy_eoa", f"Busy EOA (nonce {nonce:,})"
            return "private", short_addr(f)
        except Exception:
            return "unknown", short_addr(f)

    def _eth_routescan_oldest(self, addr: str) -> tuple[str, float | None, int | None]:
        ck = f"evm:eth:routescan_asc:{addr.lower()}"
        cached = self.cache.get(ck)
        if isinstance(cached, dict):
            return cached.get("funder", ""), cached.get("eth"), cached.get("ts")
        url = (
            "https://api.routescan.io/v2/network/mainnet/evm/1/etherscan/api"
            f"?module=account&action=txlist&address={addr}&page=1&offset=5&sort=asc"
        )
        try:
            r = self.http.get(url, timeout=10.0)
            if r.status_code == 200:
                rows = (r.json() or {}).get("result")
                if isinstance(rows, list):
                    for tx in rows:
                        if not isinstance(tx, dict):
                            continue
                        to_a = str(tx.get("to") or "").lower()
                        from_a = str(tx.get("from") or "").lower()
                        val_wei = int(tx.get("value") or 0)
                        if to_a == addr.lower() and from_a and from_a != addr.lower() and val_wei > 0:
                            eth_amt = round(val_wei / 1e18, 4)
                            ts = int(tx.get("timeStamp") or 0) or None
                            self.cache.set(ck, {"funder": from_a, "eth": eth_amt, "ts": ts})
                            return from_a, eth_amt, ts
        except Exception:
            pass
        return "", None, None

    def _evm_archive_first_funder(
        self,
        chain: str,
        addr: str,
        *,
        lookback_days: int = 21,
    ) -> tuple[str, float | None, int | None, str]:
        """Binary-search first positive balance block on archive EVM RPC and inspect that block."""
        ck = f"evm:{chain}:arch_funder:v1:{addr.lower()}"
        cached = self.cache.get(ck)
        if isinstance(cached, dict):
            return cached.get("funder", ""), cached.get("native"), cached.get("ts"), cached.get("status", "ok")
        block_time_s = 2.0 if chain == "base" else (3.0 if chain == "bsc" else 12.0)
        try:
            head_hex = self.rpc(chain, "eth_blockNumber", [])
            head = int(head_hex, 16)
            lo = max(1, head - int(lookback_days * 86_400 / block_time_s))
            bal_hi = int(self.rpc(chain, "eth_getBalance", [addr, hex(head)]), 16)
            if bal_hi <= 0:
                return "", None, None, "not_found"
            bal_lo = int(self.rpc(chain, "eth_getBalance", [addr, hex(lo)]), 16)
            if bal_lo > 0:
                return "", None, None, "older_than_lookback"
            hi = head
            while lo + 1 < hi:
                mid = (lo + hi) // 2
                if int(self.rpc(chain, "eth_getBalance", [addr, hex(mid)]), 16) > 0:
                    hi = mid
                else:
                    lo = mid
            blk = self.rpc(chain, "eth_getBlockByNumber", [hex(hi), True])
            ts = int(blk.get("timestamp", "0x0"), 16) if isinstance(blk, dict) else None
            target = addr.lower()
            for tx in (blk or {}).get("transactions") or []:
                if not isinstance(tx, dict):
                    continue
                if str(tx.get("to") or "").lower() == target:
                    val_wei = int(tx.get("value") or "0x0", 16)
                    frm = str(tx.get("from") or "").lower()
                    if frm and frm != target and val_wei > 0:
                        amt = round(val_wei / 1e18, 4)
                        self.cache.set(ck, {"funder": frm, "native": amt, "ts": ts, "status": "ok"})
                        return frm, amt, ts, "ok"
            return "", None, ts, "internal_or_disperse"
        except Exception as exc:
            if "archive" in str(exc).lower() or "pruned" in str(exc).lower() or "403" in str(exc):
                return "", None, None, "needs_archive_rpc"
            return "", None, None, "rpc_error"

    def profile_wallet(self, chain: str, addr: str) -> WalletProfile:
        a = addr.lower()
        prof = WalletProfile(wallet=a, chain=chain)
        now = int(time.time())
        try:
            code = self.rpc(chain, "eth_getCode", [a, "latest"], cache_key=f"evm:{chain}:code:{a}")
            if isinstance(code, str) and len(code) > 2:
                prof.is_contract = True
                prof.funder_status = "not_found"
                return prof
            nonce_hex = self.rpc(chain, "eth_getTransactionCount", [a, "latest"], cache_key=f"evm:{chain}:nonce:{a}")
            prof.tx_count = int(nonce_hex, 16) if isinstance(nonce_hex, str) else 0
        except Exception as exc:
            prof.rpc_error = str(exc)[:120]
            prof.funder_status = "rpc_error"
            return prof

        if chain == "ethereum":
            funder, eth_amt, fts = self._eth_routescan_oldest(a)
            if funder:
                kind, label = self.classify_funder(chain, funder)
                prof.funder = funder
                prof.funder_label = label
                prof.funder_kind = kind
                prof.funding_ts = fts
                prof.funding_native = eth_amt
                prof.funder_status = "ok"
                if fts:
                    prof.first_seen_ts = fts
                    prof.age_days = round(max(0.01, (now - fts) / 86_400.0), 2)
                    prof.tx_per_day = round((prof.tx_count or 0) / max(0.5, prof.age_days), 2)
            else:
                prof.funder_status = "not_found"
        elif self.publicnode_token or get_env_var(f"RPC_{chain.upper()}", self.dotenv):
            funder, nat_amt, fts, status = self._evm_archive_first_funder(chain, a)
            prof.funder_status = status
            if funder:
                kind, label = self.classify_funder(chain, funder)
                prof.funder = funder
                prof.funder_label = label
                prof.funder_kind = kind
                prof.funding_ts = fts
                prof.funding_native = nat_amt
                if fts:
                    prof.first_seen_ts = fts
                    prof.age_days = round(max(0.01, (now - fts) / 86_400.0), 2)
                    prof.tx_per_day = round((prof.tx_count or 0) / max(0.5, prof.age_days), 2)
        else:
            prof.funder_status = "needs_archive_rpc"
        return prof


# ---------------------------------------------------------------------------
# Market & Pool Discovery (DexScreener + GeckoTerminal)
# ---------------------------------------------------------------------------


def fetch_market_and_trades(
    http: httpx.Client,
    cache: DiskCache,
    chain: str,
    ca: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fetch primary DexScreener pair metadata and recent GeckoTerminal buy trades."""
    ck_ds = f"ds:token:{chain}:{ca}"
    ds_data = cache.get(ck_ds)
    if ds_data is None:
        r = http.get(f"https://api.dexscreener.com/latest/dex/tokens/{ca}", timeout=10.0)
        if r.status_code == 200:
            ds_data = r.json()
            cache.set(ck_ds, ds_data)

    best_pair: dict[str, Any] = {}
    pairs = (ds_data or {}).get("pairs") if isinstance(ds_data, dict) else []
    target_ch = chain.lower()
    matching = [
        p for p in (pairs or [])
        if isinstance(p, dict)
        and str(p.get("chainId") or "").lower() == target_ch
        and str((p.get("baseToken") or {}).get("address") or "").lower() == ca.lower()
    ]
    if matching:
        matching.sort(key=lambda p: float(((p.get("liquidity") or {}).get("usd")) or 0.0), reverse=True)
        best_pair = matching[0]

    pair_addr = str(best_pair.get("pairAddress") or "")
    trades: list[dict[str, Any]] = []
    gecko_net = GECKO_NET_MAP.get(target_ch)
    if pair_addr and gecko_net:
        ck_gt = f"gt:trades:{gecko_net}:{pair_addr}"
        gt_data = cache.get(ck_gt)
        if gt_data is None:
            time.sleep(0.35)
            r = http.get(
                f"https://api.geckoterminal.com/api/v2/networks/{gecko_net}/pools/{pair_addr}/trades",
                params={"trade_volume_in_usd_greater_than": 250},
                headers={"Accept": "application/json"},
                timeout=12.0,
            )
            if r.status_code == 200:
                gt_data = r.json()
                cache.set(ck_gt, gt_data)
        for row in (gt_data or {}).get("data") or []:
            attrs = (row or {}).get("attributes") or {}
            if str(attrs.get("kind") or "").lower() != "buy":
                continue
            buyer = str(attrs.get("tx_from_address") or "").strip()
            if not buyer:
                continue
            ts_str = str(attrs.get("block_timestamp") or "")
            bts = None
            if ts_str:
                try:
                    bts = int(datetime.fromisoformat(ts_str.replace("Z", "+00:00")).timestamp())
                except ValueError:
                    bts = None
            try:
                usd = float(attrs.get("volume_in_usd") or 0.0)
            except (TypeError, ValueError):
                usd = 0.0
            trades.append(
                {
                    "wallet": buyer,
                    "buy_usd": usd,
                    "buy_ts": bts,
                    "tx_hash": str(attrs.get("tx_hash") or ""),
                }
            )
    return best_pair, trades


# ---------------------------------------------------------------------------
# High-Level Forensic Workflows
# ---------------------------------------------------------------------------


def scan_token_forensics(
    chain: str,
    ca: str,
    sol_client: SolanaForensicsClient,
    evm_client: EvmForensicsClient,
    http: httpx.Client,
    cache: DiskCache,
    *,
    max_buyers: int = 16,
    symbol_hint: str = "",
) -> TokenScanResult:
    pair, trades = fetch_market_and_trades(http, cache, chain, ca)
    sym = str((pair.get("baseToken") or {}).get("symbol") or symbol_hint or short_addr(ca))
    launch_ms = pair.get("pairCreatedAt")
    launch_ts = int(launch_ms // 1000) if isinstance(launch_ms, (int, float)) and launch_ms > 0 else None
    cur_mcap = float(pair.get("marketCap") or pair.get("fdv") or 0.0)
    liq_usd = float(((pair.get("liquidity") or {}).get("usd")) or 0.0)

    res = TokenScanResult(
        chain=chain,
        ca=ca,
        symbol=sym,
        pair_address=str(pair.get("pairAddress") or ""),
        launch_ts=launch_ts,
        cur_mcap=cur_mcap,
        liq_usd=liq_usd,
    )

    # Aggregate trade buyers by wallet (earliest buy + total USD)
    trade_map: dict[str, dict[str, Any]] = {}
    for tr in trades:
        w = tr["wallet"] if chain == "solana" else tr["wallet"].lower()
        if w in EVM_IGNORE_ADDRS or w in SOLANA_AMM_AND_PROGRAMS or w in SOLANA_BURN_ADDRESSES:
            continue
        cur = trade_map.get(w)
        if cur is None:
            trade_map[w] = {"buy_usd": tr["buy_usd"], "buy_ts": tr["buy_ts"], "tx_hash": tr["tx_hash"]}
        else:
            cur["buy_usd"] += tr["buy_usd"]
            if tr["buy_ts"] and (cur["buy_ts"] is None or tr["buy_ts"] < cur["buy_ts"]):
                cur["buy_ts"] = tr["buy_ts"]
                cur["tx_hash"] = tr["tx_hash"]

    buyers_by_w: dict[str, BuyerRecord] = {}
    if chain == "solana":
        # Priority 1 (when Helius is set): true earliest launch buyers via sortOrder="asc"
        for eb in sol_client.get_early_launch_buyers(ca, limit=max(6, max_buyers // 2)):
            w = eb["wallet"]
            tr = trade_map.get(w)
            buyers_by_w[w] = BuyerRecord(
                wallet=w,
                chain=chain,
                source="early_asc",
                buy_usd=round(tr["buy_usd"], 1) if tr else 0.0,
                buy_ts=eb.get("buy_ts") or (tr["buy_ts"] if tr else None),
                tx_hash=eb.get("tx_hash") or (tr["tx_hash"] if tr else ""),
            )
        # Priority 2: current top human holders (Helius DAS or getTokenLargestAccounts)
        top_holders = sol_client.get_top_human_holders(ca, limit=max_buyers)
        for owner, pct in top_holders:
            tr = trade_map.get(owner)
            if owner in buyers_by_w:
                buyers_by_w[owner].supply_pct = pct
                buyers_by_w[owner].source = "early+holder"
            elif len(buyers_by_w) < max_buyers:
                buyers_by_w[owner] = BuyerRecord(
                    wallet=owner,
                    chain=chain,
                    source="both" if tr else "top_holder",
                    supply_pct=pct,
                    buy_usd=round(tr["buy_usd"], 1) if tr else 0.0,
                    buy_ts=tr["buy_ts"] if tr else None,
                    tx_hash=tr["tx_hash"] if tr else "",
                )
        # Supplement with largest/earliest GeckoTerminal trade buyers up to max_buyers
        ranked_trades = sorted(trade_map.items(), key=lambda kv: (-kv[1]["buy_usd"], kv[1]["buy_ts"] or 9_999_999_999))
        for w, tr in ranked_trades:
            if len(buyers_by_w) >= max_buyers:
                break
            if w not in buyers_by_w:
                buyers_by_w[w] = BuyerRecord(
                    wallet=w,
                    chain=chain,
                    source="pool_trade",
                    buy_usd=round(tr["buy_usd"], 1),
                    buy_ts=tr["buy_ts"],
                    tx_hash=tr["tx_hash"],
                )
    else:
        ranked_trades = sorted(trade_map.items(), key=lambda kv: (-kv[1]["buy_usd"], kv[1]["buy_ts"] or 9_999_999_999))
        for w, tr in ranked_trades[:max_buyers]:
            buyers_by_w[w] = BuyerRecord(
                wallet=w,
                chain=chain,
                source="pool_trade",
                buy_usd=round(tr["buy_usd"], 1),
                buy_ts=tr["buy_ts"],
                tx_hash=tr["tx_hash"],
            )

    for b in buyers_by_w.values():
        if chain == "solana":
            b.profile = sol_client.profile_wallet(b.wallet, resolve_funder=True, check_mints=True)
        else:
            b.profile = evm_client.profile_wallet(chain, b.wallet)
        verdict, _, _, _ = classify_wallet_precision(b.profile)
        b.verdict = verdict
        res.buyers.append(b)

    priv_c, cex_c, waves, spray_n = detect_insider_clusters(res.buyers, launch_ts=launch_ts)
    res.private_clusters = priv_c
    res.cex_clusters = cex_c
    res.multi_cex_waves = waves
    res.spray_bots_filtered = spray_n
    if not res.buyers:
        res.notes.append("No eligible buyers extracted from RPC/GeckoTerminal.")
    return res


def load_live_bot_database(dotenv: dict[str, str]) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Fetch private_state, learning_ledger from Edge D1 + local alpha_wallets.json."""
    from tools.pull_learning_snapshot import fetch_edge_data

    base_url = get_env_var("CLOUD_BRIDGE_URL", dotenv)
    secret = get_env_var("CLOUD_BRIDGE_SECRET", dotenv)
    state: dict[str, Any] = {}
    priv: dict[str, Any] = {}
    if base_url and secret:
        state, _, priv = fetch_edge_data(base_url, secret)
    aw_path = REPO_ROOT / "alpha_wallets.json"
    aw = json.loads(aw_path.read_text(encoding="utf-8")) if aw_path.exists() else {}
    return state, priv, aw


def build_ledger_stats_by_lead(learning_ledger: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Aggregate calls / wins_2x / alive / rugs per lead wallet prefix or full address."""
    stats: dict[str, dict[str, int]] = defaultdict(lambda: {"calls": 0, "wins_2x": 0, "alive": 0, "rugs": 0, "fast_exits": 0})
    for rec in (learning_ledger or {}).values():
        if not isinstance(rec, dict):
            continue
        lead = str(rec.get("lead") or "").strip()
        if not lead:
            continue
        # Extract base58 prefix/suffix from "Shadow 7bwGe..HayQ" or "Insider 6MkqQ..LWMa"
        keys = [lead]
        for tok in lead.replace("🕵️", " ").replace("👤", " ").split():
            if ".." in tok and len(tok) >= 9:
                keys.append(tok.lower())
        outcome = str(rec.get("outcome") or "").lower()
        mm = float(rec.get("max_mult") or 0.0)
        entry = float(rec.get("entry_mcap") or 0.0)
        cur = float(rec.get("cur_mcap") or 0.0)
        peak = float(rec.get("peak_mcap") or 0.0)
        is_rug = outcome == "rug" or (entry > 0 and cur > 0 and cur / entry <= 0.25 and mm < 2.0)
        is_alive = (not is_rug) and entry > 0 and cur >= entry * 1.15 and (peak <= 0 or cur >= peak * 0.5)
        for k in keys:
            stats[k]["calls"] += 1
            if mm >= 2.0:
                stats[k]["wins_2x"] += 1
            if is_alive:
                stats[k]["alive"] += 1
            if is_rug:
                stats[k]["rugs"] += 1
    return stats


def match_ledger_stats(wallet: str, stats_map: dict[str, dict[str, int]]) -> dict[str, int]:
    if wallet in stats_map:
        return stats_map[wallet]
    tag = f"{wallet[:5]}..{wallet[-4:]}".lower()
    if tag in stats_map:
        return stats_map[tag]
    tag6 = f"{wallet[:6]}..{wallet[-4:]}".lower()
    return stats_map.get(tag6, {})


def run_wallet_database_audit(
    state: dict[str, Any],
    priv: dict[str, Any],
    aw: dict[str, Any],
    sol_client: SolanaForensicsClient,
    evm_client: EvmForensicsClient,
    *,
    max_wallets: int = 40,
    verbose: bool = False,
) -> tuple[list[WalletAuditResult], dict[str, Any]]:
    """Audit D1 private_insiders + alpha_wallets sol_shadow_wallets prioritizing proven & active wallets."""
    pi_raw = priv.get("private_insiders") or []
    ll = ((state.get("dedup_state") or {}).get("learning_ledger")) or {}
    lstats_map = build_ledger_stats_by_lead(ll)

    # Normalize private_insiders (Edge D1 returns list[dict]; legacy snapshots may be dict)
    pi_entries: list[tuple[str, dict[str, Any]]] = []
    if isinstance(pi_raw, dict):
        for k, v in pi_raw.items():
            if isinstance(v, dict):
                pi_entries.append((str(k), v))
    elif isinstance(pi_raw, list):
        for v in pi_raw:
            if isinstance(v, dict):
                pi_entries.append((str(v.get("wallet") or ""), v))

    # Collect prioritized targets:
    # 0) promoted D1 insiders, 1) post-v3 real-runner D1 + alpha_wallets/shadow, 2) 2-win legacy, 4) 1-win legacy
    targets: list[tuple[int, str, str, str, str, dict[str, Any]]] = []
    seen: set[str] = set()

    for key, rec in pi_entries:
        ch = str(rec.get("chain") or (key.split(":", 1)[0] if ":" in key else "solana")).lower()
        addr = str(rec.get("wallet") or (key.split(":", 1)[1] if ":" in key else key)).strip()
        if not addr or addr in seen:
            continue
        seen.add(addr)
        status = str(rec.get("status") or "candidate")
        wins = rec.get("runner_wins") or []
        has_real = any(isinstance(w, dict) and not is_legacy_4x_stamp(w) for w in wins)
        prio = 0 if status == "promoted" else (1 if has_real else (2 if len(wins) >= 2 else 4))
        targets.append((prio, ch, addr, f"D1/{rec.get('source') or 'unknown'}", status, rec))

    sol_shadows = aw.get("sol_shadow_wallets") or {}
    corrupted_lowercase_sol = 0
    if isinstance(sol_shadows, dict):
        for addr, rec in sol_shadows.items():
            if not isinstance(addr, str):
                continue
            # Solana base58 is case-sensitive; all-lowercase keys in alpha_wallets.json are corrupted/duplicates
            if addr == addr.lower() and not addr.startswith("0x"):
                corrupted_lowercase_sol += 1
                continue
            if addr in seen:
                continue
            seen.add(addr)
            targets.append((1, "solana", addr, "alpha_wallets/shadow", "shadow", rec if isinstance(rec, dict) else {}))

    targets.sort(key=lambda x: (x[0], x[2]))
    selected = targets[:max_wallets]

    results: list[WalletAuditResult] = []
    for idx, (_, ch, addr, src, d1_status, rec) in enumerate(selected, 1):
        if verbose:
            print(f"[audit-wallets {idx}/{len(selected)}] {ch} {short_addr(addr)} ({d1_status})", file=sys.stderr, flush=True)
        if ch == "solana":
            prof = sol_client.profile_wallet(addr, resolve_funder=True, check_mints=True)
        elif ch in EVM_RPC_URLS:
            prof = evm_client.profile_wallet(ch, addr)
        else:
            continue
        lstats = match_ledger_stats(addr, lstats_map)
        verdict, reasons, real_wins, legacy_4x = classify_wallet_precision(prof, d1_rec=rec, ledger_stats=lstats)
        results.append(
            WalletAuditResult(
                wallet=addr,
                chain=ch,
                source=src,
                d1_status=d1_status,
                verdict=verdict,
                reasons=reasons,
                real_wins=real_wins,
                legacy_4x_wins=legacy_4x,
                ledger_calls=int(lstats.get("calls") or 0),
                ledger_wins_2x=int(lstats.get("wins_2x") or 0),
                ledger_alive=int(lstats.get("alive") or 0),
                ledger_rugs=int(lstats.get("rugs") or 0),
                profile=prof,
            )
        )

    # Cross-check shared funders across audited non-spray wallets
    funder_groups: dict[str, list[str]] = defaultdict(list)
    for r in results:
        if r.verdict != "SPRAY_BOT" and r.profile and r.profile.funder:
            key = f"{r.profile.funder_kind}:{r.profile.funder_label or short_addr(r.profile.funder)}"
            funder_groups[key].append(r.wallet)
    shared_funders = {k: v for k, v in funder_groups.items() if len(v) >= 2}

    summary = {
        "total_in_db": len(targets),
        "audited": len(results),
        "corrupted_lowercase_sol_skipped": corrupted_lowercase_sol,
        "counts": {v: sum(1 for r in results if r.verdict == v) for v in ("HIGH_PRECISION", "WATCH", "SPRAY_BOT", "TOXIC", "LEGACY_NOISE", "UNVERIFIED")},
        "donors_resolved": sum(1 for r in results if r.profile and r.profile.funder),
        "needs_helius_gt1000": sum(1 for r in results if r.profile and r.profile.funder_status == "history_gt_1000_needs_helius"),
        "shared_funders": shared_funders,
    }
    return results, summary


def find_cross_runner_insiders(scans: list[TokenScanResult]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Find selective wallets and funders appearing across >=2 distinct scanned runners."""
    wallet_hits: dict[str, list[tuple[TokenScanResult, BuyerRecord]]] = defaultdict(list)
    funder_hits: dict[str, list[tuple[TokenScanResult, BuyerRecord]]] = defaultdict(list)

    for sc in scans:
        for b in sc.buyers:
            if b.verdict == "SPRAY_BOT":
                continue
            wallet_hits[b.wallet].append((sc, b))
            if b.profile and b.profile.funder and b.profile.funder_kind in ("private", "cex", "busy_eoa"):
                funder_hits[b.profile.funder].append((sc, b))

    repeat_wallets: list[dict[str, Any]] = []
    for w, pairs in wallet_hits.items():
        tokens = sorted({f"{sc.symbol} ({sc.chain})" for sc, _ in pairs})
        if len(tokens) >= 2:
            prof = pairs[0][1].profile
            repeat_wallets.append(
                {
                    "wallet": w,
                    "chain": pairs[0][0].chain,
                    "tokens": tokens,
                    "count": len(tokens),
                    "tx_per_day": prof.tx_per_day if prof else None,
                    "tx_count": prof.tx_count if prof else None,
                    "funder": prof.funder_label or short_addr(prof.funder) if prof and prof.funder else "—",
                    "funder_kind": prof.funder_kind if prof else "unknown",
                }
            )
    repeat_wallets.sort(key=lambda x: (-x["count"], x["tx_per_day"] if x["tx_per_day"] is not None else 9999))

    repeat_funders: list[dict[str, Any]] = []
    for f, pairs in funder_hits.items():
        tokens = sorted({f"{sc.symbol} ({sc.chain})" for sc, _ in pairs})
        wallets = sorted({b.wallet for _, b in pairs})
        if len(tokens) >= 2 and pairs[0][1].profile and pairs[0][1].profile.funder_kind == "private":
            repeat_funders.append(
                {
                    "funder": f,
                    "chain": pairs[0][0].chain,
                    "tokens": tokens,
                    "wallets": wallets,
                    "count": len(tokens),
                }
            )
    repeat_funders.sort(key=lambda x: -x["count"])
    return repeat_wallets, repeat_funders


# ---------------------------------------------------------------------------
# Obsidian Report Rendering
# ---------------------------------------------------------------------------


def render_obsidian_report(
    wallet_results: list[WalletAuditResult],
    wallet_summary: dict[str, Any],
    runner_scans: list[TokenScanResult],
    repeat_wallets: list[dict[str, Any]],
    repeat_funders: list[dict[str, Any]],
    *,
    has_helius: bool,
    has_publicnode_token: bool,
) -> str:
    now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    counts = wallet_summary.get("counts") or {}
    lines: list[str] = [
        "---",
        "tags: [hex-oracle, forensics, insiders, step3]",
        f"updated: {now_utc}",
        "---",
        "",
        "# 🕵️ Аудит инсайдеров — Precision & CEX-Cluster Forensics (Шаг 3)",
        "",
        f"> Собрано скриптом `tools/insider_forensics.py` ({now_utc}, **0% ИИ — чистый ончейн + D1**).  ",
        f"> Режим RPC: Solana = `{'Helius (asc)' if has_helius else 'Public RPC (лимит <1000 tx на донора)'}` · EVM = `{'PublicNode Archive' if has_publicnode_token else 'PublicNode Free + Routescan ETH'}`",
        "",
        "Навигация: [[00 🏠 Главная]] · [[01 📊 Статистика]] · [[🕸 Связи/🕸 Карта связей]]",
        "",
        "## 1. Сводка аудита текущей базы инсайдеров",
        "",
        f"- Всего в базе (`D1 private_insiders` + `alpha_wallets/shadow`): **{wallet_summary.get('total_in_db', 0)}** · Проверено ончейн: **{wallet_summary.get('audited', 0)}**",
        f"- 🎯 **HIGH_PRECISION:** `{counts.get('HIGH_PRECISION', 0)}` · 🟡 **WATCH:** `{counts.get('WATCH', 0)}` · 🤖 **SPRAY_BOT:** `{counts.get('SPRAY_BOT', 0)}` · 🧨 **TOXIC:** `{counts.get('TOXIC', 0)}` · 👻 **LEGACY_NOISE:** `{counts.get('LEGACY_NOISE', 0)}` · ⚪ **UNVERIFIED:** `{counts.get('UNVERIFIED', 0)}`",
        f"- Реальный первый донор найден ончейн: **{wallet_summary.get('donors_resolved', 0)}/{wallet_summary.get('audited', 0)}** (упёрлись в `>1000 tx` без `HELIUS_API_KEY`: `{wallet_summary.get('needs_helius_gt1000', 0)}`)",
        "",
    ]

    # Section 2: Diamonds & Watchlist
    diamonds = [r for r in wallet_results if r.verdict in ("HIGH_PRECISION", "WATCH")]
    lines.append("## 2. 🎯 Выжившие алмазы и селективные кошельки (KEEP / WATCH)")
    lines.append("")
    if diamonds:
        lines.append("| Вердикт | Кошелёк | Источник | tx/день | Всего tx | Минтов | Возраст | Первый донор | Реальные раннеры | Ledger (2x/call/rug) |")
        lines.append("|---|---|---|---:|---:|---:|---:|---|---|---|")
        for r in sorted(diamonds, key=lambda x: (0 if x.verdict == "HIGH_PRECISION" else 1, -(len(x.real_wins)), x.profile.tx_per_day if (x.profile and x.profile.tx_per_day is not None) else 999)):
            p = r.profile
            icon = "🎯" if r.verdict == "HIGH_PRECISION" else "🟡"
            w_link = f"[`{short_addr(r.wallet)}`]({gmgn_wallet_url(r.chain, r.wallet)})"
            txd = f"{p.tx_per_day:.1f}" if (p and p.tx_per_day is not None) else "—"
            txc = (f"{p.tx_count}+" if p.tx_capped else str(p.tx_count)) if (p and p.tx_count is not None) else "—"
            mints = str(p.open_mints) if (p and p.open_mints is not None) else "—"
            age = f"{p.age_days:.1f}d" if (p and p.age_days is not None) else "—"
            donor = (
                f"`{p.funder_kind}` {p.funder_label}"
                if (p and p.funder)
                else (p.funder_status if p else "—")
            )
            wins_s = ", ".join(r.real_wins[:3]) if r.real_wins else (f"legacy×{r.legacy_4x_wins}" if r.legacy_4x_wins else "—")
            led = f"{r.ledger_wins_2x}/{r.ledger_calls} (rug {r.ledger_rugs})" if r.ledger_calls else "—"
            lines.append(f"| {icon} `{r.verdict}` | {w_link} | `{r.source}` | {txd} | {txc} | {mints} | {age} | {donor} | {wins_s} | {led} |")
    else:
        lines.append("_Ни один из проверенных кошельков текущей базы не прошёл строгий Precision-фильтр._")
    lines.append("")

    # Section 3: Spray bots & Toxic
    bad = [r for r in wallet_results if r.verdict in ("SPRAY_BOT", "TOXIC", "LEGACY_NOISE")]
    lines.append("## 3. 🤖 Вскрытые Spray-боты, 🧨 Токсики и 👻 Легаси-мусор (PURGE)")
    lines.append("")
    if bad:
        lines.append("| Вердикт | Кошелёк | Статус D1 | tx/день | Всего tx | Минтов | Первый донор | Причина отсева |")
        lines.append("|---|---|---|---:|---:|---:|---|---|")
        for r in sorted(bad, key=lambda x: (0 if x.verdict == "TOXIC" else (1 if x.verdict == "SPRAY_BOT" else 2), -(x.ledger_rugs))):
            p = r.profile
            icon = "🧨" if r.verdict == "TOXIC" else ("🤖" if r.verdict == "SPRAY_BOT" else "👻")
            w_link = f"[`{short_addr(r.wallet)}`]({explorer_wallet_url(r.chain, r.wallet)})"
            txd = f"{p.tx_per_day:.1f}" if (p and p.tx_per_day is not None) else "—"
            txc = (f"{p.tx_count}+" if p.tx_capped else str(p.tx_count)) if (p and p.tx_count is not None) else "—"
            mints = str(p.open_mints) if (p and p.open_mints is not None) else "—"
            donor = f"`{p.funder_kind}` {p.funder_label}" if (p and p.funder) else (p.funder_status if p else "—")
            reason = "; ".join(r.reasons[:2])
            lines.append(f"| {icon} `{r.verdict}` | {w_link} | `{r.d1_status}` | {txd} | {txc} | {mints} | {donor} | {reason} |")
    else:
        lines.append("_Не обнаружено._")
    lines.append("")

    # Shared funders in DB
    shared = wallet_summary.get("shared_funders") or {}
    if shared:
        lines.append("### 🔀 Общие доноры внутри проверенной базы (без spray-ботов)")
        lines.append("")
        for fk, wlist in sorted(shared.items(), key=lambda kv: -len(kv[1])):
            w_str = ", ".join(f"`{short_addr(w)}`" for w in wlist[:8])
            lines.append(f"- **{fk}** ({len(wlist)} кош.): {w_str}")
        lines.append("")

    # Section 4: Cross-runner repeat insiders
    lines.append("## 4. 🚀 Живой форензик крупных раннеров (`ATH >= $250K` / `>= 3x`)")
    lines.append("")
    if repeat_wallets or repeat_funders:
        lines.append("### 🎯 Повторные селективные покупатели на 2+ крупных раннерах")
        lines.append("")
        if repeat_wallets:
            lines.append("| Кошелёк | Сеть | Раннеры | tx/день | Всего tx | Донор |")
            lines.append("|---|---|---|---:|---:|---|")
            for rw in repeat_wallets:
                w_link = f"[`{short_addr(rw['wallet'])}`]({gmgn_wallet_url(rw['chain'], rw['wallet'])})"
                txd = f"{rw['tx_per_day']:.1f}" if rw["tx_per_day"] is not None else "—"
                txc = str(rw["tx_count"]) if rw["tx_count"] is not None else "—"
                lines.append(f"| {w_link} | `{rw['chain']}` | {', '.join(rw['tokens'])} | {txd} | {txc} | `{rw['funder_kind']}` {rw['funder']} |")
            lines.append("")
        if repeat_funders:
            lines.append("### 🕸 Повторные приватные доноры на 2+ крупных раннерах")
            lines.append("")
            for rf in repeat_funders:
                f_link = f"[`{short_addr(rf['funder'])}`]({explorer_wallet_url(rf['chain'], rf['funder'])})"
                lines.append(f"- {f_link} (`{rf['chain']}`): **{', '.join(rf['tokens'])}** ({len(rf['wallets'])} кош.)")
            lines.append("")
    else:
        lines.append("_Пересечений одного селективного кошелька на 2+ сканированных раннерах в этом окне не найдено._")
        lines.append("")

    # Per-runner details + CEX clusters
    for sc in runner_scans:
        t_link = f"[`${sc.symbol}`]({gmgn_token_url(sc.chain, sc.ca)})"
        lines.append(f"### {t_link} (`{sc.chain}` · сейчас MC {fmt_usd(sc.cur_mcap)} · Liq {fmt_usd(sc.liq_usd)})")
        lines.append("")
        lines.append(
            f"- Проверено покупателей/холдеров: **{len(sc.buyers)}** · Отсечено spray-ботов: **{sc.spray_bots_filtered}** · "
            f"Приватных кластеров: **{len(sc.private_clusters)}** · CEX-кластеров: **{len(sc.cex_clusters)}** · Multi-CEX волн: **{len(sc.multi_cex_waves)}**"
        )
        for pc in sc.private_clusters:
            ws = ", ".join(f"`{short_addr(w)}`" for w in pc["wallets"][:6])
            fs = ", ".join(f"`{short_addr(f)}`" for f in pc["funders"][:3])
            lines.append(f"- **🔴 Private Funder Cluster** (донор {fs}): **{pc['count']}** кош. ({pc['total_supply_pct']}% сапплая, {fmt_usd(pc['total_buy_usd'])}) → {ws}")
        for cc in sc.cex_clusters:
            ws = ", ".join(f"`{short_addr(w)}`" for w in cc["wallets"][:6])
            amt_s = f", суммы `{cc['amounts_native']}` (ratio `{cc['amount_ratio']}x`)" if cc["amounts_native"] else ""
            lat_s = f", `fund→buy` med `{fmt_dt_short(cc['median_fund_to_buy_sec'])}`" if cc["median_fund_to_buy_sec"] is not None else ""
            lines.append(
                f"- **🟠 CEX Withdrawal Cluster [{cc['confidence']}]** (`{cc['funder_label']}`, `{cc['phase']}`): "
                f"**{cc['count']}** кош. за `{fmt_dt_short(cc['window_sec'])}`{amt_s}{lat_s} → {ws}"
            )
        for mw in sc.multi_cex_waves:
            ws = ", ".join(f"`{short_addr(w)}`" for w in mw["wallets"][:6])
            lines.append(
                f"- **🟡 Multi-CEX Wave** (`{mw['phase']}`, {', '.join(mw['funder_labels'])}): "
                f"**{mw['count']}** кош. за `{fmt_dt_short(mw['window_sec'])}` → {ws}"
            )
        selective = [b for b in sc.buyers if b.verdict in ("HIGH_PRECISION", "WATCH")]
        if selective:
            lines.append("")
            lines.append("| Покупатель | Источник | Доля / Buy | tx/день | tx | Возраст | Первый донор | Сумма / Фаза |")
            lines.append("|---|---|---:|---:|---:|---:|---|---|")
            for b in sorted(selective, key=lambda x: (-(x.supply_pct), -(x.buy_usd)))[:10]:
                p = b.profile
                w_link = f"[`{short_addr(b.wallet)}`]({gmgn_wallet_url(sc.chain, b.wallet)})"
                size_s = f"{b.supply_pct:.2f}%" if b.supply_pct > 0 else fmt_usd(b.buy_usd)
                txd = f"{p.tx_per_day:.1f}" if (p and p.tx_per_day is not None) else "—"
                txc = (f"{p.tx_count}+" if p.tx_capped else str(p.tx_count)) if (p and p.tx_count is not None) else "—"
                age = f"{p.age_days:.1f}d" if (p and p.age_days is not None) else "—"
                donor = f"`{p.funder_kind}` {p.funder_label}" if (p and p.funder) else (p.funder_status if p else "—")
                phase_s = "—"
                if p and p.funding_ts:
                    rel = f"PRE ({fmt_dt_short(sc.launch_ts - p.funding_ts)})" if (sc.launch_ts and p.funding_ts <= sc.launch_ts) else "POST"
                    amt = f"{p.funding_native} " if p.funding_native is not None else ""
                    phase_s = f"{amt}{rel}"
                lines.append(f"| {w_link} | `{b.source}` | {size_s} | {txd} | {txc} | {age} | {donor} | {phase_s} |")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------


def select_top_runners_from_ledger(
    state: dict[str, Any],
    *,
    min_peak: float = 250_000.0,
    min_mult: float = 3.0,
    max_runners: int = 8,
) -> list[tuple[str, str, str]]:
    """Select top runners across Solana + EVM chains (ensuring ETH/Base/BSC inclusion when available)."""
    ll = ((state.get("dedup_state") or {}).get("learning_ledger")) or {}
    by_chain: dict[str, list[tuple[float, str, str, str]]] = defaultdict(list)
    seen_ca: set[str] = set()
    for rec in ll.values():
        if not isinstance(rec, dict):
            continue
        ca = str(rec.get("ca") or "").strip()
        ch = str(rec.get("chain") or "").strip().lower()
        sym = str(rec.get("symbol") or "").strip()
        peak = float(rec.get("peak_mcap") or 0.0)
        mult = float(rec.get("max_mult") or 0.0)
        liq = float(rec.get("liq_usd") or rec.get("entry_liq") or 0.0)
        if not ca or ch not in ("solana", "base", "bsc", "ethereum") or ca.lower() in seen_ca:
            continue
        if peak >= min_peak and mult >= min_mult and (liq <= 0 or liq >= 5_000):
            seen_ca.add(ca.lower())
            by_chain[ch].append((peak, ch, ca, sym))

    for rows in by_chain.values():
        rows.sort(key=lambda x: -x[0])

    picked: list[tuple[float, str, str, str]] = []
    # Guarantee top 1 from each available EVM chain first if max_runners >= 4, then fill by peak MC
    if max_runners >= 4:
        for evm_ch in ("ethereum", "base", "bsc"):
            if by_chain.get(evm_ch) and len(picked) < max_runners:
                picked.append(by_chain[evm_ch].pop(0))
    remaining = [row for rows in by_chain.values() for row in rows]
    remaining.sort(key=lambda x: -x[0])
    picked.extend(remaining[: max(0, max_runners - len(picked))])
    picked.sort(key=lambda x: -x[0])
    return [(ch, ca, sym) for _, ch, ca, sym in picked]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HEX // ORACLE Step-3 Insider Precision & CEX-Cluster Forensics")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_aw = sub.add_parser("audit-wallets", help="Audit D1 insiders & alpha_wallets on-chain for Precision & real donors")
    p_aw.add_argument("--max-wallets", type=int, default=35)
    p_aw.add_argument("--json-out", type=str, default="")

    p_st = sub.add_parser("scan-token", help="Deep insider & CEX-cluster scan for a single token")
    p_st.add_argument("--chain", required=True, choices=["solana", "base", "bsc", "ethereum"])
    p_st.add_argument("--ca", required=True)
    p_st.add_argument("--max-buyers", type=int, default=16)

    p_sr = sub.add_parser("scan-runners", help="Scan recent $250K+ runners from ledger for selective buyers & CEX clusters")
    p_sr.add_argument("--min-peak", type=float, default=250_000.0)
    p_sr.add_argument("--min-mult", type=float, default=3.0)
    p_sr.add_argument("--max-runners", type=int, default=6)
    p_sr.add_argument("--max-buyers", type=int, default=14)
    p_sr.add_argument("--extra", type=str, default="", help="Comma-separated chain:ca pairs")

    p_fa = sub.add_parser("full-audit", help="Run both wallet DB audit & runner cluster scan and write Obsidian report")
    p_fa.add_argument("--max-wallets", type=int, default=35)
    p_fa.add_argument("--max-runners", type=int, default=6)
    p_fa.add_argument("--max-buyers", type=int, default=14)
    p_fa.add_argument("--extra", type=str, default="")
    p_fa.add_argument("--write-obsidian", action="store_true")
    p_fa.add_argument("--out", type=str, default="")

    args = parser.parse_args(argv)
    dotenv = load_dotenv_file(REPO_ROOT / ".env")
    helius_key = get_env_var("HELIUS_API_KEY", dotenv)
    pn_token = get_env_var("PUBLICNODE_TOKEN", dotenv)
    sol_rpc_override = get_env_var("RPC_SOLANA", dotenv)

    cache = DiskCache()
    with httpx.Client(timeout=15.0) as http:
        sol_client = SolanaForensicsClient(http, cache, helius_api_key=helius_key, custom_rpc=sol_rpc_override)
        evm_client = EvmForensicsClient(http, cache, publicnode_token=pn_token, dotenv=dotenv)

        if args.cmd == "scan-token":
            sc = scan_token_forensics(args.chain, args.ca, sol_client, evm_client, http, cache, max_buyers=args.max_buyers)
            md = render_obsidian_report([], {}, [sc], [], [], has_helius=sol_client.has_helius, has_publicnode_token=bool(pn_token))
            print(md)
            return 0

        state, priv, aw = load_live_bot_database(dotenv)

        if args.cmd == "audit-wallets":
            results, summary = run_wallet_database_audit(state, priv, aw, sol_client, evm_client, max_wallets=args.max_wallets)
            print(json.dumps(summary, indent=2, ensure_ascii=False))
            for r in results:
                p = r.profile
                txd = f"{p.tx_per_day:.1f}tx/d" if (p and p.tx_per_day is not None) else "?"
                donor = f"{p.funder_kind}:{p.funder_label}" if (p and p.funder) else (p.funder_status if p else "?")
                print(f"  [{r.verdict:14s}] {r.chain:6s} {short_addr(r.wallet)} | {txd:10s} | donor={donor} | {', '.join(r.reasons[:2])}")
            if args.json_out:
                Path(args.json_out).write_text(
                    json.dumps({"summary": summary, "results": [asdict(r) for r in results]}, indent=2, ensure_ascii=False),
                    encoding="utf-8",
                )
            return 0

        if args.cmd == "scan-runners":
            runners = select_top_runners_from_ledger(state, min_peak=args.min_peak, min_mult=args.min_mult, max_runners=args.max_runners)
            if args.extra:
                for item in args.extra.split(","):
                    if ":" in item:
                        ch, ca = item.split(":", 1)
                        runners.append((ch.strip().lower(), ca.strip(), ""))
            scans = [
                scan_token_forensics(ch, ca, sol_client, evm_client, http, cache, max_buyers=args.max_buyers, symbol_hint=sym)
                for ch, ca, sym in runners
            ]
            rep_w, rep_f = find_cross_runner_insiders(scans)
            md = render_obsidian_report([], {}, scans, rep_w, rep_f, has_helius=sol_client.has_helius, has_publicnode_token=bool(pn_token))
            print(md)
            return 0

        if args.cmd == "full-audit":
            w_results, w_summary = run_wallet_database_audit(
                state, priv, aw, sol_client, evm_client, max_wallets=args.max_wallets, verbose=True
            )
            runners = select_top_runners_from_ledger(state, min_peak=250_000.0, min_mult=3.0, max_runners=args.max_runners)
            if args.extra:
                for item in args.extra.split(","):
                    if ":" in item:
                        ch, ca = item.split(":", 1)
                        runners.append((ch.strip().lower(), ca.strip(), ""))
            scans: list[TokenScanResult] = []
            for ridx, (ch, ca, sym) in enumerate(runners, 1):
                print(f"[scan-runners {ridx}/{len(runners)}] {ch} {sym or short_addr(ca)}", file=sys.stderr, flush=True)
                scans.append(
                    scan_token_forensics(ch, ca, sol_client, evm_client, http, cache, max_buyers=args.max_buyers, symbol_hint=sym)
                )
            rep_w, rep_f = find_cross_runner_insiders(scans)
            md = render_obsidian_report(
                w_results,
                w_summary,
                scans,
                rep_w,
                rep_f,
                has_helius=sol_client.has_helius,
                has_publicnode_token=bool(pn_token),
            )
            if args.write_obsidian or args.out:
                if args.out:
                    out_path = Path(args.out)
                else:
                    day_str = datetime.now(timezone.utc).strftime("%Y-%m-%d")
                    out_path = DEFAULT_VAULT / "🕵️ Форензика" / f"{day_str} — Аудит инсайдеров (Шаг 3).md"
                out_path.parent.mkdir(parents=True, exist_ok=True)
                out_path.write_text(md, encoding="utf-8")
                print(f"WROTE_REPORT: {out_path}")
            print(json.dumps({
                "wallet_summary": w_summary,
                "runners_scanned": [f"{s.symbol}({s.chain})" for s in scans],
                "repeat_wallets": len(rep_w),
                "repeat_funders": len(rep_f),
                "total_private_clusters": sum(len(s.private_clusters) for s in scans),
                "total_cex_clusters": sum(len(s.cex_clusters) for s in scans),
                "total_multi_cex_waves": sum(len(s.multi_cex_waves) for s in scans),
            }, indent=2, ensure_ascii=False))
            return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
