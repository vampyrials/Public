from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
import logging
import random
import re
import time
from typing import Any, Awaitable, Callable

import httpx
import websockets

from fomo_tracker import check_solana_rugcheck

logger = logging.getLogger("hex-oracle")

HELIUS_RPC_BASE = "https://mainnet.helius-rpc.com/"
HELIUS_WS_BASE = "wss://mainnet.helius-rpc.com/"
HELIUS_V0_TX_URL = "https://api.helius.xyz/v0/transactions"
PUMPPORTAL_WS_URL = "wss://pumpportal.fun/api/data"
DEX_ORDERS_CHAIN_URL = "https://api.dexscreener.com/orders/v1/{chain}/{address}"
DEX_ORDERS_SOLANA_URL = "https://api.dexscreener.com/orders/v1/solana/{mint}"

SYSTEM_PROGRAM = "11111111111111111111111111111111"
_SOLANA_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_EVM_HEX_ADDR_RE = re.compile(r"^0x[a-f0-9]{40}$")

SOLANA_IGNORED_MINTS: set[str] = {
    "So11111111111111111111111111111111111111112",   # WSOL
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "mSoLzYCxHdYgdzU16g5QSh3i5K3z3KZK7ytfqcJm7So",   # mSOL
    "J1toso1uCk3RLmjorhTtrVwY9HJ7X8V9yYac6Y7kGCPn",  # jitoSOL
    "bSo13r4TkiE4KumL71LsHTPpL2euBYLFx6h9HP3piy1",   # bSOL
    "7dHbWXmci3dT8UFYWYZweBLXgycu7Y3iL6trKn1Y7ARj",  # stSOL
}

BURN_ADDRESSES: set[str] = {
    "1nc1nerator11111111111111111111111111111111",
    "1111111111111111111111111111111111111111111",
}

KNOWN_AMM_AND_PROGRAMS: set[str] = {
    # Pump.fun & PumpSwap
    "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P",
    "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg",
    "Ce6TQqeHC9p8KetsN6JsjHK7UTZk7nasjjnr7XxXp9F1",
    "pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA",
    # Raydium & LaunchLab / LetsBonk
    "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",
    "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8",
    "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C",
    "GpMZbSM2GgvTKHJirzeGfMFoaZ8UR2X7F4v8vHTvxFbL",
    "CAMMCzo5YL8w4VFF8KVHrK22GGUsp5VTaW7grrKgrWqK",
    "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj",  # Raydium LaunchLab / LetsBonk
    # Meteora & Dynamic Bonding Curve (Bags / Believe)
    "LBUZKhRxPF3XUpBCjp4YzTKgLccjZhTSDM9YuVaPwxo",
    "Eo7WjKq67rjJQSZxS6z3YkapzY3eMj6Xy8X5EQVn5UaB",
    "cpamdpZCGKUy5JxQXB4dcpGPiikHawvSWAd6mEn1sGG",
    "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN",  # Meteora DBC
    # Orca / Jupiter / Aggregators & Launchpads
    "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc",
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",
    "6m2CDdhRgxpH4WjvdzxAYbGxwdGUz5MziiL5jek2kBma",  # OKX DEX Router
    "DF1ow4tspfHX9JwWJsAb9epbkA8hmpSEAtxXy1V27QBH",  # DFlow Aggregator
    "MoonCVVNZFSYkqNXP6bxHLPL6QQJiMagDL3qcqUQTrG",  # Moonshot
    "boop8hVGQGqehUK2iVEMEnMrL5RbjywRzHKBmBE7ry4",  # Boop.fun
}

KNOWN_CEX_AND_ROUTERS: set[str] = {
    "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9",  # Binance 2
    "2ojv9BAiHUrvsm9gxDe7fJSzbNZSJcxZvf8dqmWGHG8S",  # Binance 3
    "9WzDXwBbmkg8ZTbNMqUxvQRAyrZzDsGYdLVL9zYtAWWM",  # Binance
    "H8sMJSCQxfKiFTCfDR3DUMLPwcRbM61LGFJ8N4dK3WjS",  # Coinbase 1
    "2AQdpHJ2JpcEgPiATUXjQxA8QmafFegfQwSLWSprPicm",  # Coinbase 2
    "GJRs4FwHtemZ5ZE9x3FNvJ8TMwitKTh21yxdRPqn7npE",  # Coinbase Hot
    "5VCwKtCXgCJ6kit5FybXjvriW3xELsFDhYrPSqtJNmcD",  # OKX
    "AC5RDfQFmDS1deWZos921JfqscXdByf8BKHs5ACWjtW2",  # Bybit
    "FWznbcNXWQuHTawe9RxvQ2LdCENssh12dsznf4RiouN5",  # Kraken
    "BmFdpraQhkiDQE6SnfG5omcA1VwzqfXrwtNYBwWTymy6",  # KuCoin
    "u6PJ8DtQuPFnfmwHbGFULQ4u4EgjDiyYKjVEsynXq2w",   # Gate.io
    "ASTyfSima4LLAdDgoFGkgqoKowG1LZFDr9fAQrg7iaJZ",  # MEXC
    "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4",  # Jupiter
}

# Предохранитель Helius Free Tier (1M/мес => ~33K/день; держим жёсткий дневной потолок 15K)
MAX_HELIUS_DAILY_CREDITS = 15_000
_HELIUS_DAY: str = ""
_HELIUS_CREDITS_TODAY: int = 0
_DEX_PAID_LOCAL_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def get_helius_usage() -> tuple[str, int]:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return today, (_HELIUS_CREDITS_TODAY if _HELIUS_DAY == today else 0)


def restore_helius_usage(day: str, used: int) -> None:
    global _HELIUS_DAY, _HELIUS_CREDITS_TODAY
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if str(day or "").strip() == today and int(used or 0) > 0:
        if _HELIUS_DAY != today:
            _HELIUS_DAY = today
            _HELIUS_CREDITS_TODAY = 0
        _HELIUS_CREDITS_TODAY = max(_HELIUS_CREDITS_TODAY, int(used))


def has_helius_budget(cost: int = 1) -> bool:
    """Только чтение остатка дневного лимита Helius без списания."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    used = _HELIUS_CREDITS_TODAY if _HELIUS_DAY == today else 0
    return (used + max(0, int(cost))) <= MAX_HELIUS_DAILY_CREDITS


def can_spend_helius(cost: int = 1) -> bool:
    """Проверяет и резервирует дневной лимит кредитов Helius (не более 15K/сутки UTC)."""
    global _HELIUS_DAY, _HELIUS_CREDITS_TODAY
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    if _HELIUS_DAY != today:
        _HELIUS_DAY = today
        _HELIUS_CREDITS_TODAY = 0
    if (_HELIUS_CREDITS_TODAY + max(0, int(cost))) > MAX_HELIUS_DAILY_CREDITS:
        return False
    _HELIUS_CREDITS_TODAY += max(0, int(cost))
    return True


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


def _helius_rpc_url(api_key: str) -> str:
    return f"{HELIUS_RPC_BASE}?api-key={api_key.strip()}"


async def _helius_rpc_post(
    client: httpx.AsyncClient,
    api_key: str,
    payload: dict[str, Any] | list[dict[str, Any]],
    timeout: float = 6.0,
    max_retries: int = 2,
) -> Any | None:
    if not api_key:
        return None
    url = _helius_rpc_url(api_key)
    for attempt in range(1, max_retries + 2):
        try:
            r = await client.post(url, json=payload, timeout=timeout)
            if r.status_code == 200:
                return r.json()
            if r.status_code == 429 or r.status_code >= 500:
                if attempt <= max_retries:
                    wait_s = min(4.0, 0.8 * attempt)
                    raw_ra = r.headers.get("Retry-After")
                    if raw_ra:
                        try:
                            wait_s = max(0.3, min(5.0, float(raw_ra)))
                        except (TypeError, ValueError):
                            pass
                    await asyncio.sleep(wait_s)
                    continue
            return None
        except Exception as exc:
            logger.debug("Helius RPC ошибка: %s", type(exc).__name__)
            if attempt <= max_retries:
                await asyncio.sleep(min(2.5, 0.6 * attempt))
                continue
            return None
    return None


async def _helius_rpc_batch_chunked(
    client: httpx.AsyncClient,
    api_key: str,
    reqs: list[dict[str, Any]],
    chunk_size: int = 8,
    timeout: float = 7.5,
) -> list[dict[str, Any]] | None:
    if not reqs or not api_key:
        return None
    merged: list[dict[str, Any]] = []
    any_ok = False
    for i in range(0, len(reqs), chunk_size):
        chunk = reqs[i : i + chunk_size]
        resp = await _helius_rpc_post(client, api_key, chunk, timeout=timeout)
        if isinstance(resp, list):
            any_ok = True
            for it in resp:
                if isinstance(it, dict):
                    merged.append(it)
        elif isinstance(resp, dict) and resp.get("id") is not None:
            any_ok = True
            merged.append(resp)
        if i + chunk_size < len(reqs):
            await asyncio.sleep(0.15)
    return merged if any_ok else None


async def check_chain_dex_paid(
    client: httpx.AsyncClient,
    chain: str,
    address: str,
    radar_paid_cache: dict[str, float] | None = None,
) -> dict[str, Any]:
    """
    Бесплатная ($0) проверка статуса DexScreener Paid / CTO / Boosts для любой поддерживаемой сети
    (solana, base, ethereum, bsc, elysium). Использует общий 24ч кэш и локальный 5-минутный кэш.
    """
    chain_low = str(chain or "solana").strip().lower()
    clean_addr = str(address or "").strip()
    a_low = clean_addr.lower()
    cache_key = f"{chain_low}:{a_low}"
    now_ts = time.time()
    now_m = time.monotonic()

    if radar_paid_cache is not None:
        cached_ts = float(radar_paid_cache.get(cache_key) or 0.0)
        if cached_ts <= 0.0 and chain_low == "solana":
            cached_ts = float(radar_paid_cache.get(a_low) or 0.0)
        if cached_ts > 0.0 and (now_ts - cached_ts) <= 86_400.0:
            return {"is_paid": True, "is_cto": False, "boost_amount": 0}

    local_hit = _DEX_PAID_LOCAL_CACHE.get(cache_key)
    if local_hit and (now_m - local_hit[0]) <= 300.0:
        return dict(local_hit[1])

    res: dict[str, Any] = {"is_paid": False, "is_cto": False, "boost_amount": 0}
    if not clean_addr:
        return res
    if chain_low == "solana":
        if not _SOLANA_MINT_RE.match(clean_addr):
            return res
    elif not _EVM_HEX_ADDR_RE.match(a_low):
        return res

    req_addr = clean_addr if chain_low == "solana" else a_low
    try:
        r = await client.get(
            DEX_ORDERS_CHAIN_URL.format(chain=chain_low, address=req_addr),
            headers={"User-Agent": "hex-oracle/1.0", "Accept": "application/json"},
            timeout=3.5,
        )
        if r.status_code != 200:
            return res
        data = r.json()
        orders = data.get("orders") if isinstance(data, dict) else (data if isinstance(data, list) else [])
        boosts = data.get("boosts") if isinstance(data, dict) else []
        if isinstance(orders, list):
            for ord_item in orders:
                if not isinstance(ord_item, dict):
                    continue
                st = str(ord_item.get("status") or "").lower()
                tp = str(ord_item.get("type") or "")
                if st == "approved":
                    if tp == "tokenProfile":
                        res["is_paid"] = True
                    elif tp == "communityTakeover":
                        res["is_cto"] = True
        if isinstance(boosts, list):
            boost_sum = 0
            for b_item in boosts:
                if isinstance(b_item, dict):
                    boost_sum += _safe_int(b_item.get("amount") or b_item.get("totalAmount"), 0)
            res["boost_amount"] = boost_sum

        if res["is_paid"] and radar_paid_cache is not None:
            radar_paid_cache[cache_key] = now_ts
        if len(_DEX_PAID_LOCAL_CACHE) > 400:
            for old_k in list(_DEX_PAID_LOCAL_CACHE.keys())[:150]:
                _DEX_PAID_LOCAL_CACHE.pop(old_k, None)
        _DEX_PAID_LOCAL_CACHE[cache_key] = (now_m, dict(res))
    except Exception as exc:
        logger.debug("DexScreener orders/v1/%s ошибка для %s: %s", chain_low, clean_addr[:8], type(exc).__name__)
    return res


async def check_solana_dex_paid(
    client: httpx.AsyncClient,
    mint: str,
    radar_paid_cache: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Обратная совместимость: проверка DexScreener Paid / CTO / Boosts на Solana."""
    return await check_chain_dex_paid(client, "solana", mint, radar_paid_cache=radar_paid_cache)


async def fetch_solana_deep_snapshot(
    client: httpx.AsyncClient,
    mint: str,
    pair_addresses: set[str] | None,
    helius_api_key: str,
    fomo_dir: Any = None,
    sol_shadow_wallets: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    2-ступенчатый ончейн-снимок Solana-токена (RugCheck + Helius RPC):
    - детерминированно отделяет AMM-пулы/программы от живых кошельков (по owner_program_id);
    - проверяет Token-2022 токсичные расширения (PermanentDelegate, NonTransferable, высокий TransferFee);
    - определяет реального creator и точный процент у дева;
    - скрещивает с FOMO Solana кошельками и приватной базой SHADOW SOL.
    """
    clean_mint = str(mint or "").strip()
    pool_set: set[str] = set(KNOWN_AMM_AND_PROGRAMS)
    for pa in (pair_addresses or set()):
        ps = str(pa or "").strip()
        if ps:
            pool_set.add(ps)

    snap: dict[str, Any] = {
        "ok": False,
        "chain": "solana",
        "creator": "",
        "creator_pct": 0.0,
        "dev_status": "",
        "total_supply_raw": 0,
        "decimals": 6,
        "pool_pct": 0.0,
        "burn_pct": 0.0,
        "top1_pct": 0.0,
        "people_top10_pct": 0.0,
        "contracts_top": [],
        "fomo_holders": [],
        "shadow_holders": [],
        "mint_active": False,
        "freeze_active": False,
        "rugged": False,
        "danger_risks": [],
        "lp_locked_pct": None,
        "has_toxic_ext": False,
        "rugcheck_ok": False,
        "helius_ok": False,
        "toxic_reason": "",
        "top_people_holders": [],
        "people_top20_pct": 0.0,
        "total_holders": 0,
        "graph_insiders_detected": 0,
        "creator_tokens_cnt": 0,
        "insider_holders": set(),
        "insider_networks_pct": 0.0,
        "sec_text": "",
    }
    if not clean_mint or clean_mint.startswith("0x"):
        return snap

    rc_task = check_solana_rugcheck(client, clean_mint, timeout=4.5, pair_addresses=pool_set)

    use_helius = bool(helius_api_key and can_spend_helius(7))
    helius_mint_largest_task = (
        _helius_rpc_post(
            client,
            helius_api_key,
            [
                {"jsonrpc": "2.0", "id": 1, "method": "getAccountInfo", "params": [clean_mint, {"encoding": "jsonParsed"}]},
                {"jsonrpc": "2.0", "id": 2, "method": "getTokenLargestAccounts", "params": [clean_mint]},
                {"jsonrpc": "2.0", "id": 5, "method": "getAsset", "params": {"id": clean_mint}},
            ],
            timeout=5.5,
        )
        if use_helius
        else asyncio.sleep(0, result=None)
    )

    rc, hl_batch1 = await asyncio.gather(rc_task, helius_mint_largest_task)

    if isinstance(rc, dict) and rc.get("ok"):
        snap["rugcheck_ok"] = True
        snap["creator"] = str(rc.get("creator") or "").strip()
        snap["mint_active"] = bool(rc.get("mint_active"))
        snap["freeze_active"] = bool(rc.get("freeze_active"))
        snap["rugged"] = bool(rc.get("rugged"))
        snap["danger_risks"] = list(rc.get("danger_risks") or [])
        snap["lp_locked_pct"] = rc.get("lp_locked_pct")
        snap["insider_holders"] = set(rc.get("insider_holders") or set())
        snap["insider_networks_pct"] = float(rc.get("insider_networks_pct") or 0.0)
        snap["pool_pct"] = float(rc.get("pool_pct") or 0.0)
        if rc.get("top10_pct") is not None:
            snap["people_top10_pct"] = float(rc.get("top10_pct") or 0.0)
        if rc.get("top1_pct") is not None:
            snap["top1_pct"] = float(rc.get("top1_pct") or 0.0)
        snap["top_people_holders"] = list(rc.get("non_pool_holders") or [])
        snap["people_top20_pct"] = round(sum(float(x.get("pct") or 0.0) for x in snap["top_people_holders"][:20] if isinstance(x, dict)), 1)
        snap["total_holders"] = _safe_int(rc.get("total_holders"), 0)
        snap["graph_insiders_detected"] = _safe_int(rc.get("graph_insiders_detected"), 0)
        snap["creator_tokens_cnt"] = _safe_int(rc.get("creator_tokens_cnt"), 0)

    mint_info: dict[str, Any] = {}
    largest_list: list[dict[str, Any]] = []
    das_res: dict[str, Any] = {}
    if isinstance(hl_batch1, list):
        for item in hl_batch1:
            if not isinstance(item, dict):
                continue
            if item.get("id") == 1:
                val = (item.get("result") or {}).get("value") or {}
                mint_info = (((val.get("data") or {}).get("parsed") or {}).get("info") or {})
            elif item.get("id") == 2:
                largest_list = (item.get("result") or {}).get("value") or []
            elif item.get("id") == 5:
                r_das = item.get("result")
                if isinstance(r_das, dict):
                    das_res = r_das

    total_supply_raw = _safe_int(mint_info.get("supply"), 0)
    decimals = _safe_int(mint_info.get("decimals"), 6)
    if total_supply_raw > 0:
        snap["helius_ok"] = True
        snap["ok"] = bool(snap.get("rugcheck_ok") and snap.get("helius_ok"))
        snap["total_supply_raw"] = total_supply_raw
        snap["decimals"] = decimals
        mint_auth = mint_info.get("mintAuthority")
        freeze_auth = mint_info.get("freezeAuthority")
        if mint_auth and str(mint_auth).strip() not in ("", "null", "None"):
            snap["mint_active"] = True
        if freeze_auth and str(freeze_auth).strip() not in ("", "null", "None"):
            snap["freeze_active"] = True

        # Проверяем опасные расширения Token-2022
        for ext in (mint_info.get("extensions") or []):
            if not isinstance(ext, dict):
                continue
            ext_name = str(ext.get("extension") or "")
            st = ext.get("state") if isinstance(ext.get("state"), dict) else {}
            if ext_name == "permanentDelegate" and st.get("delegate"):
                snap["has_toxic_ext"] = True
                snap["toxic_reason"] = "PermanentDelegate"
                break
            if ext_name == "nonTransferable":
                snap["has_toxic_ext"] = True
                snap["toxic_reason"] = "NonTransferable"
                break
            if ext_name == "transferHook" and st.get("programId"):
                snap["has_toxic_ext"] = True
                snap["toxic_reason"] = "TransferHook"
                break
            if ext_name == "defaultAccountState" and str(st.get("state") or "").lower() == "frozen":
                snap["has_toxic_ext"] = True
                snap["toxic_reason"] = "DefaultFrozen"
                break
            if ext_name == "transferFeeConfig":
                newer = st.get("newerTransferFee") if isinstance(st.get("newerTransferFee"), dict) else {}
                older = st.get("olderTransferFee") if isinstance(st.get("olderTransferFee"), dict) else {}
                bps = max(
                    _safe_int(newer.get("transferFeeBasisPoints"), 0),
                    _safe_int(older.get("transferFeeBasisPoints"), 0),
                )
                fee_auth = str(st.get("transferFeeConfigAuthority") or "").strip()
                if bps >= 500:
                    snap["has_toxic_ext"] = True
                    snap["toxic_reason"] = f"Tax {bps / 100.0:.0f}%"
                    break
                if fee_auth and fee_auth.lower() not in ("null", "none"):
                    snap["has_toxic_ext"] = True
                    snap["toxic_reason"] = "MutableTax"
                    break

    # Резолвим ATA -> owner_pubkey -> owner_program_id через Helius batch
    ata_rows: list[tuple[str, int]] = []
    for row in largest_list[:20]:
        if not isinstance(row, dict):
            continue
        ata = str(row.get("address") or "").strip()
        amt = _safe_int(row.get("amount"), 0)
        if ata and amt > 0:
            ata_rows.append((ata, amt))

    human_by_owner: dict[str, dict[str, Any]] = {}
    contracts_map: dict[str, float] = {}
    burn_pct = 0.0
    pool_pct = 0.0

    if ata_rows and total_supply_raw > 0 and helius_api_key and can_spend_helius(3):
        ata_addrs = [a for a, _ in ata_rows]
        ata_resp = await _helius_rpc_post(
            client,
            helius_api_key,
            {"jsonrpc": "2.0", "id": 3, "method": "getMultipleAccounts", "params": [ata_addrs, {"encoding": "jsonParsed"}]},
            timeout=5.5,
        )
        ata_vals = ((ata_resp or {}).get("result") or {}).get("value") if isinstance(ata_resp, dict) else None
        ata_to_owner: dict[str, str] = {}
        unique_owners: list[str] = []
        seen_owners: set[str] = set()
        if isinstance(ata_vals, list):
            for idx, val in enumerate(ata_vals):
                if idx >= len(ata_rows) or not isinstance(val, dict):
                    continue
                ata_a = ata_rows[idx][0]
                owner_pk = str((((val.get("data") or {}).get("parsed") or {}).get("info") or {}).get("owner") or "").strip()
                if owner_pk:
                    ata_to_owner[ata_a] = owner_pk
                    if owner_pk not in seen_owners:
                        seen_owners.add(owner_pk)
                        unique_owners.append(owner_pk)

        owner_prog: dict[str, str] = {}
        if unique_owners:
            own_resp = await _helius_rpc_post(
                client,
                helius_api_key,
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "getMultipleAccounts",
                    "params": [unique_owners, {"encoding": "base64", "dataSlice": {"offset": 0, "length": 0}}],
                },
                timeout=5.5,
            )
            own_vals = ((own_resp or {}).get("result") or {}).get("value") if isinstance(own_resp, dict) else None
            if isinstance(own_vals, list):
                for idx, ov in enumerate(own_vals):
                    if idx >= len(unique_owners):
                        continue
                    opk = unique_owners[idx]
                    owner_prog[opk] = str((ov or {}).get("owner") or SYSTEM_PROGRAM) if isinstance(ov, dict) else SYSTEM_PROGRAM

        rc_insiders: set[str] = snap["insider_holders"]
        for ata_a, amt_raw in ata_rows:
            pct = (amt_raw / total_supply_raw) * 100.0
            owner_pk = ata_to_owner.get(ata_a, "")
            if not owner_pk:
                continue
            if owner_pk in BURN_ADDRESSES:
                burn_pct += pct
                continue
            prog_id = owner_prog.get(owner_pk, SYSTEM_PROGRAM)
            is_pool = (
                ata_a in pool_set
                or owner_pk in pool_set
                or prog_id in KNOWN_AMM_AND_PROGRAMS
            )
            if is_pool:
                pool_pct += pct
                continue
            if prog_id != SYSTEM_PROGRAM:
                contracts_map[owner_pk] = contracts_map.get(owner_pk, 0.0) + pct
                continue
            cur = human_by_owner.get(owner_pk)
            is_ins = owner_pk in rc_insiders
            if cur is None:
                human_by_owner[owner_pk] = {
                    "owner": owner_pk,
                    "ata": ata_a,
                    "pct": pct,
                    "insider": is_ins,
                }
            else:
                cur["pct"] += pct
                cur["insider"] = bool(cur["insider"] or is_ins)

        sorted_people = sorted(human_by_owner.values(), key=lambda x: float(x["pct"]), reverse=True)
        snap["burn_pct"] = round(burn_pct, 1)
        if pool_pct > 0.0:
            snap["pool_pct"] = round(pool_pct, 1)
        snap["top_people_holders"] = sorted_people[:20]
        snap["top1_pct"] = round(float(sorted_people[0]["pct"]), 1) if sorted_people else 0.0
        snap["people_top10_pct"] = round(sum(float(x["pct"]) for x in sorted_people[:10]), 1)
        snap["people_top20_pct"] = round(sum(float(x["pct"]) for x in sorted_people[:20]), 1)
        snap["contracts_top"] = sorted(
            ((k, round(v, 1)) for k, v in contracts_map.items()),
            key=lambda kv: kv[1],
            reverse=True,
        )[:4]

    # Если RugCheck не вернул creator (или вернул системный адрес) — берём из merged Helius DAS getAsset (id=5)
    creator = str(snap.get("creator") or "").strip()
    if creator in (SYSTEM_PROGRAM, "") or creator in BURN_ADDRESSES or creator in KNOWN_AMM_AND_PROGRAMS:
        creator = ""
        snap["creator"] = ""
    if not creator and das_res:
        creators = das_res.get("creators") or []
        auths = das_res.get("authorities") or []
        cand_c = ""
        if isinstance(creators, list) and creators and isinstance(creators[0], dict):
            cand_c = str(creators[0].get("address") or "").strip()
        elif isinstance(auths, list) and auths and isinstance(auths[0], dict):
            cand_c = str(auths[0].get("address") or "").strip()
        if cand_c and cand_c != SYSTEM_PROGRAM and cand_c not in BURN_ADDRESSES and cand_c not in KNOWN_AMM_AND_PROGRAMS:
            creator = cand_c
            snap["creator"] = creator

    # Точный баланс дева (сначала из top_people_holders, иначе 1-кредитный getTokenAccountsByOwner)
    if creator:
        c_hit = next((h for h in snap["top_people_holders"] if h.get("owner") == creator), None)
        if c_hit is not None:
            snap["creator_pct"] = round(float(c_hit.get("pct") or 0.0), 1)
        elif helius_api_key and total_supply_raw > 0:
            c_pct = await check_solana_creator_balance_pct(client, clean_mint, creator, total_supply_raw, helius_api_key)
            if c_pct is not None:
                snap["creator_pct"] = round(c_pct, 1)
        snap["dev_status"] = "holding" if float(snap["creator_pct"] or 0.0) >= 0.5 else "sold all"

    # Скрещиваем живых людей с FOMO Solana кошельками и SHADOW SOL ($0)
    fomo_list: list[tuple[str, float]] = []
    shadow_list: list[tuple[str, float, int]] = []
    fomo_owners: set[str] = set()
    by_sol = fomo_dir.by_solana if (fomo_dir is not None and getattr(fomo_dir, "by_solana", None)) else {}
    for h in snap["top_people_holders"]:
        owner_s = str(h.get("owner") or "")
        pct_f = round(float(h.get("pct") or 0.0), 1)
        f_item = by_sol.get(owner_s) if by_sol else None
        if isinstance(f_item, dict) and f_item.get("handle"):
            fomo_list.append((str(f_item["handle"]), pct_f))
            fomo_owners.add(owner_s)
        if sol_shadow_wallets:
            sw = sol_shadow_wallets.get(owner_s) or sol_shadow_wallets.get(owner_s.lower())
            if isinstance(sw, dict):
                shadow_list.append((owner_s, pct_f, len(sw.get("wins") or [])))
                fomo_owners.add(owner_s)
    snap["fomo_holders"] = fomo_list[:6]
    snap["shadow_holders"] = shadow_list[:4]
    snap["fomo_holder_owners"] = fomo_owners
    return snap


async def extract_solana_early_winner_details(
    client: httpx.AsyncClient,
    mint: str,
    helius_api_key: str,
    fomo_sol_set: set[str],
    pruned_wallets: set[str] | None = None,
) -> tuple[list[str], str, bool]:
    """
    Finds non-FOMO early human buyers (first 30m) and creator wallet on a confirmed Solana runner,
    filtering disposable <=2 tx wallets, HFT/wash bots, pruned wallets, and 0-slot Jito bundles.
    Returns (early_buyers, creator_wallet, rpc_ok).
    """
    clean_mint = str(mint or "").strip()
    if not clean_mint or clean_mint.startswith("0x") or not helius_api_key or not has_helius_budget(26):
        return [], "", False

    snap = await fetch_solana_deep_snapshot(client, clean_mint, None, helius_api_key)
    if not snap.get("ok"):
        return [], "", False

    creator = str(snap.get("creator") or "").strip()
    pruned_low = {str(w).strip().lower() for w in (pruned_wallets or set()) if w}
    candidates = [
        h
        for h in (snap.get("top_people_holders") or [])
        if isinstance(h, dict)
        and float(h.get("pct") or 0.0) >= 0.15
        and str(h.get("owner") or "")
        and str(h.get("owner") or "") not in fomo_sol_set
        and str(h.get("owner") or "").lower() not in pruned_low
        and str(h.get("owner") or "") != creator
    ][:20]
    if not candidates:
        return [], creator, True

    batch_reqs: list[dict[str, Any]] = []
    req_meta: list[tuple[str, str]] = []
    idx_id = 1
    for h in candidates:
        owner_pk = str(h.get("owner") or "").strip()
        ata_pk = str(h.get("ata") or "").strip()
        if ata_pk:
            batch_reqs.append(
                {"jsonrpc": "2.0", "id": idx_id, "method": "getSignaturesForAddress", "params": [ata_pk, {"limit": 15}]}
            )
            req_meta.append(("ata", owner_pk))
            idx_id += 1
        if owner_pk:
            batch_reqs.append(
                {"jsonrpc": "2.0", "id": idx_id, "method": "getSignaturesForAddress", "params": [owner_pk, {"limit": 100}]}
            )
            req_meta.append(("wallet", owner_pk))
            idx_id += 1

    if not batch_reqs:
        return [], creator, True
    if not can_spend_helius(min(len(batch_reqs), 20)):
        return [], creator, False
    batch_resp = await _helius_rpc_batch_chunked(client, helius_api_key, batch_reqs, chunk_size=8, timeout=7.5)
    if not isinstance(batch_resp, list):
        return [], creator, False

    by_id = {int(it.get("id") or 0): (it.get("result") or []) for it in batch_resp if isinstance(it, dict)}
    buy_slots: dict[str, int] = {}
    buy_times: dict[str, int] = {}
    bad_bots: set[str] = set()

    for pos, (kind, owner_pk) in enumerate(req_meta, 1):
        sigs = by_id.get(pos)
        if not isinstance(sigs, list) or not sigs:
            bad_bots.add(owner_pk)
            continue
        newest = sigs[0] if isinstance(sigs[0], dict) else {}
        oldest = sigs[-1] if isinstance(sigs[-1], dict) else {}
        bt_new = _safe_int(newest.get("blockTime"), 0)
        bt_old = _safe_int(oldest.get("blockTime"), 0)
        if kind == "ata":
            if len(sigs) >= 15 and bt_new > 0 and bt_old > 0 and (bt_new - bt_old) < 1800:
                bad_bots.add(owner_pk)
                continue
            slot_v = _safe_int(oldest.get("slot"), 0)
            if slot_v > 0:
                buy_slots[owner_pk] = slot_v
            if bt_old > 0:
                buy_times[owner_pk] = bt_old
        elif kind == "wallet":
            if len(sigs) <= 2:
                bad_bots.add(owner_pk)
                continue
            sig_times = [
                _safe_int(s.get("blockTime"), 0)
                for s in sigs
                if isinstance(s, dict) and _safe_int(s.get("blockTime"), 0) > 0
            ]
            if sig_times:
                t_newest = max(sig_times)
                t_oldest = min(sig_times)
                span_days = max(0.0, (t_newest - t_oldest) / 86_400.0)
                tx_per_day = (len(sigs) / span_days) if span_days >= 0.25 else 0.0
                tx_24h = sum(1 for t in sig_times if (t_newest - t) <= 86_400)
                tx_1h = sum(1 for t in sig_times if (t_newest - t) <= 3_600)
                # Spray-bot cadence filter: >=25 tx/day (100tx/<4d or 25+tx/>=0.25d), >=30 tx/24h, or >=12 tx/1h
                if (
                    (len(sigs) >= 100 and span_days < 4.0)
                    or (len(sigs) >= 25 and span_days >= 0.25 and tx_per_day >= 25.0)
                    or tx_24h >= 30
                    or tx_1h >= 12
                ):
                    bad_bots.add(owner_pk)

    if not buy_times:
        return [], creator, True
    clean_slots = {o: s for o, s in buy_slots.items() if o not in bad_bots} or buy_slots
    clean_times = {o: t for o, t in buy_times.items() if o not in bad_bots} or buy_times
    min_slot = min(clean_slots.values()) if clean_slots else 0
    ref_ts = min(clean_times.values())
    slot0_owners = {o for o, s in clean_slots.items() if min_slot > 0 and (s - min_slot) <= 1}
    if len(slot0_owners) >= 3:
        bad_bots.update(slot0_owners)

    out: list[str] = []
    for h in candidates:
        o_pk = str(h.get("owner") or "").strip()
        if not o_pk or o_pk in bad_bots:
            continue
        bt = buy_times.get(o_pk, 0)
        if bt > 0 and (bt - ref_ts) <= 1800:
            out.append(o_pk)
    return out, creator, True


async def extract_solana_early_winner_buyers(
    client: httpx.AsyncClient,
    mint: str,
    helius_api_key: str,
    fomo_sol_set: set[str],
) -> list[str]:
    """Backwards-compatible wrapper returning only early buyer owner addresses."""
    owners, _, _ = await extract_solana_early_winner_details(client, mint, helius_api_key, fomo_sol_set)
    return owners


async def detect_solana_bundles(
    client: httpx.AsyncClient,
    mint: str,
    snap: dict[str, Any],
    helius_api_key: str,
    pair_created_ms: float | None = None,
    early_stop_pct: float = 35.0,
) -> dict[str, Any]:
    """
    Детектор бандлов, свежих кошельков и ранних инсайдеров на Solana (Helius batch RPC + v0/transactions):
    1) Покупки топ-8 людей в одном слоте / +-2 слотах (Jito-бандлы);
    2) Общий фандер (>=2 топ-холдеров получили SOL от одного кошелька, исключая известные CEX/роутеры);
    3) Прямое финансирование от дева ('от дева');
    4) Свежие одноразовые кошельки (1..6 транз, возраст <72ч) и ранние инсайдеры (<=120с от старта).
    """
    res: dict[str, Any] = {
        "checked": False,
        "funder_checked": False,
        "pct": 0.0,
        "wallets": 0,
        "same_slot_buyers": 0,
        "reasons": [],
        "fresh_pct": 0.0,
        "fresh_wallets": 0,
        "early_insiders_pct": 0.0,
        "early_insiders_cnt": 0,
    }
    if not snap or not snap.get("ok"):
        return res

    people = [
        h
        for h in (snap.get("top_people_holders") or [])
        if isinstance(h, dict) and float(h.get("pct") or 0.0) >= 0.3
    ]
    if not people:
        return res

    # Exclude known FOMO whales from bundle suspicion
    fomo_owners_set = {str(o) for o in (snap.get("fomo_holder_owners") or set()) if o}
    non_fomo_people = [h for h in people if str(h.get("owner") or "") not in fomo_owners_set]
    top20 = non_fomo_people[:20]
    creator = str(snap.get("creator") or "").strip()
    bundled_owners: set[str] = {
        str(h.get("owner") or "")
        for h in people
        if h.get("insider") and h.get("owner")
    }
    reasons: list[str] = []
    if bundled_owners:
        reasons.append("insiders")

    # 0. Бесплатный ($0) детектор ферм равных долей (сибилы с одинаковыми пакетами, в т.ч. 0.35-0.7% дробление)
    farm_cands = [
        (str(h.get("owner") or ""), float(h.get("pct") or 0.0))
        for h in non_fomo_people[:20]
        if str(h.get("owner") or "") and float(h.get("pct") or 0.0) >= 0.35
    ]
    if len(farm_cands) >= 3:
        farm_cands.sort(key=lambda x: x[1])
        i_f = 0
        while i_f < len(farm_cands):
            base_pct = farm_cands[i_f][1]
            cluster = [farm_cands[i_f]]
            j_f = i_f + 1
            while j_f < len(farm_cands) and (farm_cands[j_f][1] - base_pct) <= max(0.08 * base_pct, 0.05):
                cluster.append(farm_cands[j_f])
                j_f += 1
            cl_sum = sum(x[1] for x in cluster)
            if (len(cluster) >= 4 and cl_sum >= 3.5) or (len(cluster) >= 3 and base_pct >= 0.8 and cl_sum >= 4.5):
                for o_pk, _ in cluster:
                    bundled_owners.add(o_pk)
                if "equal-slice farm" not in reasons:
                    reasons.append("equal-slice farm")
                i_f = j_f
            else:
                i_f += 1

    fresh_owners: set[str] = set()
    early_owners: set[str] = set()

    if helius_api_key and top20 and can_spend_helius(len(top20) * 2):
        batch_reqs: list[dict[str, Any]] = []
        req_meta: list[tuple[str, str]] = []  # (kind: "ata"|"wallet", owner)
        idx_id = 1
        for h in top20:
            owner_pk = str(h.get("owner") or "").strip()
            ata_pk = str(h.get("ata") or "").strip()
            if ata_pk:
                batch_reqs.append(
                    {"jsonrpc": "2.0", "id": idx_id, "method": "getSignaturesForAddress", "params": [ata_pk, {"limit": 40}]}
                )
                req_meta.append(("ata", owner_pk))
                idx_id += 1
            if owner_pk:
                batch_reqs.append(
                    {"jsonrpc": "2.0", "id": idx_id, "method": "getSignaturesForAddress", "params": [owner_pk, {"limit": 40}]}
                )
                req_meta.append(("wallet", owner_pk))
                idx_id += 1

        # Item #18: Parallelize Helius RPC chunks concurrently (Sem 3) instead of serial sleeps!
        chunks_b = [batch_reqs[i : i + 10] for i in range(0, len(batch_reqs), 10)]
        sem_b = asyncio.Semaphore(3)

        async def _run_chunk(ck: list[dict[str, Any]]) -> list[Any]:
            async with sem_b:
                r_ck = await _helius_rpc_post(client, helius_api_key, ck, timeout=4.5)
                return r_ck if isinstance(r_ck, list) else []

        chunk_results = await asyncio.gather(*(_run_chunk(ck) for ck in chunks_b), return_exceptions=True)
        batch_resp: list[Any] = []
        for cr in chunk_results:
            if isinstance(cr, list):
                batch_resp.extend(cr)
        buy_slots: dict[str, int] = {}
        buy_times: dict[str, int] = {}
        funding_sigs: list[tuple[str, str]] = []  # (sig, owner_pk)
        now_ts = time.time()

        if batch_resp:
            res["checked"] = True
            by_id = {int(it.get("id") or 0): (it.get("result") or []) for it in batch_resp if isinstance(it, dict)}
            for pos, (kind, owner_pk) in enumerate(req_meta, 1):
                sigs = by_id.get(pos)
                if not isinstance(sigs, list) or not sigs:
                    continue
                oldest = sigs[-1]
                if not isinstance(oldest, dict):
                    continue
                if kind == "ata":
                    if len(sigs) < 40:
                        slot_v = _safe_int(oldest.get("slot"), 0)
                        bt_v = _safe_int(oldest.get("blockTime"), 0)
                        if slot_v > 0:
                            buy_slots[owner_pk] = slot_v
                        if bt_v > 0:
                            buy_times[owner_pk] = bt_v
                elif kind == "wallet":
                    bt_old = _safe_int(oldest.get("blockTime"), 0)
                    if 1 <= len(sigs) <= 6 and bt_old > 0 and (now_ts - bt_old) <= 72 * 3600.0:
                        fresh_owners.add(owner_pk)
                    if 1 <= len(sigs) < 40 and len(funding_sigs) < 12:
                        sig_s = str(oldest.get("signature") or "").strip()
                        if sig_s:
                            funding_sigs.append((sig_s, owner_pk))

        # 1. Same-slot near launch (<=2 slots from earliest observed launch slot)
        if len(buy_slots) >= 2:
            min_slot = min(buy_slots.values())
            same_slot_set = {o1 for o1, s1 in buy_slots.items() if (s1 - min_slot) <= 2}
            res["same_slot_buyers"] = len(same_slot_set)
            if len(same_slot_set) >= 2:
                bundled_owners.update(same_slot_set)
                if "same slot" not in reasons:
                    reasons.append("same slot")

        # 2. Early insiders (<=120s from actual token launch, avoiding post-migration pairCreatedAt bias)
        if buy_times:
            min_bt = min(buy_times.values())
            if pair_created_ms and pair_created_ms > 0:
                pair_s = int(pair_created_ms / 1000.0)
                ref_t = min_bt if min_bt < (pair_s - 60) else min(min_bt, pair_s)
            else:
                ref_t = min_bt
            for o_pk, bt_v in buy_times.items():
                if 0 <= (bt_v - ref_t) <= 120:
                    early_owners.add(o_pk)

        # 3. Общий фандер / прямое финансирование от дева через v0/transactions
        # Если RugCheck инсайдеры + однослотовые уже превышают порог блокировки, экономим 100 кредитов v0/transactions!
        pct_map_pre = {str(h.get("owner") or ""): float(h.get("pct") or 0.0) for h in people}
        prelim_pct = sum(pct_map_pre.get(o, 0.0) for o in bundled_owners)
        if funding_sigs and prelim_pct < early_stop_pct and can_spend_helius(100):
            try:
                rv = await client.post(
                    f"{HELIUS_V0_TX_URL}?api-key={helius_api_key.strip()}",
                    json={"transactions": [s for s, _ in funding_sigs]},
                    timeout=4.0,
                )
                if rv.status_code == 200:
                    res["funder_checked"] = True
                    txs_v0 = rv.json()
                    if not isinstance(txs_v0, list):
                        txs_v0 = []
                    sig_to_owner = {s: o for s, o in funding_sigs}
                    funder_groups: dict[str, set[str]] = {}
                    for tx in txs_v0:
                        if not isinstance(tx, dict):
                            continue
                        sig_tx = str(tx.get("signature") or "").strip()
                        target_owner = sig_to_owner.get(sig_tx, "")
                        if not target_owner:
                            continue
                        funder_found = ""
                        for nt in (tx.get("nativeTransfers") or []):
                            if not isinstance(nt, dict):
                                continue
                            if (
                                str(nt.get("toUserAccount") or "") == target_owner
                                and _safe_int(nt.get("amount"), 0) >= 5_000_000
                                and str(nt.get("fromUserAccount") or "") not in ("", target_owner)
                            ):
                                funder_found = str(nt.get("fromUserAccount") or "").strip()
                                break
                        if not funder_found:
                            fp = str(tx.get("feePayer") or "").strip()
                            if fp and fp != target_owner:
                                funder_found = fp
                        if not funder_found:
                            continue
                        if creator and funder_found == creator:
                            bundled_owners.add(target_owner)
                            if "from dev" not in reasons:
                                reasons.append("from dev")
                        elif funder_found not in KNOWN_CEX_AND_ROUTERS:
                            funder_groups.setdefault(funder_found, set()).add(target_owner)

                    for _, grp_owners in funder_groups.items():
                        if len(grp_owners) >= 2:
                            bundled_owners.update(grp_owners)
                            if "shared funder" not in reasons:
                                reasons.append("shared funder")
            except Exception as exc:
                logger.debug("Helius v0/transactions ошибка: %s", type(exc).__name__)

    pct_by_owner = {str(h.get("owner") or ""): float(h.get("pct") or 0.0) for h in people}
    bundled_pct = sum(pct_by_owner.get(o, 0.0) for o in bundled_owners)
    fresh_pct = sum(pct_by_owner.get(o, 0.0) for o in fresh_owners)
    early_pct = sum(pct_by_owner.get(o, 0.0) for o in early_owners)

    res["pct"] = round(bundled_pct, 1)
    res["wallets"] = len([o for o in bundled_owners if o in pct_by_owner])
    res["reasons"] = reasons[:3]
    res["fresh_pct"] = round(fresh_pct, 1)
    res["fresh_wallets"] = len(fresh_owners)
    res["early_insiders_pct"] = round(early_pct, 1)
    res["early_insiders_cnt"] = len(early_owners)
    return res


async def check_solana_creator_balance_pct(
    client: httpx.AsyncClient,
    mint: str,
    creator: str,
    total_supply_raw: int,
    helius_api_key: str,
) -> float | None:
    """1-кредитный Helius RPC запрос точного баланса дева в % от total_supply."""
    clean_mint = str(mint or "").strip()
    clean_creator = str(creator or "").strip()
    if (
        not helius_api_key
        or not clean_mint
        or not clean_creator
        or total_supply_raw <= 0
        or not can_spend_helius(1)
    ):
        return None
    resp = await _helius_rpc_post(
        client,
        helius_api_key,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTokenAccountsByOwner",
            "params": [clean_creator, {"mint": clean_mint}, {"encoding": "jsonParsed"}],
        },
        timeout=4.5,
    )
    vals = ((resp or {}).get("result") or {}).get("value") if isinstance(resp, dict) else None
    if not isinstance(vals, list):
        return None
    bal_raw = 0
    for acc in vals:
        if not isinstance(acc, dict):
            continue
        ta = (((acc.get("data") or {}).get("parsed") or {}).get("info") or {}).get("tokenAmount") or {}
        bal_raw += _safe_int(ta.get("amount"), 0)
    return (bal_raw / float(total_supply_raw)) * 100.0


async def run_pumpportal_ws_loop(
    stop_event: asyncio.Event,
    on_migration: Callable[[dict[str, Any]], Awaitable[None]],
) -> None:
    """
    0-кредитный ($0) живой WebSocket поток миграций Pump.fun -> PumpSwap/Raydium.
    Слушает subscribeMigration и передаёт валидные события в фоновый фильтр-конвейер.
    """
    backoff = 3.0
    consecutive_errors = 0
    inflight: set[asyncio.Task[Any]] = set()
    sem = asyncio.Semaphore(6)

    async def _dispatch(ev: dict[str, Any]) -> None:
        async with sem:
            try:
                await on_migration(ev)
            except Exception as exc:
                logger.debug("PumpPortal migration handler error: %s", type(exc).__name__)

    try:
        while not stop_event.is_set():
            try:
                async with websockets.connect(
                    PUMPPORTAL_WS_URL,
                    open_timeout=15,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=1_048_576,
                ) as ws:
                    await ws.send(json.dumps({"method": "subscribeMigration"}))
                    logger.info("⚡ Подключён живой PumpPortal WS (subscribeMigration)")
                    backoff = 3.0
                    consecutive_errors = 0
                    while not stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            continue
                        if not raw:
                            continue
                        try:
                            payload = json.loads(raw)
                        except Exception:
                            continue
                        if not isinstance(payload, dict):
                            continue
                        mint = str(payload.get("mint") or "").strip()
                        if not mint or not _SOLANA_MINT_RE.match(mint) or mint in SOLANA_IGNORED_MINTS:
                            continue
                        task = asyncio.create_task(_dispatch(payload))
                        inflight.add(task)
                        task.add_done_callback(inflight.discard)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if stop_event.is_set():
                    break
                consecutive_errors += 1
                wait_s = backoff * random.uniform(0.85, 1.15)
                logger.warning(
                    "PumpPortal WS отключён (#%d, повтор через %.0fс): %s",
                    consecutive_errors,
                    wait_s,
                    type(exc).__name__,
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    pass
                backoff = min(30.0, backoff * 1.8)
    finally:
        for t in list(inflight):
            t.cancel()
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)


_SOL_STABLE_MINTS: set[str] = {
    "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v",  # USDC
    "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB",  # USDT
    "USD1ttGY1N17NEEHLmELoaybftRBUSErhqYiQzvEmuB",   # USD1
}


def parse_solana_wallet_buy_tx(
    tx_result: dict[str, Any],
    wallet_pubkey: str,
    sol_usd_ref: float = 180.0,
) -> dict[str, Any] | None:
    """
    Парсит jsonParsed-ответ getTransaction и извлекает чистую покупку SPL-токена кошельком wallet_pubkey.
    Отсекает пыль (< 0.4 SOL и < $60 стейблами) и арбитраж/обратный слив в той же транзакции.
    """
    if not isinstance(tx_result, dict) or not wallet_pubkey:
        return None
    meta = tx_result.get("meta")
    if not isinstance(meta, dict) or meta.get("err") is not None:
        return None

    tx_obj = tx_result.get("transaction") or {}
    msg = tx_obj.get("message") if isinstance(tx_obj, dict) else {}
    acct_keys_raw = msg.get("accountKeys") if isinstance(msg, dict) else []
    acct_keys: list[str] = []
    for ak in acct_keys_raw or []:
        if isinstance(ak, dict):
            acct_keys.append(str(ak.get("pubkey") or "").strip())
        elif isinstance(ak, str):
            acct_keys.append(ak.strip())
    loaded = meta.get("loadedAddresses")
    if isinstance(loaded, dict):
        for lk in (loaded.get("writable") or []) + (loaded.get("readonly") or []):
            if isinstance(lk, str) and lk.strip():
                acct_keys.append(lk.strip())

    sol_spent = 0.0
    if wallet_pubkey in acct_keys:
        w_idx = acct_keys.index(wallet_pubkey)
        pre_bals = meta.get("preBalances") or []
        post_bals = meta.get("postBalances") or []
        if w_idx < len(pre_bals) and w_idx < len(post_bals):
            lamports_diff = _safe_int(pre_bals[w_idx], 0) - _safe_int(post_bals[w_idx], 0)
            if lamports_diff > 5_000_000:
                sol_spent = lamports_diff / 1_000_000_000.0

    pre_map: dict[str, float] = {}
    post_map: dict[str, float] = {}
    for b_list, target_map in (
        (meta.get("preTokenBalances") or [], pre_map),
        (meta.get("postTokenBalances") or [], post_map),
    ):
        for row in b_list:
            if not isinstance(row, dict):
                continue
            if str(row.get("owner") or "").strip() != wallet_pubkey:
                continue
            mint_s = str(row.get("mint") or "").strip()
            if not mint_s:
                continue
            ui_tok = row.get("uiTokenAmount") or {}
            ui_raw = ui_tok.get("uiAmount")
            if ui_raw is None:
                ui_raw = ui_tok.get("uiAmountString")
            ui_amt = _safe_float(ui_raw, 0.0)
            target_map[mint_s] = target_map.get(mint_s, 0.0) + ui_amt

    wsol_mint = "So11111111111111111111111111111111111111112"
    wsol_delta = pre_map.get(wsol_mint, 0.0) - post_map.get(wsol_mint, 0.0)
    if wsol_delta > 0.05:
        sol_spent = max(sol_spent, wsol_delta)

    stable_spent = 0.0
    for st_m in _SOL_STABLE_MINTS:
        diff_st = pre_map.get(st_m, 0.0) - post_map.get(st_m, 0.0)
        if diff_st > 0.0:
            stable_spent += diff_st

    if sol_spent < 0.4 and stable_spent < 60.0:
        return None

    bought_mint = ""
    bought_delta = 0.0
    for mint_s, post_u in post_map.items():
        if mint_s in SOLANA_IGNORED_MINTS or mint_s in _SOL_STABLE_MINTS:
            continue
        if not _SOLANA_MINT_RE.match(mint_s):
            continue
        pre_u = pre_map.get(mint_s, 0.0)
        delta_u = post_u - pre_u
        if delta_u <= 0.0:
            continue
        if pre_u > 0.0 and delta_u < pre_u * 0.05:
            continue
        if delta_u > bought_delta:
            bought_delta = delta_u
            bought_mint = mint_s

    if not bought_mint:
        return None

    usd_est = round((sol_spent * sol_usd_ref) + stable_spent, 1)
    if usd_est < 60.0 or usd_est > 500_000.0:
        return None

    return {
        "mint": bought_mint,
        "token_amount": bought_delta,
        "sol_spent": round(sol_spent, 3),
        "stable_spent": round(stable_spent, 1),
        "usd_est": usd_est,
    }


def parse_solana_wallet_sell_tx(
    tx_result: dict[str, Any],
    wallet_pubkey: str,
    sol_usd_ref: float = 180.0,
) -> dict[str, Any] | None:
    """
    Парсит jsonParsed-ответ getTransaction и извлекает реальную продажу SPL-токена кошельком wallet_pubkey.
    Отсекает пыльные подрезки (< 25% баланса) и мелкие продажи (< 0.4 SOL и < $60 стейблами, или < $150 итого).
    """
    if not isinstance(tx_result, dict) or not wallet_pubkey:
        return None
    meta = tx_result.get("meta")
    if not isinstance(meta, dict) or meta.get("err") is not None:
        return None

    tx_obj = tx_result.get("transaction") or {}
    msg = tx_obj.get("message") if isinstance(tx_obj, dict) else {}
    acct_keys_raw = msg.get("accountKeys") if isinstance(msg, dict) else []
    acct_keys: list[str] = []
    for ak in acct_keys_raw or []:
        if isinstance(ak, dict):
            acct_keys.append(str(ak.get("pubkey") or "").strip())
        elif isinstance(ak, str):
            acct_keys.append(ak.strip())
    loaded = meta.get("loadedAddresses")
    if isinstance(loaded, dict):
        for lk in (loaded.get("writable") or []) + (loaded.get("readonly") or []):
            if isinstance(lk, str) and lk.strip():
                acct_keys.append(lk.strip())

    sol_received = 0.0
    if wallet_pubkey in acct_keys:
        w_idx = acct_keys.index(wallet_pubkey)
        pre_bals = meta.get("preBalances") or []
        post_bals = meta.get("postBalances") or []
        if w_idx < len(pre_bals) and w_idx < len(post_bals):
            lamports_diff = _safe_int(post_bals[w_idx], 0) - _safe_int(pre_bals[w_idx], 0)
            if lamports_diff > 5_000_000:
                sol_received = lamports_diff / 1_000_000_000.0

    pre_map: dict[str, float] = {}
    post_map: dict[str, float] = {}
    for b_list, target_map in (
        (meta.get("preTokenBalances") or [], pre_map),
        (meta.get("postTokenBalances") or [], post_map),
    ):
        for row in b_list:
            if not isinstance(row, dict):
                continue
            if str(row.get("owner") or "").strip() != wallet_pubkey:
                continue
            mint_s = str(row.get("mint") or "").strip()
            if not mint_s:
                continue
            ui_tok = row.get("uiTokenAmount") or {}
            ui_raw = ui_tok.get("uiAmount")
            if ui_raw is None:
                ui_raw = ui_tok.get("uiAmountString")
            ui_amt = _safe_float(ui_raw, 0.0)
            target_map[mint_s] = target_map.get(mint_s, 0.0) + ui_amt

    wsol_mint = "So11111111111111111111111111111111111111112"
    wsol_delta = post_map.get(wsol_mint, 0.0) - pre_map.get(wsol_mint, 0.0)
    if wsol_delta > 0.05:
        sol_received = max(sol_received, wsol_delta)

    stable_received = 0.0
    for st_m in _SOL_STABLE_MINTS:
        diff_st = post_map.get(st_m, 0.0) - pre_map.get(st_m, 0.0)
        if diff_st > 0.0:
            stable_received += diff_st

    if sol_received < 0.4 and stable_received < 60.0:
        return None

    sold_mint = ""
    sold_delta = 0.0
    sold_pre = 0.0
    sold_post = 0.0
    for mint_s, pre_u in pre_map.items():
        if pre_u <= 0.0:
            continue
        if mint_s in SOLANA_IGNORED_MINTS or mint_s in _SOL_STABLE_MINTS:
            continue
        if not _SOLANA_MINT_RE.match(mint_s):
            continue
        post_u = post_map.get(mint_s, 0.0)
        delta_u = pre_u - post_u
        if delta_u <= 0.0:
            continue
        if delta_u < pre_u * 0.25:
            continue
        if delta_u > sold_delta:
            sold_delta = delta_u
            sold_mint = mint_s
            sold_pre = pre_u
            sold_post = post_u

    if not sold_mint:
        return None

    usd_est = round((sol_received * sol_usd_ref) + stable_received, 1)
    if usd_est < 150.0 or usd_est > 500_000.0:
        return None

    sold_pct = round(min(100.0, (sold_delta / sold_pre) * 100.0), 1) if sold_pre > 0 else 100.0
    remaining_pct = round(max(0.0, (sold_post / sold_pre) * 100.0), 1) if sold_pre > 0 else 0.0

    return {
        "side": "sell",
        "mint": sold_mint,
        "token_amount": sold_delta,
        "sol_received": round(sol_received, 3),
        "stable_received": round(stable_received, 1),
        "usd_est": usd_est,
        "sold_pct": sold_pct,
        "remaining_pct": remaining_pct,
    }


def parse_solana_wallet_token_transfer_out_tx(
    tx_result: dict[str, Any],
    wallet_pubkey: str,
    tracked_mints: set[str],
) -> dict[str, Any] | None:
    """
    Detects stealth SPL token transfers out of a tracked lead wallet without a DEX swap
    (e.g. moving >= 50% of a tracked bag to a fresh burner wallet to dump later).
    """
    if not isinstance(tx_result, dict) or not wallet_pubkey or not tracked_mints:
        return None
    meta = tx_result.get("meta")
    if not isinstance(meta, dict) or meta.get("err") is not None:
        return None
    log_msgs = meta.get("logMessages") or []
    if any(isinstance(ln, str) and any(prog in ln for prog in KNOWN_AMM_AND_PROGRAMS) for ln in log_msgs):
        return None

    norm_mints = {str(m or "").strip().lower() for m in tracked_mints if m}
    if not norm_mints:
        return None

    pre_self: dict[str, float] = {}
    post_self: dict[str, float] = {}
    pre_other: dict[tuple[str, str], float] = {}
    post_other: dict[tuple[str, str], float] = {}
    mint_canonical: dict[str, str] = {}

    for b_list, self_map, other_map in (
        (meta.get("preTokenBalances") or [], pre_self, pre_other),
        (meta.get("postTokenBalances") or [], post_self, post_other),
    ):
        for row in b_list:
            if not isinstance(row, dict):
                continue
            mint_s = str(row.get("mint") or "").strip()
            mint_low = mint_s.lower()
            if mint_low not in norm_mints:
                continue
            owner_s = str(row.get("owner") or "").strip()
            if not owner_s:
                continue
            ui_tok = row.get("uiTokenAmount") or {}
            ui_raw = ui_tok.get("uiAmount")
            if ui_raw is None:
                ui_raw = ui_tok.get("uiAmountString")
            ui_amt = _safe_float(ui_raw, 0.0)
            mint_canonical[mint_low] = mint_s
            if owner_s == wallet_pubkey:
                self_map[mint_low] = self_map.get(mint_low, 0.0) + ui_amt
            elif owner_s not in BURN_ADDRESSES:
                ok = (mint_low, owner_s)
                other_map[ok] = other_map.get(ok, 0.0) + ui_amt

    for mint_low, pre_u in pre_self.items():
        if pre_u <= 0.0:
            continue
        post_u = post_self.get(mint_low, 0.0)
        delta_u = pre_u - post_u
        if delta_u < pre_u * 0.50:
            continue
        other_received = any(
            m_k == mint_low and (p_val - pre_other.get((m_k, o_k), 0.0)) > 0.0
            for (m_k, o_k), p_val in post_other.items()
        )
        if not other_received:
            continue
        return {
            "side": "transfer_out",
            "mint": mint_canonical.get(mint_low, mint_low),
            "token_amount": delta_u,
            "moved_pct": round(min(100.0, (delta_u / pre_u) * 100.0), 1),
        }
    return None


_SOL_DEV_LAUNCH_LOG_MARKERS: tuple[str, ...] = (
    "InitializeMint",
    "initializeMint",
    "Instruction: Create",
)


def parse_solana_dev_launch_tx(
    tx_result: dict[str, Any],
    dev_wallet: str,
) -> dict[str, Any] | None:
    """
    Определяет создание нового SPL-токена проверенным Winner-девом (даже при 0 SOL dev-buy).
    Проверяет, что dev_wallet является signer или fee-payer (accountKeys[0]), и извлекает новый mint
    из initializeMint/initializeMint2 (внешних и внутренних инструкций) или fallback Pump.fun Create.
    """
    if not isinstance(tx_result, dict) or not dev_wallet:
        return None
    meta = tx_result.get("meta")
    if not isinstance(meta, dict) or meta.get("err") is not None:
        return None

    tx_obj = tx_result.get("transaction") or {}
    msg = tx_obj.get("message") if isinstance(tx_obj, dict) else {}
    acct_keys_raw = msg.get("accountKeys") if isinstance(msg, dict) else []
    acct_keys: list[str] = []
    dev_is_signer = False
    dev_idx = -1
    for idx, ak in enumerate(acct_keys_raw or []):
        if isinstance(ak, dict):
            pk = str(ak.get("pubkey") or "").strip()
            signer_flag = bool(ak.get("signer"))
        elif isinstance(ak, str):
            pk = ak.strip()
            signer_flag = False
        else:
            continue
        acct_keys.append(pk)
        if pk == dev_wallet:
            dev_idx = idx
            if idx == 0 or signer_flag:
                dev_is_signer = True
    if not dev_is_signer:
        return None

    def _valid_new_mint(cand: str) -> bool:
        return bool(
            cand
            and _SOLANA_MINT_RE.match(cand)
            and cand not in SOLANA_IGNORED_MINTS
            and cand not in _SOL_STABLE_MINTS
        )

    new_mint = ""
    all_ixs: list[dict[str, Any]] = []
    top_ixs = msg.get("instructions") if isinstance(msg, dict) else []
    if isinstance(top_ixs, list):
        all_ixs.extend(ix for ix in top_ixs if isinstance(ix, dict))
    inner_groups = meta.get("innerInstructions") or []
    if isinstance(inner_groups, list):
        for grp in inner_groups:
            if isinstance(grp, dict) and isinstance(grp.get("instructions"), list):
                all_ixs.extend(ix for ix in grp["instructions"] if isinstance(ix, dict))

    for ix in all_ixs:
        parsed_ix = ix.get("parsed")
        if not isinstance(parsed_ix, dict):
            continue
        ix_type = str(parsed_ix.get("type") or "").strip()
        if ix_type in ("initializeMint", "initializeMint2"):
            info = parsed_ix.get("info") if isinstance(parsed_ix.get("info"), dict) else {}
            cand = str(info.get("mint") or "").strip()
            if _valid_new_mint(cand):
                new_mint = cand
                break

    if not new_mint:
        log_msgs = meta.get("logMessages") or []
        is_pump_create = any(
            isinstance(ln, str)
            and (
                ln.strip().endswith("Instruction: Create")
                or ln.strip().endswith("Instruction: CreateV2")
            )
            for ln in log_msgs
        )
        if is_pump_create:
            pre_mints = {
                str(r.get("mint") or "").strip()
                for r in (meta.get("preTokenBalances") or [])
                if isinstance(r, dict)
            }
            cands: list[tuple[int, float, str]] = []
            for r in (meta.get("postTokenBalances") or []):
                if not isinstance(r, dict):
                    continue
                cand = str(r.get("mint") or "").strip()
                if cand in pre_mints or not _valid_new_mint(cand):
                    continue
                ui_amt = _safe_float(((r.get("uiTokenAmount") or {}).get("uiAmount")), 0.0)
                cands.append((1 if cand.endswith("pump") else 0, ui_amt, cand))
            if cands:
                cands.sort(reverse=True)
                new_mint = cands[0][2]

    if not new_mint:
        return None

    dev_buy_sol = 0.0
    if dev_idx >= 0:
        pre_bals = meta.get("preBalances") or []
        post_bals = meta.get("postBalances") or []
        if dev_idx < len(pre_bals) and dev_idx < len(post_bals):
            lamports_diff = _safe_int(pre_bals[dev_idx], 0) - _safe_int(post_bals[dev_idx], 0)
            if lamports_diff > 5_000_000:
                dev_buy_sol = lamports_diff / 1_000_000_000.0

    return {
        "side": "dev_launch",
        "mint": new_mint,
        "dev_buy_sol": round(max(0.0, dev_buy_sol), 3),
    }


def _is_clean_sol_transfer_logs(logs: list[Any]) -> bool:
    """True if logs look like a pure SystemProgram SOL transfer (no AMM/SPL token churn)."""
    if not isinstance(logs, list) or not (1 <= len(logs) <= 10):
        return False
    has_sys = False
    for ln in logs:
        if not isinstance(ln, str):
            continue
        if (
            "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA" in ln
            or "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb" in ln
            or any(prog in ln for prog in KNOWN_AMM_AND_PROGRAMS)
        ):
            return False
        if f"{SYSTEM_PROGRAM} invoke" in ln:
            has_sys = True
    return has_sys


def parse_solana_funding_hop_tx(
    tx_result: dict[str, Any],
    parent_wallet: str,
    min_sol: float = 0.25,
    max_sol: float = 25.0,
    max_dest_pre_sol: float = 0.05,
) -> dict[str, Any] | None:
    """
    Detects a clean SOL funding hop (parent_wallet -> fresh child wallet) without any AMM swap:
    - parent_wallet must be signer/fee-payer;
    - rejects dispersers/airdrops (>3 distinct recipients in the same tx);
    - destination must be a valid non-CEX, non-program wallet with pre-balance <= max_dest_pre_sol.
    """
    if not isinstance(tx_result, dict) or not parent_wallet:
        return None
    meta = tx_result.get("meta")
    if not isinstance(meta, dict) or meta.get("err") is not None:
        return None
    log_msgs = meta.get("logMessages") or []
    if any(isinstance(ln, str) and any(prog in ln for prog in KNOWN_AMM_AND_PROGRAMS) for ln in log_msgs):
        return None

    tx_obj = tx_result.get("transaction") or {}
    msg = tx_obj.get("message") if isinstance(tx_obj, dict) else {}
    acct_keys_raw = msg.get("accountKeys") if isinstance(msg, dict) else []
    acct_keys: list[str] = []
    parent_is_signer = False
    for idx, ak in enumerate(acct_keys_raw or []):
        if isinstance(ak, dict):
            pk = str(ak.get("pubkey") or "").strip()
            signer_flag = bool(ak.get("signer"))
        elif isinstance(ak, str):
            pk = ak.strip()
            signer_flag = False
        else:
            continue
        acct_keys.append(pk)
        if pk == parent_wallet and (idx == 0 or signer_flag):
            parent_is_signer = True
    if not parent_is_signer:
        return None

    all_ixs: list[dict[str, Any]] = []
    top_ixs = msg.get("instructions") if isinstance(msg, dict) else []
    if isinstance(top_ixs, list):
        all_ixs.extend(ix for ix in top_ixs if isinstance(ix, dict))
    for grp in (meta.get("innerInstructions") or []):
        if isinstance(grp, dict) and isinstance(grp.get("instructions"), list):
            all_ixs.extend(ix for ix in grp["instructions"] if isinstance(ix, dict))

    min_lamports = int(max(0.05, float(min_sol)) * 1_000_000_000)
    max_lamports = int(max(float(min_sol), float(max_sol)) * 1_000_000_000)
    max_pre_lamports = int(max(0.0, float(max_dest_pre_sol)) * 1_000_000_000)
    out_transfers: dict[str, int] = {}
    for ix in all_ixs:
        parsed_ix = ix.get("parsed")
        if not isinstance(parsed_ix, dict):
            continue
        if str(parsed_ix.get("type") or "").strip() != "transfer":
            continue
        info = parsed_ix.get("info") if isinstance(parsed_ix.get("info"), dict) else {}
        src = str(info.get("source") or "").strip()
        dst = str(info.get("destination") or "").strip()
        lam = _safe_int(info.get("lamports"), 0)
        if src != parent_wallet or not dst or dst == parent_wallet or lam <= 0:
            continue
        out_transfers[dst] = out_transfers.get(dst, 0) + lam

    # Reject dispersers/airdrops sending to >3 recipients in a single tx
    if not out_transfers or len(out_transfers) > 3:
        return None

    pre_bals = meta.get("preBalances") or []
    best_dst = ""
    best_lam = 0
    for dst, lam in out_transfers.items():
        if lam < min_lamports or lam > max_lamports:
            continue
        if (
            not _SOLANA_MINT_RE.match(dst)
            or dst == SYSTEM_PROGRAM
            or dst in KNOWN_AMM_AND_PROGRAMS
            or dst in KNOWN_CEX_AND_ROUTERS
            or dst in BURN_ADDRESSES
            or dst in SOLANA_IGNORED_MINTS
        ):
            continue
        if dst in acct_keys:
            d_idx = acct_keys.index(dst)
            if d_idx < len(pre_bals) and _safe_int(pre_bals[d_idx], 0) > max_pre_lamports:
                continue
        if lam > best_lam:
            best_dst = dst
            best_lam = lam

    if not best_dst:
        return None
    return {
        "side": "funding_hop",
        "parent": parent_wallet,
        "child": best_dst,
        "sol_amount": round(best_lam / 1_000_000_000.0, 3),
    }


async def _fetch_live_sol_usd_price(client: httpx.AsyncClient, fallback: float = 100.0) -> float:
    """Returns live SOL/USD price ($0 via Hyperliquid allMids), falling back cleanly on error."""
    try:
        r = await client.post(
            "https://api.hyperliquid.xyz/info",
            json={"type": "allMids"},
            timeout=4.0,
        )
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict):
                px = _safe_float(data.get("SOL"), 0.0)
                if 5.0 <= px <= 5000.0:
                    return px
    except Exception:
        pass
    return fallback


async def run_solana_shadow_ws_loop(
    client: httpx.AsyncClient,
    helius_api_key: str,
    stop_event: asyncio.Event,
    get_watched_wallets: Callable[[], dict[str, dict[str, Any]]],
    on_buy: Callable[[dict[str, Any]], Awaitable[None]],
    max_wallets: int = 250,
    on_sell: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    on_dev_launch: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    on_funding_hop: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None,
    on_health: Callable[[str, bool, str], None] | None = None,
    on_raw_log: Callable[[str], None] | None = None,
    get_tracked_sol_exit_targets: Callable[[], tuple[set[str], set[str]]] | None = None,
) -> None:
    """
    0-кредитный Helius WebSocket-радар (logsSubscribe) для топ-250 Shadow / VIP / Sniper кошельков Solana:
    фильтрует DEX-свапы локально по логам программ ($0) и тратит 1 кредит getTransaction
    только на реальный свап отслеживаемого кошелька.
    """
    key_clean = str(helius_api_key or "").strip()
    if not key_clean:
        return

    cap = max(1, int(max_wallets))
    ws_url = f"{HELIUS_WS_BASE}?api-key={key_clean}"
    backoff = 5.0
    consecutive_errors = 0
    seen_sigs: dict[str, float] = {}
    inflight: set[asyncio.Task[Any]] = set()
    pending_subs: list[tuple[str, dict[str, Any]]] = []
    sem = asyncio.Semaphore(4)
    sol_px_cache: list[float] = [100.0, 0.0]  # [usd_price, fetched_mono]

    async def _get_sol_usd() -> float:
        now_m = time.monotonic()
        if sol_px_cache[1] <= 0.0 or (now_m - sol_px_cache[1]) >= 600.0:
            sol_px_cache[0] = await _fetch_live_sol_usd_price(client, fallback=sol_px_cache[0])
            sol_px_cache[1] = now_m
        return sol_px_cache[0]

    async def _process_log_hit(wallet_pk: str, w_meta: dict[str, Any], sig: str) -> None:
        dispatch: tuple[str, dict[str, Any]] | None = None
        async with sem:
            if not can_spend_helius(1):
                return
            resp = await _helius_rpc_post(
                client,
                key_clean,
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "getTransaction",
                    "params": [
                        sig,
                        {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"},
                    ],
                },
                timeout=6.0,
            )
            tx_res = resp.get("result") if isinstance(resp, dict) else None
            if not isinstance(tx_res, dict):
                return

            def _build_hop_payload() -> dict[str, Any] | None:
                if on_funding_hop is None or int(w_meta.get("hop_depth") or 0) >= 2:
                    return None
                hop = parse_solana_funding_hop_tx(tx_res, wallet_pk)
                if not hop:
                    return None
                return {
                    "side": "funding_hop",
                    "parent": wallet_pk,
                    "child": hop["child"],
                    "sol_amount": hop["sol_amount"],
                    "parent_role": str(w_meta.get("role") or ("vip" if w_meta.get("handle") else "insider")),
                    "parent_label": str(w_meta.get("label") or f"{wallet_pk[:5]}..{wallet_pk[-4:]}"),
                    "prev_symbol": str(w_meta.get("prev_symbol") or ""),
                    "prev_token": str(w_meta.get("prev_token") or ""),
                    "prev_mult": float(w_meta.get("prev_mult") or 0.0),
                    "prev_mcap": float(w_meta.get("prev_mcap") or 0.0),
                    "hop_depth": int(w_meta.get("hop_depth") or 0),
                    "signature": sig,
                    "source": "helius_ws",
                }

            if w_meta.get("role") == "winner_dev":
                if on_dev_launch is not None:
                    dl = parse_solana_dev_launch_tx(tx_res, wallet_pk)
                    if dl:
                        dispatch = (
                            "dev_launch",
                            {
                                "side": "dev_launch",
                                "mint": dl["mint"],
                                "dev_buy_sol": dl["dev_buy_sol"],
                                "wallet": wallet_pk,
                                "label": str(w_meta.get("label") or f"{wallet_pk[:5]}..{wallet_pk[-4:]}"),
                                "prev_symbol": str(w_meta.get("prev_symbol") or ""),
                                "prev_token": str(w_meta.get("prev_token") or ""),
                                "prev_mult": float(w_meta.get("prev_mult") or 0.0),
                                "prev_mcap": float(w_meta.get("prev_mcap") or 0.0),
                                "signature": sig,
                                "source": "helius_ws",
                            },
                        )
                if dispatch is None:
                    hop_p = _build_hop_payload()
                    if hop_p is not None:
                        dispatch = ("funding_hop", hop_p)
                # Winner-dev wallets are tracked strictly for fresh token launches (+ silent hops), never secondary buys/sells.
            else:
                if w_meta.get("track_hop"):
                    hop_p = _build_hop_payload()
                    if hop_p is not None:
                        dispatch = ("funding_hop", hop_p)
                if dispatch is None:
                    sol_usd = await _get_sol_usd()
                    parsed = parse_solana_wallet_buy_tx(tx_res, wallet_pk, sol_usd_ref=sol_usd)
                    if parsed:
                        dispatch = (
                            "buy",
                            {
                                "mint": parsed["mint"],
                                "wallet": wallet_pk,
                                "label": str(w_meta.get("label") or f"{wallet_pk[:5]}..{wallet_pk[-4:]}"),
                                "handle": str(w_meta.get("handle") or ""),
                                "is_shadow": bool(w_meta.get("is_shadow")),
                                "role": str(w_meta.get("role") or ""),
                                "insider_tier": str(w_meta.get("insider_tier") or ""),
                                "insider_badge": str(w_meta.get("insider_badge") or ""),
                                "hop_depth": int(w_meta.get("hop_depth") or 0),
                                "sol_spent": parsed["sol_spent"],
                                "token_amount": parsed["token_amount"],
                                "usd_est": parsed["usd_est"],
                                "signature": sig,
                                "source": "helius_ws",
                            },
                        )
                    elif on_sell is not None:
                        parsed_sell = parse_solana_wallet_sell_tx(tx_res, wallet_pk, sol_usd_ref=sol_usd)
                        if parsed_sell:
                            dispatch = (
                                "sell",
                                {
                                    "side": "sell",
                                    "mint": parsed_sell["mint"],
                                    "wallet": wallet_pk,
                                    "label": str(w_meta.get("label") or f"{wallet_pk[:5]}..{wallet_pk[-4:]}"),
                                    "handle": str(w_meta.get("handle") or ""),
                                    "is_shadow": bool(w_meta.get("is_shadow")),
                                    "role": str(w_meta.get("role") or ""),
                                    "sol_received": parsed_sell["sol_received"],
                                    "token_amount": parsed_sell["token_amount"],
                                    "usd_est": parsed_sell["usd_est"],
                                    "sold_pct": parsed_sell.get("sold_pct", 100.0),
                                    "remaining_pct": parsed_sell.get("remaining_pct", 0.0),
                                    "signature": sig,
                                    "source": "helius_ws",
                                },
                            )
                        elif get_tracked_sol_exit_targets is not None:
                            try:
                                tr_mints, _tr_wallets = get_tracked_sol_exit_targets()
                            except Exception:
                                tr_mints = set()
                            if tr_mints:
                                parsed_xfer = parse_solana_wallet_token_transfer_out_tx(tx_res, wallet_pk, tr_mints)
                                if parsed_xfer:
                                    dispatch = (
                                        "transfer_out",
                                        {
                                            "side": "transfer_out",
                                            "mint": parsed_xfer["mint"],
                                            "moved_pct": parsed_xfer["moved_pct"],
                                            "token_amount": parsed_xfer["token_amount"],
                                            "wallet": wallet_pk,
                                            "label": str(w_meta.get("label") or f"{wallet_pk[:5]}..{wallet_pk[-4:]}"),
                                            "handle": str(w_meta.get("handle") or ""),
                                            "is_shadow": bool(w_meta.get("is_shadow")),
                                            "role": str(w_meta.get("role") or ""),
                                            "usd_est": 0.0,
                                            "signature": sig,
                                            "source": "helius_ws",
                                        },
                                    )

        if dispatch is None:
            return
        kind, payload = dispatch
        if kind == "dev_launch" and on_dev_launch is not None:
            try:
                await on_dev_launch(payload)
            except Exception as exc:
                logger.debug("Solana Shadow WS on_dev_launch error: %s", type(exc).__name__)
        elif kind == "funding_hop" and on_funding_hop is not None:
            try:
                sub_res = await on_funding_hop(payload)
                if isinstance(sub_res, dict) and sub_res.get("child") and isinstance(sub_res.get("watch_meta"), dict):
                    pending_subs.append((str(sub_res["child"]), dict(sub_res["watch_meta"])))
            except Exception as exc:
                logger.debug("Solana Shadow WS on_funding_hop error: %s", type(exc).__name__)
        elif kind == "buy":
            try:
                await on_buy(payload)
            except Exception as exc:
                logger.debug("Solana Shadow WS on_buy error: %s", type(exc).__name__)
        elif kind == "sell" and on_sell is not None:
            try:
                await on_sell(payload)
            except Exception as exc:
                logger.debug("Solana Shadow WS on_sell error: %s", type(exc).__name__)
        elif kind == "transfer_out" and on_sell is not None:
            try:
                await on_sell(payload)
            except Exception as exc:
                logger.debug("Solana Shadow WS on_sell (transfer_out) error: %s", type(exc).__name__)

    try:
        while not stop_event.is_set():
            watched = dict(list((get_watched_wallets() or {}).items())[:cap])
            if not watched:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=60.0)
                except asyncio.TimeoutError:
                    pass
                continue

            sub_to_wallet: dict[int, str] = {}
            req_id_to_wallet: dict[int, str] = {}
            subscribed_at = time.monotonic()

            try:
                async with websockets.connect(
                    ws_url,
                    open_timeout=15,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=1_048_576,
                ) as ws:
                    req_seq = 1
                    for w_pk in watched.keys():
                        req_id_to_wallet[req_seq] = w_pk
                        await ws.send(
                            json.dumps(
                                {
                                    "jsonrpc": "2.0",
                                    "id": req_seq,
                                    "method": "logsSubscribe",
                                    "params": [{"mentions": [w_pk]}, {"commitment": "confirmed"}],
                                }
                            )
                        )
                        if req_seq % 20 == 0:
                            await asyncio.sleep(0.05)
                        req_seq += 1

                    sub_err_count = 0
                    logger.info(
                        "⚡ Подключён живой Helius WS-радар (%d топ-кошельков Solana)",
                        len(watched),
                    )
                    if on_health is not None:
                        on_health("helius_ws", True, "")
                    backoff = 5.0
                    consecutive_errors = 0

                    while not stop_event.is_set():
                        while pending_subs:
                            new_pk, new_meta = pending_subs.pop(0)
                            if new_pk and new_pk not in watched and len(watched) < cap + 40:
                                watched[new_pk] = new_meta
                                req_id_to_wallet[req_seq] = new_pk
                                try:
                                    await ws.send(
                                        json.dumps(
                                            {
                                                "jsonrpc": "2.0",
                                                "id": req_seq,
                                                "method": "logsSubscribe",
                                                "params": [{"mentions": [new_pk]}, {"commitment": "confirmed"}],
                                            }
                                        )
                                    )
                                    req_seq += 1
                                except Exception:
                                    pass
                        if (time.monotonic() - subscribed_at) >= 1800.0:
                            latest_w = dict(list((get_watched_wallets() or {}).items())[:cap])
                            if set(latest_w.keys()) != set(watched.keys()):
                                break
                            subscribed_at = time.monotonic()

                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5.0)
                        except asyncio.TimeoutError:
                            continue
                        if not raw:
                            continue
                        try:
                            msg = json.loads(raw)
                        except Exception:
                            continue
                        if not isinstance(msg, dict):
                            continue

                        if "id" in msg and "result" in msg and isinstance(msg.get("result"), int):
                            rid = int(msg["id"])
                            w_pk = req_id_to_wallet.pop(rid, "")
                            if w_pk:
                                sub_to_wallet[int(msg["result"])] = w_pk
                            continue
                        if "id" in msg and "error" in msg:
                            sub_err_count += 1
                            if sub_err_count == 1:
                                logger.warning("Helius WS logsSubscribe error: %s", str(msg.get("error"))[:180])
                            continue

                        if msg.get("method") != "logsNotification":
                            continue
                        params = msg.get("params") or {}
                        sub_id = params.get("subscription")
                        w_pk = sub_to_wallet.get(int(sub_id), "") if isinstance(sub_id, int) else ""
                        if not w_pk:
                            continue
                        val = (params.get("result") or {}).get("value") or {}
                        if not isinstance(val, dict) or val.get("err") is not None:
                            continue
                        sig = str(val.get("signature") or "").strip()
                        if not sig or sig in seen_sigs:
                            continue
                        logs = val.get("logs") or []
                        w_meta = watched.get(w_pk) or {}
                        is_win_dev = w_meta.get("role") == "winner_dev"
                        can_hop = bool(
                            on_funding_hop is not None
                            and (is_win_dev or w_meta.get("track_hop"))
                            and int(w_meta.get("hop_depth") or 0) < 2
                            and _is_clean_sol_transfer_logs(logs)
                        )
                        is_tracked_spl_xfer = False
                        if not is_win_dev and get_tracked_sol_exit_targets is not None:
                            try:
                                _tr_m, tr_w = get_tracked_sol_exit_targets()
                            except Exception:
                                tr_w = set()
                            if wallet_pk_l_chk := w_pk.lower():
                                if wallet_pk_l_chk in tr_w and any(
                                    isinstance(ln, str)
                                    and (
                                        "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA" in ln
                                        or "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb" in ln
                                    )
                                    for ln in logs
                                ):
                                    is_tracked_spl_xfer = True
                        if is_win_dev:
                            if not can_hop and not any(
                                isinstance(ln, str)
                                and any(mk in ln for mk in _SOL_DEV_LAUNCH_LOG_MARKERS)
                                for ln in logs
                            ):
                                continue
                        elif not can_hop and not is_tracked_spl_xfer and not any(
                            isinstance(ln, str)
                            and any(prog in ln for prog in KNOWN_AMM_AND_PROGRAMS)
                            for ln in logs
                        ):
                            continue

                        if len(seen_sigs) > 500:
                            for old_s in list(seen_sigs.keys())[:150]:
                                seen_sigs.pop(old_s, None)
                        seen_sigs[sig] = time.monotonic()
                        if on_raw_log is not None:
                            try:
                                on_raw_log("dex_log")
                            except Exception:
                                pass

                        task = asyncio.create_task(_process_log_hit(w_pk, w_meta, sig))
                        inflight.add(task)
                        task.add_done_callback(inflight.discard)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if stop_event.is_set():
                    break
                consecutive_errors += 1
                wait_s = min(60.0, backoff * random.uniform(0.85, 1.15))
                err_name = type(exc).__name__
                if on_health is not None:
                    on_health("helius_ws", False, err_name)
                logger.warning(
                    "Helius Shadow WS отключён (#%d, повтор через %.0fс): %s",
                    consecutive_errors,
                    wait_s,
                    err_name,
                )
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=wait_s)
                except asyncio.TimeoutError:
                    pass
                backoff = min(60.0, backoff * 1.8)
    finally:
        for t in list(inflight):
            t.cancel()
        if inflight:
            await asyncio.gather(*inflight, return_exceptions=True)


_LAST_FUNDER_TRACE_STATUS: dict[str, str] = {}


def _set_funder_trace_status(wallet_pk: str, status: str) -> None:
    if len(_LAST_FUNDER_TRACE_STATUS) > 500:
        for old_k in list(_LAST_FUNDER_TRACE_STATUS.keys())[:150]:
            _LAST_FUNDER_TRACE_STATUS.pop(old_k, None)
    _LAST_FUNDER_TRACE_STATUS[wallet_pk] = status


def _extract_solana_funder_from_tx(tx_res: dict[str, Any], clean_w: str) -> str:
    """Extracts first non-CEX/non-program inbound SOL funder from a jsonParsed Solana tx."""
    if not isinstance(tx_res, dict):
        return ""
    meta = tx_res.get("meta") if isinstance(tx_res.get("meta"), dict) else {}
    if meta.get("err") is not None:
        return ""
    tx_obj = tx_res.get("transaction") if isinstance(tx_res.get("transaction"), dict) else {}
    msg = tx_obj.get("message") if isinstance(tx_obj.get("message"), dict) else {}

    # 1. Explicit parsed system instructions (transfer / transferWithSeed / createAccount / createAccountWithSeed)
    all_ixs: list[dict[str, Any]] = []
    top_ixs = msg.get("instructions")
    if isinstance(top_ixs, list):
        all_ixs.extend(ix for ix in top_ixs if isinstance(ix, dict))
    for grp in (meta.get("innerInstructions") or []):
        if isinstance(grp, dict) and isinstance(grp.get("instructions"), list):
            all_ixs.extend(ix for ix in grp["instructions"] if isinstance(ix, dict))

    best_sender = ""
    best_lamports = 0
    for ix in all_ixs:
        prog = str(ix.get("program") or "").strip()
        prog_id = str(ix.get("programId") or "").strip()
        if prog != "system" and prog_id != SYSTEM_PROGRAM:
            continue
        parsed_ix = ix.get("parsed")
        if not isinstance(parsed_ix, dict):
            continue
        ix_type = str(parsed_ix.get("type") or "").strip()
        if ix_type not in ("transfer", "transferWithSeed", "createAccount", "createAccountWithSeed"):
            continue
        info = parsed_ix.get("info") if isinstance(parsed_ix.get("info"), dict) else {}
        dst = str(info.get("destination") or info.get("newAccount") or "").strip()
        src = str(info.get("source") or "").strip()
        lam = _safe_int(info.get("lamports"), 0)
        if dst != clean_w or not src or src == clean_w or src == SYSTEM_PROGRAM:
            continue
        if src in KNOWN_CEX_AND_ROUTERS or src in KNOWN_AMM_AND_PROGRAMS or src in BURN_ADDRESSES:
            continue
        if lam >= 5_000_000 and lam > best_lamports:
            best_lamports = lam
            best_sender = src
    if best_sender:
        return best_sender

    # 2. Fallback: largest SOL outflow sender via preBalances - postBalances >= 5_000_000
    acct_raw = msg.get("accountKeys") if isinstance(msg, dict) else []
    accts: list[str] = []
    for ak in acct_raw or []:
        if isinstance(ak, dict):
            accts.append(str(ak.get("pubkey") or "").strip())
        elif isinstance(ak, str):
            accts.append(ak.strip())
    pre_b = meta.get("preBalances") or []
    post_b = meta.get("postBalances") or []
    for idx, pk in enumerate(accts):
        if idx >= len(pre_b) or idx >= len(post_b):
            break
        if not pk or pk == clean_w or pk == SYSTEM_PROGRAM:
            continue
        if pk in KNOWN_CEX_AND_ROUTERS or pk in KNOWN_AMM_AND_PROGRAMS or pk in BURN_ADDRESSES:
            continue
        diff = _safe_int(pre_b[idx], 0) - _safe_int(post_b[idx], 0)
        if diff >= 5_000_000 and diff > best_lamports:
            best_lamports = diff
            best_sender = pk
    return best_sender


async def get_solana_first_funder(
    client: httpx.AsyncClient,
    wallet_pk: str,
    helius_api_key: str,
) -> str:
    """
    Finds the first non-CEX/non-program inbound SOL funder for a Solana wallet:
    1) Primary (Helius): 1-call getTransactionsForAddress(sortOrder="asc", limit=5) — works even for >200-tx wallets.
    2) Fallback: up to 2 pages of getSignaturesForAddress + oldest 3 non-err txs via getTransaction.
    Records trace resolution status in _LAST_FUNDER_TRACE_STATUS so callers avoid blacklisting transient RPC errors.
    """
    clean_w = str(wallet_pk or "").strip()
    key_clean = str(helius_api_key or "").strip()
    if not clean_w or not _SOLANA_MINT_RE.match(clean_w) or not key_clean:
        return ""
    if not can_spend_helius(1):
        _set_funder_trace_status(clean_w, "no_budget")
        return ""

    # Path A: Helius getTransactionsForAddress (sortOrder="asc") — resolves >200-tx wallets in 1 call
    asc_resp = await _helius_rpc_post(
        client,
        key_clean,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTransactionsForAddress",
            "params": [
                clean_w,
                {
                    "transactionDetails": "full",
                    "sortOrder": "asc",
                    "limit": 5,
                    "encoding": "jsonParsed",
                    "maxSupportedTransactionVersion": 1,
                    "filters": {"status": "succeeded"},
                },
            ],
        },
        timeout=7.5,
    )
    if isinstance(asc_resp, dict) and not asc_resp.get("error"):
        asc_res = asc_resp.get("result")
        asc_txs: list[dict[str, Any]] | None = None
        if isinstance(asc_res, dict) and isinstance(asc_res.get("data"), list):
            asc_txs = [tx for tx in asc_res["data"] if isinstance(tx, dict)]
        elif (
            isinstance(asc_res, list)
            and asc_res
            and isinstance(asc_res[0], dict)
            and ("transaction" in asc_res[0] or "meta" in asc_res[0])
        ):
            asc_txs = [tx for tx in asc_res if isinstance(tx, dict)]
        if asc_txs is not None and len(asc_txs) > 0:
            for tx_item in asc_txs:
                sender = _extract_solana_funder_from_tx(tx_item, clean_w)
                if sender:
                    _set_funder_trace_status(clean_w, "ok")
                    return sender
            _set_funder_trace_status(clean_w, "cex_or_none")
            return ""

    # Path B: Graceful fallback to getSignaturesForAddress (max 2 pages) + oldest 3 sigs getTransaction
    before_sig: str | None = None
    all_sigs: list[dict[str, Any]] = []
    exhausted_pages = False
    had_rpc_err = False
    for page_idx in range(2):
        if not can_spend_helius(1):
            _set_funder_trace_status(clean_w, "no_budget")
            return ""
        params: dict[str, Any] = {"limit": 100}
        if before_sig:
            params["before"] = before_sig
        resp = await _helius_rpc_post(
            client,
            key_clean,
            {
                "jsonrpc": "2.0",
                "id": 10 + page_idx,
                "method": "getSignaturesForAddress",
                "params": [clean_w, params],
            },
            timeout=6.0,
        )
        if not isinstance(resp, dict) or resp.get("error"):
            had_rpc_err = True
            break
        sigs = resp.get("result")
        if not isinstance(sigs, list) or not sigs:
            break
        valid_page = [s for s in sigs if isinstance(s, dict) and s.get("signature")]
        all_sigs.extend(valid_page)
        oldest_sig = str((valid_page[-1] if valid_page else {}).get("signature") or "").strip()
        if len(sigs) < 100 or not oldest_sig:
            break
        if page_idx == 1:
            exhausted_pages = True
        before_sig = oldest_sig

    if exhausted_pages:
        _set_funder_trace_status(clean_w, "capped")
        return ""
    if had_rpc_err and not all_sigs:
        _set_funder_trace_status(clean_w, "rpc_error")
        return ""
    if not all_sigs:
        _set_funder_trace_status(clean_w, "rpc_error")
        return ""

    # Inspect up to the 3 oldest non-errored signatures to bypass dust/ATA init txs
    clean_oldest = [
        str(s.get("signature") or "").strip()
        for s in reversed(all_sigs)
        if s.get("err") is None and str(s.get("signature") or "").strip()
    ][:3]
    if not clean_oldest:
        clean_oldest = [str(s.get("signature") or "").strip() for s in reversed(all_sigs[-3:]) if s.get("signature")]

    tx_err_cnt = 0
    for idx_t, sig_t in enumerate(clean_oldest):
        if not can_spend_helius(1):
            _set_funder_trace_status(clean_w, "no_budget")
            return ""
        tx_resp = await _helius_rpc_post(
            client,
            key_clean,
            {
                "jsonrpc": "2.0",
                "id": 20 + idx_t,
                "method": "getTransaction",
                "params": [
                    sig_t,
                    {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1, "commitment": "confirmed"},
                ],
            },
            timeout=6.0,
        )
        tx_res = tx_resp.get("result") if isinstance(tx_resp, dict) else None
        if not isinstance(tx_res, dict):
            tx_err_cnt += 1
            continue
        sender = _extract_solana_funder_from_tx(tx_res, clean_w)
        if sender:
            _set_funder_trace_status(clean_w, "ok")
            return sender

    _set_funder_trace_status(clean_w, "rpc_error" if tx_err_cnt >= len(clean_oldest) else "cex_or_none")
    return ""
