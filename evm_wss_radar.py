from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from typing import Any, Awaitable, Callable

import httpx
import websockets

from fomo_tracker import (
    DEX_SWAP_TOPICS,
    MULTICHAIN_IGNORED_SYMBOLS,
    _parse_hex_uint,
    is_ignored_token,
)

logger = logging.getLogger("hex-oracle")

ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
WETH_DEPOSIT_TOPIC = "0xe1fffcc4923d04b559f4d29a8bfc6cda04eb5b0d3c460751c2402c5c5cc9109c"
ERC4337_USEROP_TOPIC = "0x49628fd1471006c1482da88028e9ce4dbb080b815c9b0344d39e5a8e6ec1419f"
_EVM_BURN_ADDRS = frozenset({
    "0x0000000000000000000000000000000000000000",
    "0x000000000000000000000000000000000000dead",
    "0x0000000000000000000000000000000000000001",
})

# Native-currency DEX/launchpad swap events that accept ETH/BNB directly without emitting WETH.deposit
NATIVE_SWAP_TOPICS: set[str] = {
    "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f",  # Uniswap v4 Swap
    "0x04206ad2b7c0f463bff3dd4f33c5735b0f2957a351e4f79763a4fa9e775dd237",  # PancakeSwap Infinity (v4) CLPoolManager Swap
    "0x7db52723a3b2cdd6164364b3b766e65e540d7be48ffa89582956d8eaebe62942",  # Four.meme V2 BSC TokenPurchase
    "0xa800a2038683844fac66747f771bfdfae862eb28b16bcfa387afa9fbacce8ff7",  # Flap.sh BSC TokenBought
}

EVM_SWAP_TOPICS: set[str] = set(DEX_SWAP_TOPICS) | NATIVE_SWAP_TOPICS | {
    "0xb3e2773606abfd36b5bd91394b3a54d1398336c65005baf7bf7a05efeffaf75b",  # Aerodrome / Velodrome v2 Swap
    "0x0a5575b3648bae2210cee56bf33254cc1ddfbc7bf637c0af2ac18b14fb1bae19",  # Four.meme V2 BSC TokenSale
    "0x03a4693e592f5e75dc7c136acb39b146d2b4966c0e509c34f362dee02b3b861a",  # Flap.sh BSC TokenSold
    "0x2170c741c41531aec20e7c107c24eecfdd15e69c9bb0a8dd37b1840b9e0b207b",  # Balancer V2 Swap
    "0x8b3e96f2b889fa771c53c981b40daf005f63f637f1869f707052d15a3dd97140",  # Curve TokenExchange
}

EVM_WSS_CHAINS: dict[str, dict[str, str]] = {
    "base": {
        "wss_url": "wss://base-rpc.publicnode.com",
        "http_url": "https://base-rpc.publicnode.com",
    },
    "bsc": {
        "wss_url": "wss://bsc-rpc.publicnode.com",
        "http_url": "https://bsc-rpc.publicnode.com",
    },
    "ethereum": {
        "wss_url": "wss://ethereum-rpc.publicnode.com",
        "http_url": "https://ethereum-rpc.publicnode.com",
    },
    "xlayer": {
        "wss_url": "wss://xlayer.drpc.org",
        "http_url": "https://rpc.xlayer.tech",
    },
    "ink": {
        "wss_url": "wss://ink-rpc.publicnode.com",
        "http_url": "https://ink-rpc.publicnode.com",
    },
}

EVM_IGNORED_ADDRESSES: dict[str, set[str]] = {
    "base": {
        "0x4200000000000000000000000000000000000006",  # WETH
        "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",  # USDC
        "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca",  # USDbC
        "0x50c5725949a6f0c72e6c4a641f24049a917db0cb",  # DAI
        "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",  # cbBTC
        "0x2ae3f1ec7f1f5012cfeab0185bfc7aa3cf0dec22",  # cbETH
        "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2",  # USDT
    },
    "bsc": {
        "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c",  # WBNB
        "0x55d398326f99059ff775485246999027b3197955",  # USDT
        "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d",  # USDC
        "0xe9e7cea3dedca5984780bafc599bd69add087d56",  # BUSD
        "0x8d0d000ee44948fc98c9b98a4fa4921476f08b0d",  # USD1
        "0x7130d2a12b9bcbfae4f2634d864a1ee1ce3ead9c",  # BTCB
        "0x2170ed0880ac9a755fd29b2688956bd959f933f8",  # ETH
    },
    "ethereum": {
        "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2",  # WETH
        "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48",  # USDC
        "0xdac17f958d2ee523a2206206994597c13d831ec7",  # USDT
        "0x6b175474e89094c44da98b954eedeac495271d0f",  # DAI
        "0x2260fac5e5542a773aa44fbcfedf7c193bc2c599",  # WBTC
        "0xae7ab96520de3a18e5e111b5eaab095312d7fe84",  # stETH
        "0x7f39c581f595b53c5cb19bd0b3f8da6c935e2ca0",  # wstETH
        "0x4c9edd5852cd905f086c759e8383e09bff1e68b3",  # USDe
        "0x9d39a5de30e57443bff2a8307a4256c8797a3497",  # sUSDe
        "0xcbb7c0000ab88b473b1f5afd9ef808440eed33bf",  # cbBTC
        "0x8d0d000ee44948fc98c9b98a4fa4921476f08b0d",  # USD1
    },
    "xlayer": {
        "0xe538905cf8410324e03a5a23c1c177a474d59b2b",  # WOKB
        "0xb6ceceab302e2e4948951ee7843fc24e92933061",  # USDC
        "0x74b7f16337b8972027f6196a17a631ac6de26d22",  # USDC bridged
        "0x779ded0c9e1022225f8e0630b35a9b54be713736",  # USD₮0
        "0x1e4a5963abfd975d8c9021ce480b42188849d41d",  # USDT legacy
        "0x4ae46a509f6b1d9056937ba4500cb143933d2dc8",  # USDG
    },
    "ink": {
        "0x4200000000000000000000000000000000000006",  # WETH
        "0x2d270e6886d130d724215a266106e6832161eaed",  # USDC
        "0xf1815bd50389c46847f0bda824ec8da914045d14",  # USDC.e
        "0x0200c29006150606b650577bbe7b6248f58470c1",  # USD₮0
    },
}

# Quote tokens used for receipt-based USD fallback on fresh pre-bond tokens (before DexScreener indexes them)
# address -> (decimals, is_stable, native_key)
EVM_QUOTE_TOKENS: dict[str, dict[str, tuple[int, bool, str]]] = {
    "base": {
        "0x4200000000000000000000000000000000000006": (18, False, "ETH"),  # WETH
        "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913": (6, True, "USD"),    # USDC
        "0xd9aaec86b65d86f6a7b5b1b0c42ffa531710b6ca": (6, True, "USD"),    # USDbC
        "0x50c5725949a6f0c72e6c4a641f24049a917db0cb": (18, True, "USD"),   # DAI
        "0xfde4c96c8593536e31f229ea8f37b2ada2699bb2": (6, True, "USD"),    # USDT
    },
    "bsc": {
        "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c": (18, False, "BNB"),  # WBNB
        "0x55d398326f99059ff775485246999027b3197955": (18, True, "USD"),   # USDT
        "0x8ac76a51cc950d9822d68b83fe1ad97b32cd580d": (18, True, "USD"),   # USDC
        "0xe9e7cea3dedca5984780bafc599bd69add087d56": (18, True, "USD"),   # BUSD
        "0x8d0d000ee44948fc98c9b98a4fa4921476f08b0d": (18, True, "USD"),   # USD1
    },
    "ethereum": {
        "0xc02aaa39b223fe8d0a0e5c4f27ead9083c756cc2": (18, False, "ETH"),  # WETH
        "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48": (6, True, "USD"),    # USDC
        "0xdac17f958d2ee523a2206206994597c13d831ec7": (6, True, "USD"),    # USDT
        "0x6b175474e89094c44da98b954eedeac495271d0f": (18, True, "USD"),   # DAI
        "0x8d0d000ee44948fc98c9b98a4fa4921476f08b0d": (18, True, "USD"),   # USD1
    },
    "xlayer": {
        "0xe538905cf8410324e03a5a23c1c177a474d59b2b": (18, False, "OKB"),  # WOKB
        "0xb6ceceab302e2e4948951ee7843fc24e92933061": (6, True, "USD"),    # USDC
        "0x74b7f16337b8972027f6196a17a631ac6de26d22": (6, True, "USD"),    # USDC bridged
        "0x779ded0c9e1022225f8e0630b35a9b54be713736": (6, True, "USD"),    # USD₮0
        "0x1e4a5963abfd975d8c9021ce480b42188849d41d": (6, True, "USD"),    # USDT legacy
        "0x4ae46a509f6b1d9056937ba4500cb143933d2dc8": (6, True, "USD"),    # USDG
    },
    "ink": {
        "0x4200000000000000000000000000000000000006": (18, False, "ETH"),  # WETH
        "0x2d270e6886d130d724215a266106e6832161eaed": (6, True, "USD"),    # USDC
        "0xf1815bd50389c46847f0bda824ec8da914045d14": (6, True, "USD"),    # USDC.e
        "0x0200c29006150606b650577bbe7b6248f58470c1": (6, True, "USD"),    # USD₮0
    },
}

FOURMEME_BUY_TOPIC = "0x7db52723a3b2cdd6164364b3b766e65e540d7be48ffa89582956d8eaebe62942"
FOURMEME_SELL_TOPIC = "0x0a5575b3648bae2210cee56bf33254cc1ddfbc7bf637c0af2ac18b14fb1bae19"
FLAP_BUY_TOPIC = "0xa800a2038683844fac66747f771bfdfae862eb28b16bcfa387afa9fbacce8ff7"
FLAP_SELL_TOPIC = "0x03a4693e592f5e75dc7c136acb39b146d2b4966c0e509c34f362dee02b3b861a"

_NATIVE_USD_CACHE: dict[str, tuple[float, float]] = {}  # coin -> (price_usd, ts)
_NATIVE_USD_FALLBACK: dict[str, float] = {"ETH": 2200.0, "BNB": 600.0, "OKB": 80.0}


async def _get_evm_native_usd(client: httpx.AsyncClient, chain: str) -> float:
    ch_l = str(chain or "").strip().lower()
    coin = "BNB" if ch_l == "bsc" else ("OKB" if ch_l in ("xlayer", "x-layer") else "ETH")
    cached = _NATIVE_USD_CACHE.get(coin)
    now = time.time()
    if cached and (now - cached[1]) < 180.0 and cached[0] > 0.0:
        return cached[0]
    if coin == "OKB":
        try:
            r = await client.get(
                "https://www.okx.com/api/v5/market/ticker",
                params={"instId": "OKB-USDT"},
                timeout=5.0,
            )
            if r.status_code == 200:
                rows = (r.json() or {}).get("data") or []
                if isinstance(rows, list) and rows and isinstance(rows[0], dict):
                    v = float(rows[0].get("last") or 0.0)
                    if v > 1.0:
                        _NATIVE_USD_CACHE["OKB"] = (v, now)
                        return v
        except Exception:
            pass
        return cached[0] if (cached and cached[0] > 0.0) else _NATIVE_USD_FALLBACK["OKB"]
    try:
        r = await client.post(
            "https://api.hyperliquid.xyz/info",
            json={"type": "allMids"},
            timeout=5.0,
        )
        if r.status_code == 200:
            mids = r.json()
            if isinstance(mids, dict):
                for sym in ("ETH", "BNB"):
                    v = float(mids.get(sym) or 0.0)
                    if v > 10.0:
                        _NATIVE_USD_CACHE[sym] = (v, now)
                if coin in _NATIVE_USD_CACHE:
                    return _NATIVE_USD_CACHE[coin][0]
    except Exception:
        pass
    return cached[0] if (cached and cached[0] > 0.0) else _NATIVE_USD_FALLBACK.get(coin, 2000.0)


def _decode_abi_word_uint(data_hex: str, word_idx: int) -> int | None:
    s = str(data_hex or "").strip()
    if s.startswith(("0x", "0X")):
        s = s[2:]
    start = word_idx * 64
    end = start + 64
    if len(s) < end:
        return None
    try:
        return int(s[start:end], 16)
    except ValueError:
        return None


def _decode_abi_word_addr(data_hex: str, word_idx: int) -> str:
    s = str(data_hex or "").strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    start = word_idx * 64
    end = start + 64
    if len(s) < end:
        return ""
    return "0x" + s[end - 40 : end]


def estimate_evm_receipt_quote_usd(
    receipt: dict[str, Any],
    chain: str,
    token_addr: str,
    wallet_addr: str,
    side: str,
    native_usd: float,
) -> float:
    """
    Estimates trade USD size directly from receipt logs (Four.meme V2 / Flap.sh native cost,
    WETH/WBNB Deposit, or quote ERC-20 Transfers like USDC/USDT/USD1/WBNB/WETH) when DexScreener
    has not indexed a fresh pre-bond token yet.
    """
    if not isinstance(receipt, dict):
        return 0.0
    logs = receipt.get("logs")
    if not isinstance(logs, list) or not logs:
        return 0.0
    tok = str(token_addr or "").strip().lower()
    wal = str(wallet_addr or "").strip().lower()
    trade_side = str(side or "").strip().lower()
    q_map = EVM_QUOTE_TOKENS.get(str(chain or "").lower(), {})
    nat_px = float(native_usd or 0.0)

    launchpad_usd = 0.0
    weth_dep_usd = 0.0
    quote_erc20_usd = 0.0

    for rl in logs:
        if not isinstance(rl, dict):
            continue
        topics = rl.get("topics")
        if not isinstance(topics, list) or not topics:
            continue
        t0 = str(topics[0] or "").lower()
        data_h = str(rl.get("data") or "")

        # Four.meme V2 TokenPurchase/TokenSale: word0=token, word1=account, word4=cost(wei)
        if (trade_side == "buy" and t0 == FOURMEME_BUY_TOPIC) or (trade_side == "sell" and t0 == FOURMEME_SELL_TOPIC):
            ev_tok = _decode_abi_word_addr(data_h, 0)
            ev_cost = _decode_abi_word_uint(data_h, 4)
            if (not tok or ev_tok == tok) and ev_cost and nat_px > 0.0:
                u = (float(ev_cost) / 1e18) * nat_px
                if 1.0 <= u <= 2_000_000.0:
                    launchpad_usd += u
            continue

        # Flap.sh TokenBought/TokenSold: word1=token, word4=eth(wei)
        if (trade_side == "buy" and t0 == FLAP_BUY_TOPIC) or (trade_side == "sell" and t0 == FLAP_SELL_TOPIC):
            ev_tok = _decode_abi_word_addr(data_h, 1)
            ev_eth = _decode_abi_word_uint(data_h, 4)
            if (not tok or ev_tok == tok) and ev_eth and nat_px > 0.0:
                u = (float(ev_eth) / 1e18) * nat_px
                if 1.0 <= u <= 2_000_000.0:
                    launchpad_usd += u
            continue

        if trade_side == "buy" and t0 == WETH_DEPOSIT_TOPIC and nat_px > 0.0:
            wad = _parse_hex_uint(data_h)
            if wad and wad > 0:
                u = (float(wad) / 1e18) * nat_px
                if 1.0 <= u <= 2_000_000.0:
                    weth_dep_usd += u
            continue

        if t0 == ERC20_TRANSFER_TOPIC and len(topics) == 3:
            rl_addr = str(rl.get("address") or "").lower()
            q_info = q_map.get(rl_addr)
            if not q_info:
                continue
            q_dec, is_stable, _ = q_info
            t_from = _topic_to_addr(topics[1])
            t_to = _topic_to_addr(topics[2])
            amt = _parse_hex_uint(data_h)
            if not amt or amt <= 0:
                continue
            px = 1.0 if is_stable else nat_px
            if px <= 0.0:
                continue
            if (trade_side == "buy" and t_from == wal) or (trade_side == "sell" and t_to == wal):
                u = (float(amt) / float(10 ** q_dec)) * px
                if 1.0 <= u <= 2_000_000.0:
                    quote_erc20_usd += u

    if launchpad_usd > 0.0:
        return launchpad_usd
    if quote_erc20_usd > 0.0:
        return quote_erc20_usd
    return weth_dep_usd


async def _get_erc20_symbol(
    client: httpx.AsyncClient,
    http_url: str,
    chain: str,
    token_addr: str,
    cache: dict[tuple[str, str], str],
) -> str:
    key = (chain, token_addr)
    if key in cache:
        return cache[key]
    sym = ""
    res = await _evm_rpc_post(
        client,
        http_url,
        "eth_call",
        [{"to": token_addr, "data": "0x95d89b41"}, "latest"],
        timeout=4.0,
    )
    if isinstance(res, str) and res.startswith("0x") and len(res) >= 66:
        raw_h = res[2:]
        try:
            b = bytes.fromhex(raw_h)
            if len(b) >= 96:
                offset = int.from_bytes(b[0:32], "big")
                if offset + 32 <= len(b):
                    slen = int.from_bytes(b[offset : offset + 32], "big")
                    s_bytes = b[offset + 32 : offset + 32 + min(slen, 32)]
                    sym = s_bytes.decode("utf-8", errors="ignore").strip("\x00 ").strip()
            if not sym:
                sym = b[:32].decode("utf-8", errors="ignore").strip("\x00 ").strip()
        except Exception:
            sym = ""
    sym = "".join(ch for ch in sym if ch.isprintable() and ch not in "<>&\"'\n\r\t")[:24].strip().lstrip("$")
    if len(cache) > 2000:
        for old_k in list(cache.keys())[:500]:
            cache.pop(old_k, None)
    cache[key] = sym
    return sym


def _topic_to_addr(topic: Any) -> str:
    s = str(topic or "").strip().lower()
    if len(s) < 42:
        return ""
    addr = "0x" + s[-40:]
    return addr if len(addr) == 42 else ""


def classify_evm_receipt_trade(
    receipt: dict[str, Any],
    token_addr: str,
    wallet_addr: str,
    side: str,
) -> int | None:
    """
    Классифицирует транзакцию по receipt и возвращает сырой объём токена (raw int)
    для подтверждённого DEX buy/sell, либо None (спам-аирдроп / MEV / рассылка / перевод).
    """
    if not isinstance(receipt, dict):
        return None
    status = receipt.get("status")
    if status not in ("0x1", 1, True):
        return None

    tok = str(token_addr or "").strip().lower()
    wal = str(wallet_addr or "").strip().lower()
    trade_side = str(side or "").strip().lower()
    if not tok or not wal or trade_side not in ("buy", "sell"):
        return None

    logs = receipt.get("logs")
    if not isinstance(logs, list) or not logs:
        return None

    has_dex_swap = False
    has_native_dex_swap = False
    has_native_wrap = False
    aa_wallet_sender = False
    raw_in = 0
    raw_out = 0
    unique_recipients: set[str] = set()
    wallet_sent_other_token = False
    total_logs = len(logs)

    for rl in logs:
        if not isinstance(rl, dict):
            continue
        topics = rl.get("topics")
        if not isinstance(topics, list) or not topics:
            continue
        t0 = str(topics[0] or "").lower()
        if t0 in EVM_SWAP_TOPICS:
            has_dex_swap = True
            if t0 in NATIVE_SWAP_TOPICS:
                has_native_dex_swap = True
        elif t0 == WETH_DEPOSIT_TOPIC:
            has_native_wrap = True
        elif t0 == ERC4337_USEROP_TOPIC and len(topics) >= 3:
            if _topic_to_addr(topics[2]) == wal:
                aa_wallet_sender = True
        if t0 != ERC20_TRANSFER_TOPIC or len(topics) != 3:
            continue
        rl_addr = str(rl.get("address") or "").lower()
        t_from = _topic_to_addr(topics[1])
        t_to = _topic_to_addr(topics[2])
        amt = _parse_hex_uint(rl.get("data"))
        if rl_addr == tok:
            if t_to:
                unique_recipients.add(t_to)
            if amt is not None and amt > 0:
                if t_to == wal:
                    raw_in += amt
                if t_from == wal:
                    raw_out += amt
        elif t_from == wal and amt is not None and amt > 0:
            wallet_sent_other_token = True

    tx_from = str(receipt.get("from") or "").strip().lower()

    if trade_side == "buy":
        if raw_in <= 0:
            return None
        # Anti-airdrop: wallet initiated tx (EOA or ERC-4337 AA sender), smart-wallet swapped quote token,
        # wrapped native ETH/BNB on v2/v3, OR swapped directly on native-currency v4/Four.meme/Flap.sh pools
        if not (
            (tx_from == wal)
            or (aa_wallet_sender and has_dex_swap)
            or (has_dex_swap and wallet_sent_other_token)
            or (has_dex_swap and has_native_wrap and len(unique_recipients) <= 4)
            or (has_native_dex_swap and len(unique_recipients) <= 4)
        ):
            return None
        # Anti-MEV / same-tx roundtrip
        if raw_out >= raw_in * 0.5:
            return None
        # Anti-spray / multisend
        if len(unique_recipients) > 6:
            return None
        return raw_in

    # side == "sell"
    if raw_out <= 0:
        return None
    if raw_in >= raw_out * 0.5:
        return None
    if not (has_dex_swap or (tx_from == wal and total_logs >= 2)):
        return None
    return raw_out


def classify_evm_stealth_transfer_out(
    receipt: dict[str, Any],
    token_addr: str,
    wallet_addr: str,
) -> tuple[int, str] | None:
    """
    Определяет скрытый вывод ERC-20 на другой кошелёк (без DEX-свопа и без сжигания).
    Возвращает (raw_out, dest_addr) либо None.
    """
    if not isinstance(receipt, dict):
        return None
    status = receipt.get("status")
    if status not in ("0x1", 1, True):
        return None

    tok = str(token_addr or "").strip().lower()
    wal = str(wallet_addr or "").strip().lower()
    if not tok or not wal:
        return None

    tx_from = str(receipt.get("from") or "").strip().lower()
    if tx_from != wal:
        return None

    logs = receipt.get("logs")
    if not isinstance(logs, list) or not logs:
        return None

    raw_in = 0
    raw_out = 0
    unique_recipients: set[str] = set()

    for rl in logs:
        if not isinstance(rl, dict):
            continue
        topics = rl.get("topics")
        if not isinstance(topics, list) or not topics:
            continue
        t0 = str(topics[0] or "").lower()
        if t0 in EVM_SWAP_TOPICS:
            return None
        if t0 != ERC20_TRANSFER_TOPIC or len(topics) != 3:
            continue
        rl_addr = str(rl.get("address") or "").lower()
        if rl_addr != tok:
            continue
        t_from = _topic_to_addr(topics[1])
        t_to = _topic_to_addr(topics[2])
        amt = _parse_hex_uint(rl.get("data"))
        if t_to:
            unique_recipients.add(t_to)
        if amt is not None and amt > 0:
            if t_to == wal:
                raw_in += amt
            if t_from == wal:
                raw_out += amt

    if raw_out <= 0 or raw_in != 0 or len(unique_recipients) != 1:
        return None
    dest = next(iter(unique_recipients))
    if dest == wal or dest in _EVM_BURN_ADDRS:
        return None
    return (raw_out, dest)


async def _get_erc20_balance(
    client: httpx.AsyncClient,
    http_url: str,
    token_addr: str,
    wallet_addr: str,
) -> int | None:
    wal_hex = str(wallet_addr or "").strip().lower().removeprefix("0x")
    if len(wal_hex) != 40:
        return None
    res = await _evm_rpc_post(
        client,
        http_url,
        "eth_call",
        [{"to": token_addr, "data": "0x70a08231" + ("0" * 24) + wal_hex}, "latest"],
        timeout=4.0,
    )
    return _parse_hex_uint(res)


async def _evm_rpc_post(
    client: httpx.AsyncClient,
    http_url: str,
    method: str,
    params: list[Any],
    timeout: float = 6.0,
) -> Any:
    try:
        resp = await client.post(
            http_url,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        if isinstance(payload, dict) and "result" in payload and not payload.get("error"):
            return payload.get("result")
    except Exception:
        return None
    return None


async def _get_erc20_decimals(
    client: httpx.AsyncClient,
    http_url: str,
    chain: str,
    token_addr: str,
    cache: dict[tuple[str, str], int],
) -> int:
    key = (chain, token_addr)
    cached = cache.get(key)
    if cached is not None:
        return cached
    dec = 18
    res = await _evm_rpc_post(
        client,
        http_url,
        "eth_call",
        [{"to": token_addr, "data": "0x313ce567"}, "latest"],
        timeout=5.0,
    )
    parsed = _parse_hex_uint(res)
    if parsed is not None and 0 <= parsed <= 36:
        dec = int(parsed)
    if len(cache) > 2000:
        for old_k in list(cache.keys())[:500]:
            cache.pop(old_k, None)
    cache[key] = dec
    return dec


async def run_evm_chain_wss_loop(
    client: httpx.AsyncClient,
    chain: str,
    get_wallets: Callable[[], dict[str, str]],
    is_sell_tracked: Callable[[str], bool],
    fetch_token_price: Callable[[str, str], Awaitable[tuple[float, str]]],
    stop_event: asyncio.Event,
    on_event: Callable[[dict[str, Any]], Awaitable[None]],
    on_health: Callable[[str, bool, str], None] | None = None,
    on_raw_log: Callable[[str, str], None] | None = None,
    on_drop: Callable[[str, str], None] | None = None,
) -> None:
    """
    Бесплатный ($0) realtime WSS-радар ERC-20 покупок и продаж через PublicNode eth_subscribe(logs).
    Слушает все EVM-кошельки из базы (чанки по 300), отсекает спам/аирдропы/MEV через receipt.
    """
    ch_cfg = EVM_WSS_CHAINS.get(chain)
    if not ch_cfg:
        logger.warning("EVM WSS пропущен: неизвестная сеть %s", chain)
        return

    wss_url = ch_cfg["wss_url"]
    http_url = ch_cfg["http_url"]
    ignored_addrs = EVM_IGNORED_ADDRESSES.get(chain, set())
    health_name = f"evm_wss:{chain}"

    backoff = 3.0
    consecutive_errors = 0
    seen_tx_keys: dict[tuple[str, str, str, str], float] = {}
    decimals_cache: dict[tuple[str, str], int] = {}
    symbol_cache: dict[tuple[str, str], str] = {}
    inflight: set[asyncio.Task[Any]] = set()
    sem = asyncio.Semaphore(4)

    async def _process_log(side: str, tx_hash: str, token_addr: str, wallet_addr: str, handle: str) -> None:
        ev_payload: dict[str, Any] | None = None
        async with sem:
            rcpt = await _evm_rpc_post(client, http_url, "eth_getTransactionReceipt", [tx_hash], timeout=6.0)
            if not isinstance(rcpt, dict):
                # PublicNode HTTP load-balancer can lag briefly behind realtime WSS block logs
                await asyncio.sleep(0.25)
                rcpt = await _evm_rpc_post(client, http_url, "eth_getTransactionReceipt", [tx_hash], timeout=6.0)
            if not isinstance(rcpt, dict):
                await asyncio.sleep(0.5)
                rcpt = await _evm_rpc_post(client, http_url, "eth_getTransactionReceipt", [tx_hash], timeout=6.0)
            if not isinstance(rcpt, dict):
                if on_drop is not None:
                    on_drop(chain, "no_rcpt")
                return
            raw_amt = classify_evm_receipt_trade(rcpt, token_addr, wallet_addr, side)
            if raw_amt is None or raw_amt <= 0:
                if side == "sell":
                    stealth = classify_evm_stealth_transfer_out(rcpt, token_addr, wallet_addr)
                    if stealth is not None:
                        raw_out, dest_addr = stealth
                        rem_bal, dec, price_sym = await asyncio.gather(
                            _get_erc20_balance(client, http_url, token_addr, wallet_addr),
                            _get_erc20_decimals(client, http_url, chain, token_addr, decimals_cache),
                            fetch_token_price(chain, token_addr),
                        )
                        moved_pct = (
                            round(min(100.0, raw_out / max(1, raw_out + (rem_bal or 0)) * 100.0), 1)
                            if rem_bal is not None
                            else 0.0
                        )
                        if moved_pct >= 40.0:
                            price_usd, sym = (
                                price_sym if isinstance(price_sym, tuple) and len(price_sym) == 2 else (0.0, "")
                            )
                            usd_val = (float(raw_out) / float(10 ** dec)) * float(price_usd) if price_usd > 0.0 else 0.0
                            if usd_val > 500_000.0:
                                usd_val = 0.0
                            if not sym:
                                sym = await _get_erc20_symbol(client, http_url, chain, token_addr, symbol_cache)
                            sym_clean = str(sym or "").strip().lstrip("$")
                            if sym_clean and sym_clean.upper() in MULTICHAIN_IGNORED_SYMBOLS:
                                if on_drop is not None:
                                    on_drop(chain, "ignored")
                                return
                            if is_ignored_token(token_addr, sym_clean):
                                if on_drop is not None:
                                    on_drop(chain, "ignored")
                                return
                            ev_payload = {
                                "chain": chain,
                                "event_id": f"evmwss_xfer:{chain}:{tx_hash}:{wallet_addr}:{token_addr}",
                                "alert_type": "sell",
                                "transfer_out": True,
                                "moved_pct": moved_pct,
                                "dest_wallet": dest_addr,
                                "trader": handle,
                                "user_id": "",
                                "token": sym_clean or "TOKEN",
                                "pre_bond": price_usd <= 0.0,
                                "token_address": token_addr,
                                "usd_value": round(usd_val, 2),
                                "wallet": wallet_addr,
                                "tx_hash": tx_hash,
                                "thesis_text": "",
                                "raw_text": "",
                                "source": "evm_wss",
                            }
                if ev_payload is None:
                    if on_drop is not None:
                        on_drop(chain, "receipt_reject")
                    return
            else:
                rem_bal: int | None = None
                if side == "sell":
                    dec, price_sym, rem_bal = await asyncio.gather(
                        _get_erc20_decimals(client, http_url, chain, token_addr, decimals_cache),
                        fetch_token_price(chain, token_addr),
                        _get_erc20_balance(client, http_url, token_addr, wallet_addr),
                    )
                else:
                    dec, price_sym = await asyncio.gather(
                        _get_erc20_decimals(client, http_url, chain, token_addr, decimals_cache),
                        fetch_token_price(chain, token_addr),
                    )
                price_usd, sym = price_sym if isinstance(price_sym, tuple) and len(price_sym) == 2 else (0.0, "")
                is_pre_bond = False
                usd_val = 0.0
                if price_usd > 0.0:
                    usd_val = (float(raw_amt) / float(10 ** dec)) * float(price_usd)
                    if usd_val > 250_000.0:
                        native_usd = await _get_evm_native_usd(client, chain)
                        usd_val = estimate_evm_receipt_quote_usd(rcpt, chain, token_addr, wallet_addr, side, native_usd)
                        if usd_val <= 0.0 or usd_val > 500_000.0:
                            if on_drop is not None:
                                on_drop(chain, "glitch_usd")
                            return
                else:
                    native_usd = await _get_evm_native_usd(client, chain)
                    est_usd = estimate_evm_receipt_quote_usd(rcpt, chain, token_addr, wallet_addr, side, native_usd)
                    if est_usd <= 0.0:
                        if on_drop is not None:
                            on_drop(chain, "no_price")
                        return
                    usd_val = est_usd
                    is_pre_bond = True
                    if not sym:
                        sym = await _get_erc20_symbol(client, http_url, chain, token_addr, symbol_cache)
                sym_clean = str(sym or "").strip().lstrip("$")
                if sym_clean and sym_clean.upper() in MULTICHAIN_IGNORED_SYMBOLS:
                    if on_drop is not None:
                        on_drop(chain, "ignored")
                    return
                if is_ignored_token(token_addr, sym_clean):
                    if on_drop is not None:
                        on_drop(chain, "ignored")
                    return
                min_usd = 200.0 if side == "buy" else 250.0
                if usd_val < min_usd:
                    if on_drop is not None:
                        on_drop(chain, "below_min_usd")
                    return
                ev_payload = {
                    "chain": chain,
                    "event_id": f"evmwss:{chain}:{side}:{tx_hash}:{wallet_addr}:{token_addr}",
                    "alert_type": side,
                    "trader": handle,
                    "user_id": "",
                    "token": sym_clean or "TOKEN",
                    "pre_bond": is_pre_bond,
                    "token_address": token_addr,
                    "usd_value": round(usd_val, 2),
                    "wallet": wallet_addr,
                    "tx_hash": tx_hash,
                    "thesis_text": "",
                    "raw_text": "",
                    "source": "evm_wss",
                }
                if side == "sell" and rem_bal is not None:
                    total_pre = raw_amt + rem_bal
                    ev_payload["sold_pct"] = round(min(100.0, raw_amt / max(1, total_pre) * 100.0), 1)
                    ev_payload["remaining_pct"] = round(max(0.0, rem_bal / max(1, total_pre) * 100.0), 1)
                    ev_payload["has_balance"] = True
        if ev_payload is not None:
            try:
                await on_event(ev_payload)
            except Exception as exc:
                logger.debug("EVM WSS (%s) on_event error: %s", chain, type(exc).__name__)

    try:
        while not stop_event.is_set():
            raw_wallets = get_wallets() or {}
            wallets: dict[str, str] = {
                str(w).strip().lower(): str(h).strip().lstrip("@")
                for w, h in raw_wallets.items()
                if str(w).strip().lower().startswith("0x") and len(str(w).strip()) == 42 and str(h).strip()
            }
            if not wallets:
                try:
                    await asyncio.wait_for(stop_event.wait(), timeout=60.0)
                except asyncio.TimeoutError:
                    pass
                continue

            sorted_addrs = sorted(wallets.keys())
            topics_padded = ["0x" + ("0" * 24) + w[2:] for w in sorted_addrs]
            chunks = [topics_padded[i : i + 300] for i in range(0, len(topics_padded), 300)]

            req_id_to_side: dict[int, str] = {}
            sub_to_side: dict[str, str] = {}
            subscribed_at = time.monotonic()

            try:
                async with websockets.connect(
                    wss_url,
                    open_timeout=15,
                    ping_interval=25,
                    ping_timeout=20,
                    close_timeout=5,
                    max_size=2_097_152,
                ) as ws:
                    req_seq = 1
                    for side_key in ("buy", "sell"):
                        for chunk in chunks:
                            topic_filter = (
                                [ERC20_TRANSFER_TOPIC, None, chunk]
                                if side_key == "buy"
                                else [ERC20_TRANSFER_TOPIC, chunk, None]
                            )
                            req_id_to_side[req_seq] = side_key
                            await ws.send(
                                json.dumps(
                                    {
                                        "jsonrpc": "2.0",
                                        "id": req_seq,
                                        "method": "eth_subscribe",
                                        "params": ["logs", {"topics": topic_filter}],
                                    }
                                )
                            )
                            req_seq += 1

                    # Wait briefly for initial subscribe confirmations
                    expected_subs = req_seq - 1
                    ok_subs = 0
                    init_deadline = time.monotonic() + 10.0
                    while ok_subs < expected_subs and req_id_to_side and time.monotonic() < init_deadline:
                        rem = max(0.5, init_deadline - time.monotonic())
                        try:
                            raw_init = await asyncio.wait_for(ws.recv(), timeout=rem)
                        except asyncio.TimeoutError:
                            break
                        if not raw_init:
                            continue
                        try:
                            msg_i = json.loads(raw_init)
                        except Exception:
                            continue
                        if not isinstance(msg_i, dict):
                            continue
                        if "id" in msg_i and "result" in msg_i and msg_i.get("result"):
                            rid = int(msg_i["id"])
                            s_kind = req_id_to_side.pop(rid, "")
                            if s_kind:
                                sub_to_side[str(msg_i["result"])] = s_kind
                                ok_subs += 1
                        elif "id" in msg_i and msg_i.get("error"):
                            rid = int(msg_i["id"])
                            req_id_to_side.pop(rid, None)
                            logger.warning("EVM WSS (%s) eth_subscribe error: %s", chain.upper(), str(msg_i.get("error"))[:180])

                    if ok_subs == 0:
                        raise RuntimeError(f"no subscriptions accepted on {chain}")

                    logger.info(
                        "⚡ Подключён realtime EVM WSS (%s): %d кошельков (%d/%d подписок)",
                        chain.upper(),
                        len(wallets),
                        ok_subs,
                        expected_subs,
                    )
                    if on_health is not None:
                        on_health(health_name, True, "")
                    backoff = 3.0
                    consecutive_errors = 0

                    while not stop_event.is_set():
                        if (time.monotonic() - subscribed_at) >= 1800.0:
                            latest_w = get_wallets() or {}
                            latest_set = {
                                str(w).strip().lower()
                                for w in latest_w.keys()
                                if str(w).strip().lower().startswith("0x") and len(str(w).strip()) == 42
                            }
                            if latest_set != set(wallets.keys()):
                                logger.info("🔄 EVM WSS (%s): обновление списка кошельков (%d -> %d)", chain.upper(), len(wallets), len(latest_set))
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

                        if "id" in msg and "result" in msg and msg.get("result"):
                            rid = int(msg["id"])
                            s_kind = req_id_to_side.pop(rid, "")
                            if s_kind:
                                sub_to_side[str(msg["result"])] = s_kind
                            continue

                        if msg.get("method") != "eth_subscription":
                            continue
                        params = msg.get("params") or {}
                        sub_id = str(params.get("subscription") or "")
                        side = sub_to_side.get(sub_id, "")
                        if not side:
                            continue
                        lg = params.get("result")
                        if not isinstance(lg, dict) or lg.get("removed") is True:
                            continue
                        token_addr = str(lg.get("address") or "").strip().lower()
                        if not token_addr or token_addr in ignored_addrs or is_ignored_token(token_addr):
                            continue
                        topics = lg.get("topics")
                        if not isinstance(topics, list) or len(topics) != 3:
                            continue
                        wallet_addr = _topic_to_addr(topics[2] if side == "buy" else topics[1])
                        handle = wallets.get(wallet_addr)
                        if not handle:
                            continue
                        if side == "sell" and not is_sell_tracked(token_addr):
                            continue
                        tx_hash = str(lg.get("transactionHash") or "").strip().lower()
                        if not tx_hash:
                            continue
                        raw_amt_hint = _parse_hex_uint(lg.get("data"))
                        if raw_amt_hint is None or raw_amt_hint <= 0:
                            continue

                        dedup_key = (side, tx_hash, token_addr, wallet_addr)
                        if dedup_key in seen_tx_keys:
                            continue
                        if len(seen_tx_keys) > 2000:
                            for old_k in list(seen_tx_keys.keys())[:500]:
                                seen_tx_keys.pop(old_k, None)
                        seen_tx_keys[dedup_key] = time.monotonic()
                        if on_raw_log is not None:
                            try:
                                on_raw_log(chain, side)
                            except Exception:
                                pass

                        task = asyncio.create_task(_process_log(side, tx_hash, token_addr, wallet_addr, handle))
                        inflight.add(task)
                        task.add_done_callback(inflight.discard)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if stop_event.is_set():
                    break
                consecutive_errors += 1
                err_name = type(exc).__name__
                if on_health is not None:
                    on_health(health_name, False, err_name)
                wait_s = min(60.0, backoff * random.uniform(0.85, 1.15))
                logger.warning(
                    "EVM WSS (%s) отключён (#%d, повтор через %.0fс): %s",
                    chain.upper(),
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


def run_evm_multichain_wss_loops(
    client: httpx.AsyncClient,
    get_wallets: Callable[[], dict[str, str]],
    is_sell_tracked: Callable[[str], bool],
    fetch_token_price: Callable[[str, str], Awaitable[tuple[float, str]]],
    stop_event: asyncio.Event,
    on_event: Callable[[dict[str, Any]], Awaitable[None]],
    on_health: Callable[[str, bool, str], None] | None = None,
    chains: tuple[str, ...] = ("base", "bsc", "ethereum", "xlayer", "ink"),
    on_raw_log: Callable[[str, str], None] | None = None,
    on_drop: Callable[[str, str], None] | None = None,
) -> list[asyncio.Task[Any]]:
    """Запускает независимые realtime WSS-радары для указанных EVM-сетей."""
    tasks: list[asyncio.Task[Any]] = []
    for ch in chains:
        ch_low = str(ch or "").strip().lower()
        if ch_low not in EVM_WSS_CHAINS:
            continue
        tasks.append(
            asyncio.create_task(
                run_evm_chain_wss_loop(
                    client=client,
                    chain=ch_low,
                    get_wallets=get_wallets,
                    is_sell_tracked=is_sell_tracked,
                    fetch_token_price=fetch_token_price,
                    stop_event=stop_event,
                    on_event=on_event,
                    on_health=on_health,
                    on_raw_log=on_raw_log,
                    on_drop=on_drop,
                )
            )
        )
    return tasks
