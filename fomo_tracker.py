from __future__ import annotations

import asyncio
import html
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

logger = logging.getLogger("hex-oracle")

MULTICHAIN_IGNORED_SYMBOLS = {
    "ETH", "WETH", "USDC", "USDT", "DAI", "USDBC", "WBTC", "CBBTC",
    "BNB", "WBNB", "SOL", "WSOL", "USD1", "USDE", "SUSDE", "STETH", "WSTETH", "CBETH",
    "OKB", "WOKB", "USDG", "USDT0", "USD₮0", "XETH", "XBTC", "WETH.E", "USDC.E",
}

BLOCKED_KOL_HANDLES: frozenset[str] = frozenset({
    "cented",
    "decu",
    "orangie",
    "ansem",
    "blknoiz06",
})
BLOCKED_KOL_WALLETS: frozenset[str] = frozenset({
    "83b2lmf12alec92kur3dura8vvuklaxutml31acczncm",  # orangie SOL
    "0x0eb6f8e5c8bc7d5c920d485b7b3d52e56cdef21f",   # orangie EVM
})
_BLOCKED_KOL_RE = re.compile(r"^(?:cented|decu|orangie|ansem|blknoiz06)(?:[_.-]|\d|$)", re.IGNORECASE)


def is_blocked_kol_handle(handle: str, display_name: str = "") -> bool:
    """Permanent owner blocklist for noisy/farm KOLs (cented, decu, orangie, ansem)."""
    for raw in (handle, display_name):
        s = str(raw or "").strip().lstrip("@").lower()
        if not s:
            continue
        if s in BLOCKED_KOL_HANDLES or _BLOCKED_KOL_RE.match(s):
            return True
    return False


def is_blocked_kol_wallet(wallet: str) -> bool:
    w = str(wallet or "").strip().lower()
    return bool(w and w in BLOCKED_KOL_WALLETS)

_SOL_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_KEY_QS_RE = re.compile(r"([?&](?:key|api_key|api-key|apikey|token)=)[^&\s'\"]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)


def _redact_fomo_secrets(text: Any, secret: str = "") -> str:
    s = str(text or "")
    if secret and len(secret) >= 4:
        s = s.replace(secret, "<REDACTED>")
    try:
        from web_intel import _redact_secrets
        return _redact_secrets(s)
    except Exception:
        s = _KEY_QS_RE.sub(r"\1<REDACTED>", s)
        s = _BEARER_RE.sub(r"\1<REDACTED>", s)
        return s

ELYSIUM_RPC_URL = "https://rpc.elysium.kinetiq.xyz"
ELYSIUM_V4_POOL_MANAGER_HEX = "e2e105d3f7209a9da11f83ccf3e7398a753823f1"
V4_POOL_MANAGER_ADDR = "0x" + ELYSIUM_V4_POOL_MANAGER_HEX
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ERC1967_IMPL_SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
V4_INITIALIZE_TOPIC = "0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438"
V4_MODIFY_LIQUIDITY_TOPIC = "0xf208f4912782fd25c7f114ca3723a2d5dd6f3bcc3ac8db5af63baa85f711d5ec"

# Канонические безопасные Uniswap v4 хуки Elysium (проверено ончейн через PoolManager Initialize):
SAFE_V4_HOOKS = {
    "0x0000000000000000000000000000000000000000",  # Hookless vanilla Uniswap v4
    "0x6b1216a40b65c83e9c9e18a562c446697b8cf8ec",  # Main Elysium Launchpad Hook (0x38d3..cd15)
    "0xe0def4221b9840a610d4e7d55812a79a6431a8ec",  # Elysium Launchpad Hook (0xcde2..438f)
}

BURN_AND_ZERO_ADDRS = {
    "0x0000000000000000000000000000000000000000",
    "0x000000000000000000000000000000000000dead",
    "0x0000000000000000000000000000000000000001",
    "0x0000000000000000000000000000000000000002",
}

_EIP1167_RE = re.compile(r"363d3d373d3d3d363d73([0-9a-f]{40})5af43d82803e903d91602b57fd5bf3")

# Канонические шаблоны лаунчпадов Elysium (EIP-1167 clones), которые легитимно содержат адрес
# Uniswap v4 PoolManager для инициализации пула и НЕ являются v4-ловушкой вывода LP
SAFE_LAUNCHPAD_IMPLEMENTATIONS = {
    "0x10b0292fb853966d3039d80bbef98b1a9507f55f",  # Main Elysium Launchpad (0x38d3..cd15)
}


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


def _parse_hex_uint(data_val: Any) -> int | None:
    """Строго парсит непустой hex-uint из поля data ERC-20 лога; возвращает None для '0x' / мусора (например ERC-721)."""
    s = str(data_val or "").strip()
    if not s.startswith("0x") or len(s) <= 2:
        return None
    try:
        return int(s, 16)
    except ValueError:
        return None


async def _eth_get_code(client: httpx.AsyncClient, addr: str, timeout: float = 6.0) -> str | None:
    try:
        resp = await client.post(
            ELYSIUM_RPC_URL,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_getCode",
                "params": [addr, "latest"],
            },
            headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
            timeout=timeout,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        if isinstance(payload, dict) and isinstance(payload.get("result"), str):
            return payload["result"].lower()
    except Exception:
        pass
    return None


async def _resolve_proxy_impl(client: httpx.AsyncClient, token_addr: str, code: str) -> str | None:
    """Извлекает адрес implementation для EIP-1167 minimal proxy или ERC-1967 proxy."""
    m = _EIP1167_RE.search(code)
    if m:
        return "0x" + m.group(1)
    if len(code) > 1200:
        return None
    try:
        resp = await client.post(
            ELYSIUM_RPC_URL,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_getStorageAt",
                "params": [token_addr, ERC1967_IMPL_SLOT, "latest"],
            },
            headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
            timeout=5.0,
        )
        if resp.status_code == 200:
            payload = resp.json()
            res = payload.get("result") if isinstance(payload, dict) else None
            if isinstance(res, str) and res.startswith("0x") and len(res) == 66:
                impl = "0x" + res[-40:].lower()
                if impl not in BURN_AND_ZERO_ADDRS:
                    return impl
    except Exception:
        pass
    return None



_SOLANA_BURN_AND_AMM_ADDRS: set[str] = {
    "1nc1nerator11111111111111111111111111111111",
    "1111111111111111111111111111111111111111111",
    "5Q544fKrFoe6tsEbD7S8EmxGTJYAKtTVhAW5Q5pge4j1",
    "GpMZbSM2GgvTKHJirzeGfMFoaZ8UR2X7F4v8vHTvxFbL",
    "39azUYFWPz3VHgKCf3VChUwbpURdCHRxjWVowf5jUJjg",
}


_RUGCHECK_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_GOPLUS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _copy_sec_dict(src: dict[str, Any]) -> dict[str, Any]:
    out = dict(src)
    if isinstance(out.get("insider_holders"), set):
        out["insider_holders"] = set(out["insider_holders"])
    if isinstance(out.get("non_pool_holders"), list):
        out["non_pool_holders"] = list(out["non_pool_holders"])
    return out


async def check_solana_rugcheck(
    client: httpx.AsyncClient,
    mint: str,
    timeout: float = 4.5,
    pair_addresses: set[str] | None = None,
) -> dict[str, Any]:
    """
    Бесплатная ($0) проверка безопасности Solana-токена через RugCheck API:
    авто-блок при активном Mint/Freeze authority, незалоченной LP (<80%) или Top-10 > 35%.
    Учитывает и address (ATA), и owner (кошелёк/пул) для точного отсева LP-пулов.
    Fail-open при таймауте/недоступности RugCheck, чтобы не подвешивать поток.
    """
    res: dict[str, Any] = {
        "ok": False,
        "blocked": False,
        "reason": "",
        "mint_active": False,
        "freeze_active": False,
        "rugged": False,
        "danger_risks": [],
        "lp_locked_pct": None,
        "top10_pct": None,
        "top1_pct": None,
        "creator": "",
        "insider_holders": set(),
        "insider_networks_pct": 0.0,
        "non_pool_holders": [],
        "pool_pct": 0.0,
        "total_holders": 0,
        "graph_insiders_detected": 0,
        "creator_tokens_cnt": 0,
        "score_normalised": None,
        "sec_text": "",
    }
    clean_mint = str(mint or "").strip()
    if not clean_mint or not _SOL_MINT_RE.match(clean_mint):
        return res
    rc_key = clean_mint.lower()
    rc_hit = _RUGCHECK_CACHE.get(rc_key)
    if rc_hit and (time.monotonic() - rc_hit[0]) <= 90.0:
        return _copy_sec_dict(rc_hit[1])
    try:
        r = await client.get(
            f"https://api.rugcheck.xyz/v1/tokens/{clean_mint}/report",
            headers={"User-Agent": "hex-oracle/1.0", "Accept": "application/json"},
            timeout=timeout,
        )
        if r.status_code != 200:
            return res
        data = r.json()
        if not isinstance(data, dict):
            return res
        res["ok"] = True
        res["creator"] = str(data.get("creator") or "").strip()

        tok = data.get("token") if isinstance(data.get("token"), dict) else {}
        mint_auth = tok.get("mintAuthority") if "mintAuthority" in tok else data.get("mintAuthority")
        freeze_auth = tok.get("freezeAuthority") if "freezeAuthority" in tok else data.get("freezeAuthority")
        mint_active = bool(mint_auth and str(mint_auth).strip() not in ("", "null", "None"))
        freeze_active = bool(freeze_auth and str(freeze_auth).strip() not in ("", "null", "None"))
        res["mint_active"] = mint_active
        res["freeze_active"] = freeze_active

        # Собираем известные пулы/маркеты/сжигания (в т.ч. переданные pair_addresses с DexScreener)
        pool_addrs: set[str] = set(_SOLANA_BURN_AND_AMM_ADDRS)
        for pa in (pair_addresses or set()):
            ps = str(pa or "").strip()
            if ps:
                pool_addrs.add(ps)
        lp_locked_vals: list[float] = []
        markets = data.get("markets") if isinstance(data.get("markets"), list) else []
        for m in markets:
            if not isinstance(m, dict):
                continue
            for pk_key in ("pubkey", "marketAuthority", "mintLP"):
                pk = str(m.get(pk_key) or "").strip()
                if pk:
                    pool_addrs.add(pk)
            lp_obj = m.get("lp") if isinstance(m.get("lp"), dict) else {}
            for lk in ("lpLockedPct", "lockedPct"):
                if lk in lp_obj and lp_obj.get(lk) is not None:
                    lp_locked_vals.append(_safe_float(lp_obj.get(lk), 0.0))
            for lk_addr in ("quoteMint", "baseMint", "lpMint", "lpLocker", "baseVault", "quoteVault"):
                la = str(lp_obj.get(lk_addr) or "").strip()
                if la:
                    pool_addrs.add(la)
            for lk_h in (lp_obj.get("holders") if isinstance(lp_obj, dict) else []) or []:
                if isinstance(lk_h, dict) and lk_h.get("address"):
                    pool_addrs.add(str(lk_h["address"]).strip())

        lp_locked_pct = max(lp_locked_vals) if lp_locked_vals else None
        res["lp_locked_pct"] = lp_locked_pct

        known_accounts = data.get("knownAccounts") if isinstance(data.get("knownAccounts"), dict) else {}
        top_holders = data.get("topHolders") if isinstance(data.get("topHolders"), list) else []

        def _is_pool_account(addr_s: str) -> bool:
            if not addr_s:
                return False
            if addr_s in pool_addrs:
                return True
            ka = known_accounts.get(addr_s) if isinstance(known_accounts.get(addr_s), dict) else {}
            ka_type = str(ka.get("type") or "").upper()
            ka_name = str(ka.get("name") or "").lower()
            if ka_type in ("AMM", "DEX", "LP", "POOL", "LOCKER", "BURN", "VAULT", "PROGRAM"):
                return True
            return any(
                w in ka_name
                for w in ("raydium", "orca", "meteora", "pump", "pumpswap", "liquidity", "pool", "burn", "vault", "streamflow")
            )

        owner_pcts: dict[str, dict[str, Any]] = {}
        insider_holders: set[str] = set()
        pool_pct_sum = 0.0
        for h in top_holders:
            if not isinstance(h, dict):
                continue
            ata_addr = str(h.get("address") or "").strip()
            owner_addr = str(h.get("owner") or "").strip()
            pct = _safe_float(h.get("pct"), 0.0)
            if pct <= 0.0:
                continue
            if _is_pool_account(ata_addr) or _is_pool_account(owner_addr):
                pool_pct_sum += pct
                continue
            key_owner = owner_addr or ata_addr
            if not key_owner:
                continue
            is_ins = bool(h.get("insider"))
            if is_ins and owner_addr:
                insider_holders.add(owner_addr)
            cur_o = owner_pcts.get(key_owner)
            if cur_o is None:
                owner_pcts[key_owner] = {
                    "owner": owner_addr or ata_addr,
                    "ata": ata_addr,
                    "pct": pct,
                    "insider": is_ins,
                }
            else:
                cur_o["pct"] += pct
                cur_o["insider"] = bool(cur_o["insider"] or is_ins)

        sorted_people = sorted(owner_pcts.values(), key=lambda x: float(x["pct"]), reverse=True)
        non_pool_pcts = [float(x["pct"]) for x in sorted_people[:10]]
        top10_pct = round(sum(non_pool_pcts), 1) if non_pool_pcts else None
        top1_pct = round(non_pool_pcts[0], 1) if non_pool_pcts else None

        insider_net_pct = 0.0
        ins_nets = data.get("insiderNetworks")
        if isinstance(ins_nets, list):
            for net in ins_nets:
                if isinstance(net, dict):
                    insider_net_pct += _safe_float(net.get("tokenPercentage") or net.get("pct"), 0.0)

        res["top10_pct"] = top10_pct
        res["top1_pct"] = top1_pct
        res["insider_holders"] = insider_holders
        res["insider_networks_pct"] = round(insider_net_pct, 1)
        res["non_pool_holders"] = sorted_people[:20]
        res["pool_pct"] = round(pool_pct_sum, 1)
        res["total_holders"] = _safe_int(data.get("totalHolders"), 0)
        res["graph_insiders_detected"] = _safe_int(data.get("graphInsidersDetected"), 0)
        ct_raw = data.get("creatorTokens")
        res["creator_tokens_cnt"] = len(ct_raw) if isinstance(ct_raw, list) else 0
        res["score_normalised"] = data.get("score_normalised")

        rugged = bool(data.get("rugged"))
        raw_risks = data.get("risks") if isinstance(data.get("risks"), list) else []
        danger_names: list[str] = []
        _crit_kw = (
            "copycat", "single holder", "creator", "honeypot", "low liquidity",
            "high holder", "top 10", "mutable", "insider", "rug", "freeze", "mint",
        )
        for rk in raw_risks:
            if not isinstance(rk, dict):
                continue
            lvl = str(rk.get("level") or "").strip().lower()
            if lvl not in ("danger", "critical", "error"):
                continue
            r_name = str(rk.get("name") or "").strip()
            r_desc = str(rk.get("description") or "").strip()
            hay = f"{r_name} {r_desc}".lower()
            if r_name and any(kw in hay for kw in _crit_kw):
                danger_names.append(r_name[:36])
        res["rugged"] = rugged
        res["danger_risks"] = danger_names[:3]

        reasons: list[str] = []
        if rugged:
            reasons.append("RugCheck: RUGGED")
        for dn in res["danger_risks"]:
            if dn not in reasons:
                reasons.append(dn)
        if mint_active:
            reasons.append("Mint enabled")
        if freeze_active:
            reasons.append("Freeze enabled")
        if lp_locked_pct is not None and lp_locked_pct < 80.0:
            reasons.append(f"LP lock {lp_locked_pct:.0f}%")
        if top10_pct is not None and top10_pct > 35.0:
            reasons.append(f"Top-10 {top10_pct:.0f}%")

        if reasons:
            res["blocked"] = True
            res["reason"] = " · ".join(reasons[:4])
        else:
            res["sec_text"] = ""
        if res.get("ok"):
            if len(_RUGCHECK_CACHE) > 300:
                for old_k in list(_RUGCHECK_CACHE.keys())[:100]:
                    _RUGCHECK_CACHE.pop(old_k, None)
            _RUGCHECK_CACHE[rc_key] = (time.monotonic(), _copy_sec_dict(res))
    except Exception as exc:
        logger.debug("RugCheck недоступен для %s: %s", clean_mint[:8], exc)
    return res


_GOPLUS_CHAIN_IDS: dict[str, str] = {
    "ethereum": "1",
    "bsc": "56",
    "base": "8453",
    "xlayer": "196",
}
_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


async def check_evm_multichain_security(
    client: httpx.AsyncClient,
    chain: str,
    token_address: str,
    timeout: float = 3.0,
    strict_traps: bool = True,
) -> dict[str, Any]:
    """
    Бесплатная ($0) GoPlus проверка безопасности для Base / Ethereum / BSC:
    ловит honeypot, высокие налоги (>=10%), mintable, proxy, reclaim ownership и Top-1/Top-10/Top-20 холдеров.
    Fail-open при таймауте или сбое API (caller firewall enforces fail-closed!).
    """
    res: dict[str, Any] = {
        "ok": False,
        "blocked": False,
        "reason": "",
        "is_honeypot": False,
        "cannot_buy": False,
        "cannot_sell_all": False,
        "owner_change_balance": False,
        "selfdestruct": False,
        "transfer_pausable": False,
        "slippage_modifiable": False,
        "is_blacklisted": False,
        "hidden_owner": False,
        "buy_tax_pct": 0.0,
        "sell_tax_pct": 0.0,
        "is_mintable": False,
        "is_proxy": False,
        "can_reclaim": False,
        "creator_address": "",
        "dev_pct": 0.0,
        "top1_pct": 0.0,
        "top10_pct": 0.0,
        "top20_pct": 0.0,
        "top_people_holders": [],
        "holder_count": 0,
        "lp_locked_pct": None,
        "sec_text": "",
    }
    chain_num = _GOPLUS_CHAIN_IDS.get(str(chain or "").strip().lower())
    ca = str(token_address or "").strip().lower()
    if not chain_num or not _EVM_ADDR_RE.match(ca):
        return res
    gp_key = f"{chain_num}:{ca}:{1 if strict_traps else 0}"
    gp_hit = _GOPLUS_CACHE.get(gp_key)
    if gp_hit and (time.monotonic() - gp_hit[0]) <= 90.0:
        return dict(gp_hit[1])
    try:
        r = await client.get(
            f"https://api.gopluslabs.io/api/v1/token_security/{chain_num}",
            params={"contract_addresses": ca},
            headers={"User-Agent": "hex-oracle/1.0", "Accept": "application/json"},
            timeout=timeout,
        )
        if r.status_code != 200:
            return res
        payload = r.json()
        if not isinstance(payload, dict) or payload.get("code") != 1:
            return res
        raw_res = payload.get("result")
        if not isinstance(raw_res, dict) or not raw_res:
            return res
        d = raw_res.get(ca)
        if not isinstance(d, dict):
            d = next((v for v in raw_res.values() if isinstance(v, dict)), None)
        if not isinstance(d, dict):
            return res

        res["ok"] = True
        is_honeypot = str(d.get("is_honeypot") or "0") == "1"
        cannot_buy = str(d.get("cannot_buy") or "0") == "1"
        cannot_sell_all = str(d.get("cannot_sell_all") or "0") == "1"
        owner_change_balance = str(d.get("owner_change_balance") or "0") == "1"
        selfdestruct = str(d.get("selfdestruct") or "0") == "1"
        transfer_pausable = str(d.get("transfer_pausable") or "0") == "1"
        slippage_modifiable = str(d.get("slippage_modifiable") or "0") == "1"
        is_blacklisted = str(d.get("is_blacklisted") or "0") == "1"
        hidden_owner = str(d.get("hidden_owner") or "0") == "1"
        buy_tax = round(_safe_float(d.get("buy_tax"), 0.0) * 100.0, 1)
        sell_tax = round(_safe_float(d.get("sell_tax"), 0.0) * 100.0, 1)
        is_mintable = str(d.get("is_mintable") or "0") == "1"
        is_proxy = str(d.get("is_proxy") or "0") == "1"
        can_reclaim = str(d.get("can_take_back_ownership") or "0") == "1"
        creator_address = str(d.get("creator_address") or "").strip().lower()
        if not _EVM_ADDR_RE.match(creator_address):
            creator_address = ""
        dev_pct = round(_safe_float(d.get("creator_percent"), 0.0) * 100.0, 1)
        holder_count = _safe_int(d.get("holder_count"), 0)

        people_rows: list[dict[str, Any]] = []
        for h in d.get("holders") or []:
            if not isinstance(h, dict):
                continue
            h_addr = str(h.get("address") or "").strip().lower()
            if h_addr in BURN_AND_ZERO_ADDRS or str(h.get("is_contract") or "0") == "1":
                continue
            pct = max(0.0, _safe_float(h.get("percent"), 0.0) * 100.0)
            if pct > 0.0:
                people_rows.append({"address": h_addr, "pct": round(pct, 2)})
        people_rows.sort(key=lambda x: float(x["pct"]), reverse=True)
        people_pcts = [float(x["pct"]) for x in people_rows]
        top1_pct = round(min(100.0, people_pcts[0]), 1) if people_pcts else 0.0
        top10_pct = round(min(100.0, sum(people_pcts[:10])), 1) if people_pcts else 0.0
        top20_pct = round(min(100.0, sum(people_pcts[:20])), 1) if people_pcts else 0.0

        lp_holders = d.get("lp_holders")
        lp_locked_pct: float | None = None
        if isinstance(lp_holders, list) and lp_holders:
            locked_sum = 0.0
            for lh in lp_holders:
                if not isinstance(lh, dict):
                    continue
                l_addr = str(lh.get("address") or "").strip().lower()
                if str(lh.get("is_locked") or "0") == "1" or l_addr in BURN_AND_ZERO_ADDRS:
                    locked_sum += max(0.0, _safe_float(lh.get("percent"), 0.0) * 100.0)
            lp_locked_pct = round(min(100.0, locked_sum), 1)

        res["is_honeypot"] = is_honeypot
        res["cannot_buy"] = cannot_buy
        res["cannot_sell_all"] = cannot_sell_all
        res["owner_change_balance"] = owner_change_balance
        res["selfdestruct"] = selfdestruct
        res["transfer_pausable"] = transfer_pausable
        res["slippage_modifiable"] = slippage_modifiable
        res["is_blacklisted"] = is_blacklisted
        res["hidden_owner"] = hidden_owner
        res["buy_tax_pct"] = buy_tax
        res["sell_tax_pct"] = sell_tax
        res["is_mintable"] = is_mintable
        res["is_proxy"] = is_proxy
        res["can_reclaim"] = can_reclaim
        res["creator_address"] = creator_address
        res["dev_pct"] = dev_pct
        res["top1_pct"] = top1_pct
        res["top10_pct"] = top10_pct
        res["top20_pct"] = top20_pct
        res["top_people_holders"] = people_rows[:20]
        res["holder_count"] = holder_count
        res["lp_locked_pct"] = lp_locked_pct

        if is_honeypot:
            res["blocked"] = True
            res["reason"] = "Honeypot"
        elif cannot_buy:
            res["blocked"] = True
            res["reason"] = "Cannot buy"
        elif cannot_sell_all:
            res["blocked"] = True
            res["reason"] = "Cannot sell all"
        elif owner_change_balance:
            res["blocked"] = True
            res["reason"] = "Owner modifies balances"
        elif selfdestruct:
            res["blocked"] = True
            res["reason"] = "Selfdestruct"
        elif transfer_pausable:
            res["blocked"] = True
            res["reason"] = "Trading pausable"
        elif sell_tax >= 10.0:
            res["blocked"] = True
            res["reason"] = f"Sell tax {sell_tax:.0f}%"
        elif buy_tax >= 10.0:
            res["blocked"] = True
            res["reason"] = f"Buy tax {buy_tax:.0f}%"
        elif top10_pct >= 38.0:
            res["blocked"] = True
            res["reason"] = f"Top-10 {top10_pct:.0f}%"
        elif top1_pct >= 12.0:
            res["blocked"] = True
            res["reason"] = f"Top-1 {top1_pct:.0f}%"
        elif lp_locked_pct is not None and lp_locked_pct < 50.0 and holder_count < 1500 and not (lp_locked_pct == 0.0 and holder_count >= 150):
            res["blocked"] = True
            res["reason"] = f"LP lock {lp_locked_pct:.0f}%"
        elif strict_traps and is_mintable:
            res["blocked"] = True
            res["reason"] = "Mintable"
        elif strict_traps and can_reclaim:
            res["blocked"] = True
            res["reason"] = "Can reclaim owner"
        elif strict_traps and hidden_owner:
            res["blocked"] = True
            res["reason"] = "Hidden owner"
        elif strict_traps and is_blacklisted:
            res["blocked"] = True
            res["reason"] = "Blacklist"
        elif strict_traps and slippage_modifiable:
            res["blocked"] = True
            res["reason"] = "Modifiable tax"
        elif strict_traps and is_proxy:
            res["blocked"] = True
            res["reason"] = "Proxy contract"

        flags: list[str] = []
        if buy_tax >= 2.0 or sell_tax >= 2.0:
            flags.append(f"Tax {buy_tax:.0f}/{sell_tax:.0f}%")
        if slippage_modifiable:
            flags.append("Modifiable tax")
        if is_blacklisted:
            flags.append("Blacklist")
        if is_mintable:
            flags.append("Mint")
        if can_reclaim:
            flags.append("Reclaim")
        if hidden_owner:
            flags.append("Hidden owner")
        if is_proxy:
            flags.append("Proxy")
        if top1_pct >= 6.0:
            flags.append(f"Top-1 {top1_pct:.0f}%")

        if top10_pct >= 50.0:
            flags.append(f"Top-10 {top10_pct:.0f}%")

        if flags:
            res["sec_text"] = "⚠️ " + " · ".join(flags[:3])
        else:
            res["sec_text"] = ""
        if res.get("ok"):
            if len(_GOPLUS_CACHE) > 300:
                for old_k in list(_GOPLUS_CACHE.keys())[:100]:
                    _GOPLUS_CACHE.pop(old_k, None)
            _GOPLUS_CACHE[gp_key] = (time.monotonic(), dict(res))
    except Exception as exc:
        logger.debug("GoPlus недоступен для %s (%s): %s", ca[:10], chain, exc)
    return res


# Сигнатуры реальных DEX Swap событий (Uniswap v2, v3, v4, PancakeSwap v3),
# чтобы на 100% отсекать скамерские рассылки фейк-аирдропов на кошельки топов
DEX_SWAP_TOPICS = {
    "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",  # Uniswap v2 Swap
    "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67",  # Uniswap v3 Swap
    "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83",  # Pancake v3 Swap
    "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f",  # Uniswap v4 Swap
}

# Базовые/газовые/мостовые стейблкоины и инфраструктурные токены Elysium (проверено ончейн через Explorer/RPC)
IGNORED_ELYSIUM_TOKENS: set[str] = {
    "0x0000000000000000000000000000000000000000",  # HYPE (native)
    "0x4200000000000000000000000000000000000006",  # WETH (predeploy)
    "0xe45a355d9e9cad2ad85f2d03e3ee3102a036acf0",  # KNTQ (Kinetiq Governance)
    "0xf2012a08b042c6a555880025a2e36bbae7f8aecd",  # sKNTQ (Staked KNTQ)
    "0xba876237b0f021a6c6d852d6c26e107997cc5e81",  # WHYPE (canonical)
    "0x5ab377328592c03b5e7adb09254adb043f91fa11",  # WHYPE (wrapped HYPE)
    "0xb47c4c8f73f009cc0c0d3f92b388d13e293f0b65",  # USDC (bridged)
    "0x87e904a076fb98eed283ae3e3410507ce95a9326",  # USDH (bridged stable)
    "0x248888d396a546a69a188f3deb476964e581e9d0",  # kHYPE (Kinetiq Staked HYPE)
    "0x119e8ab9f722295dc32f284ef8d4cf95671c485e",  # vkHYPE (Kinetiq Earn Vault)
    "0xa60a69b0508500a0181c299ba4eac4b81e19ac96",  # kmHYPE (Kinetiq Markets LST)
    "0xe9c29585eae4b9a55b02a9605aea892b40d972e8",  # UBTC (Unit Bitcoin)
    "0x7a66a75fe41bc26867c17fe1bc7d1c076ebd4ecd",  # UETH (Unit Ethereum)
    "0xd78ec40ac7412069ca0f223413c7e5e1d18f4315",  # USOL (Unit Solana)
}

IGNORED_TOKEN_SYMBOLS: set[str] = {
    "USDC",
    "USDT",
    "USDT0",
    "USDH",
    "USDE",
    "DAI",
    "WETH",
    "UETH",
    "WBTC",
    "UBTC",
    "WHYPE",
    "KHYPE",
    "KNTQ",
    "SKNTQ",
    "VKHYPE",
    "KMHYPE",
    "USOL",
    "ETH",
    "HYPE",
}


def is_ignored_token(token_address: str, symbol: str = "") -> bool:
    """Возвращает True для стейблкоинов, мостовых мажоров и инфраструктурных токенов Elysium."""
    ca = str(token_address or "").strip().lower()
    if ca and ca in IGNORED_ELYSIUM_TOKENS:
        return True
    sym = str(symbol or "").strip().lstrip("$").upper()
    if sym and sym in IGNORED_TOKEN_SYMBOLS:
        return True
    return False

# Подтверждённые топ-снайперы по реальной статистике Elysium (30–50% винрейт 2x–3x+):
# их одиночные входы выделяются значком ⭐️ и проходят от $150+
VIP_FOMO_TRADERS = {
    "realred",
    "saddamhodlssein",
    "remusofmars",
    "prevaile",
    "0xsneakky",
    "jebbas",
    "cxcinvest",
    "iruletrenches",
}

# Шумные лудоманы (много сделок с низким винрейтом): не шлют одиночные алерты,
# но продолжают учитываться для подсчёта КОМБО
MUTED_SOLO_TRADERS = {
    "russiankitty",
    "31337___",
    "furiogiuntareal",
}


def explorer_address_url(chain_id: str, address: str) -> str:
    c = (chain_id or "").lower()
    if c == "elysium":
        return f"https://elysium.kinetiq.xyz/explorer/address/{address}"
    if c == "solana":
        return f"https://solscan.io/account/{address}"
    if c == "base":
        return f"https://basescan.org/address/{address}"
    if c == "bsc":
        return f"https://bscscan.com/address/{address}"
    if c in ("xlayer", "x-layer"):
        return f"https://www.oklink.com/xlayer/address/{address}"
    if c == "ink":
        return f"https://explorer.inkonchain.com/address/{address}"
    return f"https://etherscan.io/address/{address}"


def explorer_tx_url(chain_id: str, tx_hash: str) -> str:
    c = (chain_id or "").lower()
    if c == "elysium":
        return f"https://elysium.kinetiq.xyz/explorer/tx/{tx_hash}"
    if c == "solana":
        return f"https://solscan.io/tx/{tx_hash}"
    if c == "base":
        return f"https://basescan.org/tx/{tx_hash}"
    if c == "bsc":
        return f"https://bscscan.com/tx/{tx_hash}"
    if c in ("xlayer", "x-layer"):
        return f"https://www.oklink.com/xlayer/tx/{tx_hash}"
    if c == "ink":
        return f"https://explorer.inkonchain.com/tx/{tx_hash}"
    return f"https://etherscan.io/tx/{tx_hash}"


def _has_real_fomo_uid(uid: Any) -> bool:
    s = str(uid or "").strip()
    return bool(s) and not s.lower().startswith("fomo_")


def _trader_priority(item: dict[str, Any]) -> tuple[int, int, int]:
    """Приоритет записи при конфликте EVM/Solana адресов: верифицированный FOMO > slotshark fomo_verified > csv_aug > больше подписчиков."""
    if _has_real_fomo_uid(item.get("userId")):
        real_uid = 2
    elif item.get("fomo_verified"):
        real_uid = 1
    else:
        real_uid = 0
    wins = item.get("windows") or []
    not_csv_only = 0 if (wins == ["csv_aug"] and real_uid == 0) else 1
    followers = _safe_int(item.get("followers"), 0)
    return (real_uid, not_csv_only, followers)


def _merge_trader_metadata(winner: dict[str, Any], donor: dict[str, Any]) -> None:
    """Доливает недостающие кошельки, баланс, PnL и окна при дедупликации записей."""
    if not winner.get("solana") and donor.get("solana"):
        winner["solana"] = donor["solana"]
    if not winner.get("evm") and donor.get("evm"):
        winner["evm"] = donor["evm"]
    if not winner.get("fomo_verified") and donor.get("fomo_verified"):
        winner["fomo_verified"] = True
    w_bal = _safe_float(winner.get("balance_usd"), 0.0)
    d_bal = _safe_float(donor.get("balance_usd"), 0.0)
    if d_bal > w_bal:
        winner["balance_usd"] = round(d_bal, 1)
    d_fol = _safe_int(donor.get("followers"), 0)
    if d_fol > _safe_int(winner.get("followers"), 0):
        winner["followers"] = d_fol
    for pf in ("pnl_24h", "pnl_7d", "pnl_30d", "pnl_all", "rank_24h", "rank_7d", "rank_30d", "rank_all"):
        if winner.get(pf) is None and donor.get(pf) is not None:
            winner[pf] = donor[pf]
    w_wins = list(winner.get("windows") or [])
    for w in (donor.get("windows") or []):
        if w not in w_wins:
            w_wins.append(w)
    if w_wins:
        winner["windows"] = w_wins


def clean_fomo_kols_data(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """
    Дедуплицирует fomo_kols.json по EVM-адресу (оставляя приоритетный верифицированный FOMO-профиль),
    очищает фейковые userId вида 'fomo_*' и сортирует по убыванию followers.
    """
    by_handle: dict[str, dict[str, Any]] = {}
    by_evm: dict[str, dict[str, Any]] = {}
    removed_dups = 0
    cleaned_uids = 0

    # Сначала сортируем по убыванию приоритета, чтобы верифицированные профили шли первыми
    valid_items = [dict(x) for x in items if isinstance(x, dict) and str(x.get("handle") or "").strip()]
    valid_items.sort(key=_trader_priority, reverse=True)

    for item in valid_items:
        uid = item.get("userId")
        if uid is not None and not _has_real_fomo_uid(uid):
            item["userId"] = None
            cleaned_uids += 1
        h_key = str(item["handle"]).strip().lower()
        evm = str(item.get("evm") or "").strip().lower()
        if evm.startswith("0x") and len(evm) == 42:
            item["evm"] = evm
        else:
            evm = ""
            if item.get("evm") is not None:
                item["evm"] = None

        if evm and evm in by_evm:
            winner = by_evm[evm]
            _merge_trader_metadata(winner, item)
            removed_dups += 1
            continue

        if h_key in by_handle:
            winner = by_handle[h_key]
            _merge_trader_metadata(winner, item)
            removed_dups += 1
            continue

        by_handle[h_key] = item
        if evm:
            by_evm[evm] = item

    cleaned_rows = sorted(
        by_handle.values(),
        key=lambda x: _safe_int(x.get("followers"), 0),
        reverse=True,
    )
    return cleaned_rows, {
        "before": len(items),
        "after": len(cleaned_rows),
        "removed_dup_evms": removed_dups,
        "cleaned_fake_uids": cleaned_uids,
    }


class FomoDirectory:
    """База верифицированных кошельков топ-трейдеров fomo.family (EVM + Solana)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.by_handle: dict[str, dict[str, Any]] = {}
        self.by_evm: dict[str, dict[str, Any]] = {}
        self.by_solana: dict[str, dict[str, Any]] = {}
        self.external_sol_kols: list[dict[str, Any]] = []
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            items = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(items, list):
                return
            self.by_handle.clear()
            self.by_evm.clear()
            self.by_solana.clear()
            self.external_sol_kols.clear()
            for item in items:
                if not isinstance(item, dict) or not item.get("handle"):
                    continue
                if is_blocked_kol_handle(str(item.get("handle") or ""), str(item.get("displayName") or "")):
                    continue
                if is_blocked_kol_wallet(str(item.get("solana") or "")) or is_blocked_kol_wallet(str(item.get("evm") or "")):
                    continue
                self._index_item(item)
            logger.info(
                "Загружена база FOMO: %d трейдеров (%d EVM, %d Solana)",
                len(self.by_handle),
                len(self.by_evm),
                len(self.by_solana),
            )
        except Exception as exc:
            logger.error("Не удалось загрузить %s: %s", self.path, exc)

    def _index_item(self, item: dict[str, Any]) -> None:
        h_key = str(item["handle"]).strip().lower()
        existing_h = self.by_handle.get(h_key)
        if existing_h is None or _trader_priority(item) >= _trader_priority(existing_h):
            self.by_handle[h_key] = item

        evm = str(item.get("evm") or "").strip().lower()
        if evm.startswith("0x") and len(evm) == 42:
            item["evm"] = evm
            cur_evm = self.by_evm.get(evm)
            if (
                cur_evm is None
                or str(cur_evm.get("handle") or "").strip().lower() == h_key
                or _trader_priority(item) > _trader_priority(cur_evm)
            ):
                self.by_evm[evm] = item

        sol = str(item.get("solana") or "").strip()
        if len(sol) >= 32:
            item["solana"] = sol
            cur_sol = self.by_solana.get(sol)
            if (
                cur_sol is None
                or str(cur_sol.get("handle") or "").strip().lower() == h_key
                or _trader_priority(item) > _trader_priority(cur_sol)
            ):
                self.by_solana[sol] = item

    def _harvested_count(self) -> int:
        return sum(
            1
            for it in self.by_handle.values()
            if "elysium_holders" in (it.get("windows") or [])
        )

    def merge_social_trading_traders(self, entries: list[dict[str, Any]], *, source: str = "") -> int:
        """
        Merges live social-trading rosters (FOMO v2 REST leaderboard & Pump.fun official paid callouts)
        in memory without overwriting Git fomo_kols.json, enforcing the permanent KOL blocklist.
        """
        if not isinstance(entries, list):
            return 0
        src_tag = str(source or "").strip().lower()
        keep_other = [
            it
            for it in self.external_sol_kols
            if isinstance(it, dict)
            and (not src_tag or str(it.get("external_source") or "").strip().lower() != src_tag)
            and not is_blocked_kol_handle(str(it.get("handle") or ""), str(it.get("displayName") or ""))
            and not is_blocked_kol_wallet(str(it.get("solana") or ""))
            and not is_blocked_kol_wallet(str(it.get("evm") or ""))
        ]
        ordered_new: list[dict[str, Any]] = []
        seen_keys: set[str] = {str(x.get("solana") or "") for x in keep_other if x.get("solana")}
        added = 0

        for raw in entries:
            if not isinstance(raw, dict):
                continue
            eff_src = str(src_tag or raw.get("external_source") or "").strip().lower()
            h_raw = str(raw.get("handle") or "").strip().lstrip("@")
            disp_raw = str(raw.get("displayName") or "").strip()
            sol = str(raw.get("solana") or "").strip()
            evm = str(raw.get("evm") or "").strip().lower()
            if not h_raw:
                continue
            if is_blocked_kol_handle(h_raw, disp_raw):
                continue
            if is_blocked_kol_wallet(sol) or is_blocked_kol_wallet(evm):
                continue
            has_sol = len(sol) >= 32 and not sol.startswith("0x")
            has_evm = evm.startswith("0x") and len(evm) == 42
            if not has_sol and not has_evm:
                continue

            if eff_src == "fomo_live":
                cur = (
                    (self.by_solana.get(sol) if has_sol else None)
                    or (self.by_evm.get(evm) if has_evm else None)
                    or self.by_handle.get(h_raw.lower())
                )
                if isinstance(cur, dict):
                    if cur.get("external_source") not in ("pumpfun",):
                        cur["fomo_verified"] = True
                    for fk in ("pnl_24h", "pnl_7d", "pnl_30d", "followers", "trades", "fomo_live_rank", "x_url"):
                        if raw.get(fk) is not None and raw.get(fk) != "":
                            cur[fk] = raw[fk]
                    if has_sol and not cur.get("solana"):
                        cur["solana"] = sol
                        self.by_solana[sol] = cur
                    if has_evm and not cur.get("evm"):
                        cur["evm"] = evm
                        self.by_evm[evm] = cur
                    if has_sol and sol not in seen_keys:
                        seen_keys.add(sol)
                        ordered_new.append(cur)
                    continue

                item_f: dict[str, Any] = {
                    "handle": h_raw,
                    "displayName": disp_raw or h_raw,
                    "userId": str(raw.get("userId") or ""),
                    "solana": sol if has_sol else "",
                    "evm": evm if has_evm else "",
                    "followers": int(raw.get("followers") or 0),
                    "trades": int(raw.get("trades") or 0),
                    "pnl_24h": float(raw.get("pnl_24h") or 0.0) if raw.get("pnl_24h") is not None else None,
                    "pnl_7d": float(raw.get("pnl_7d") or 0.0) if raw.get("pnl_7d") is not None else None,
                    "pnl_30d": float(raw.get("pnl_30d") or 0.0) if raw.get("pnl_30d") is not None else None,
                    "fomo_live_rank": int(raw.get("fomo_live_rank") or 0),
                    "fomo_verified": True,
                    "external_source": "fomo_live",
                }
                self._index_item(item_f)
                if has_sol and sol not in seen_keys:
                    seen_keys.add(sol)
                    ordered_new.append(item_f)
                added += 1
                continue

            if not has_sol or sol in seen_keys:
                continue
            cur_sol = self.by_solana.get(sol)
            if isinstance(cur_sol, dict):
                if cur_sol.get("external_source") == "pumpfun":
                    for pk in ("pumpfun_paid_usdc", "pumpfun_payouts", "pumpfun_score", "pumpfun_callouts", "x_url"):
                        if pk in raw and raw[pk] not in (None, ""):
                            cur_sol[pk] = raw[pk]
                else:
                    cur_sol["pumpfun_verified"] = True
                    for pk in ("pumpfun_paid_usdc", "pumpfun_payouts", "pumpfun_score", "pumpfun_callouts"):
                        if raw.get(pk) is not None:
                            cur_sol[pk] = raw[pk]
                seen_keys.add(sol)
                ordered_new.append(cur_sol)
                continue

            cand_handle = h_raw
            h_key = cand_handle.lower()
            existing_h = self.by_handle.get(h_key)
            if isinstance(existing_h, dict) and str(existing_h.get("solana") or "").strip() != sol:
                cand_handle = f"{h_raw}_pf"
                h_key = cand_handle.lower()
                existing_h2 = self.by_handle.get(h_key)
                if isinstance(existing_h2, dict) and str(existing_h2.get("solana") or "").strip() != sol:
                    cand_handle = f"{h_raw}_{sol[:4]}"
                    h_key = cand_handle.lower()
            item_pf: dict[str, Any] = {
                "handle": cand_handle,
                "x_url": str(raw.get("x_url") or "").strip(),
                "solana": sol,
                "pumpfun_paid_usdc": float(raw.get("pumpfun_paid_usdc") or 0.0),
                "pumpfun_payouts": int(raw.get("pumpfun_payouts") or 0),
                "pumpfun_score": float(raw.get("pumpfun_score") or 0.0),
                "pumpfun_callouts": int(raw.get("pumpfun_callouts") or 0),
                "fomo_verified": False,
                "pumpfun_verified": True,
                "external_source": "pumpfun",
            }
            self.by_handle[h_key] = item_pf
            self.by_solana[sol] = item_pf
            seen_keys.add(sol)
            ordered_new.append(item_pf)
            added += 1

        self.external_sol_kols = ordered_new + keep_other
        return added

    def save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            rows = sorted(
                (
                    x
                    for x in self.by_handle.values()
                    if isinstance(x, dict)
                    and x.get("external_source") not in ("pumpfun", "fomo_live")
                    and not is_blocked_kol_handle(str(x.get("handle") or ""), str(x.get("displayName") or ""))
                ),
                key=lambda x: _safe_int(x.get("followers"), 0),
                reverse=True,
            )
            tmp.write_text(
                json.dumps(rows, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.path)
        except Exception as exc:
            logger.error("Ошибка сохранения %s: %s", self.path, exc)

    def lookup_wallet(self, address: str) -> dict[str, Any] | None:
        if not address:
            return None
        addr = address.strip()
        if addr.startswith("0x"):
            return self.by_evm.get(addr.lower())
        return self.by_solana.get(addr)

    def padded_evm_topics(self) -> list[str]:
        return ["0x" + "0" * 24 + addr[2:] for addr in self.by_evm]


class ElysiumFomoRadar:
    """
    Ончейн-радар покупок всех 500+ FOMO-китов на Elysium в реальном времени (за $0, без расхода API-кредитов).
    Отслеживает кто и какой токен купил на DEX, отсекая рассылки аирдропов, ERC-721 NFT, стейблкоины и мелкую пыль.
    """

    def __init__(
        self,
        directory: FomoDirectory,
        min_buy_usd: float = 40.0,
        state_path: Path | None = None,
    ) -> None:
        self.directory = directory
        self.min_buy_usd = min_buy_usd
        self.state_path = state_path
        self.last_block: int | None = None
        self.last_exit_block: int | None = None
        self.last_lp_block: int | None = None
        # (handle_lower, token_lower) -> monotonic timestamp (анти-спам на докупки одного и того же чела)
        self._recent_alerts: dict[tuple[str, str], float] = {}
        # token_lower -> dict[handle, usd_bought] (история входов FOMO-челов в токен для КОМБО, сохраняется между сменами)
        self.token_buyers: dict[str, dict[str, float]] = {}
        # token_lower -> set of combo milestones already sent (e.g. {1, 2, 5, 10})
        self.alerted_milestones: dict[str, set[int]] = {}
        # Персистентные метки времени (wall-clock unix seconds), чтобы не спамить после 5.5ч ротации
        self.token_updated_at: dict[str, float] = {}
        self.token_first_buy_ts: dict[str, float] = {}
        self.token_buyer_ts: dict[str, dict[str, float]] = {}
        self.token_exited_pre_alert: dict[str, dict[str, float]] = {}
        self.mature_tokens: set[str] = set()
        self.ai_sent_at: dict[str, float] = {}
        self.onchain_sent_at: dict[str, float] = {}
        # Smart Exit + X-Milestone tracking: token_lower -> metadata of alerted tokens (48h persisted)
        self.tracked_alerts: dict[str, dict[str, Any]] = {}
        self.muted_tokens: dict[str, float] = {}
        self.x_milestones_sent: dict[str, set[int]] = {}
        self.pullback_alerted_set: set[str] = set()
        self.lead_exit_alerted_set: set[str] = set()
        self.weak_5m_alerted_set: set[str] = set()
        self.lp_drain_alerted_set: set[str] = set()
        self.revival_alerted_set: set[str] = set()
        self.fading_peak_alerted_set: set[str] = set()
        self.midcap_accum: dict[str, dict[str, Any]] = {}
        self.midcap_accum_alerted_set: set[str] = set()
        self.smart_dip_alerted_set: set[str] = set()
        self.security_blocked_ca: dict[str, dict[str, Any]] = {}
        self._proven_shadow_buyers: dict[str, set[str]] = {}
        # Единый атомарный LRU-кэш карточек: "chat_id:msg_id" -> {"html": str, "markup": dict|None, "is_photo": bool}
        self.alert_cache: dict[str, dict[str, Any]] = {}
        self.last_digest_snapshot: dict[str, Any] = {}
        self.digest_snapshots: dict[str, dict[str, Any]] = {}
        self.seen_ws_events: dict[str, float] = {}
        self.last_ws_buy_alert_ts: dict[str, float] = {}
        self.thesis_seen: dict[str, float] = {}
        self.last_combo_ts: dict[str, float] = {}
        self.dex_paid_seen: dict[str, float] = {}
        self.recent_sol_migrations: dict[str, dict[str, Any]] = {}
        self.sol_dex_paid_cache: dict[str, float] = {}
        self._recent_dca: dict[tuple[str, str], float] = {}
        self._recent_exits: dict[tuple[str, str], float] = {}
        self._recent_trade_sources: dict[tuple[str, str, str, str], tuple[float, str]] = {}
        self._last_block_range: tuple[int, int] | None = None
        self._decimals_cache: dict[str, int] = {}
        self.last_rpc_ok_mono: float = time.monotonic()
        self.rpc_consecutive_errors: int = 0
        self.rpc_alert_sent: bool = False
        self._last_save_mono: float = 0.0
        self._dirty: bool = False
        self.load_state()

    @property
    def alert_html_cache(self) -> dict[str, str]:
        return {k: str(v.get("html") or "") for k, v in self.alert_cache.items() if v.get("html")}

    @property
    def alert_markup_cache(self) -> dict[str, dict[str, Any]]:
        return {
            k: v["markup"]
            for k, v in self.alert_cache.items()
            if isinstance(v.get("markup"), dict)
        }

    @property
    def alert_is_photo(self) -> dict[str, bool]:
        return {k: bool(v.get("is_photo", False)) for k, v in self.alert_cache.items()}

    def _prune_state(self) -> None:
        now_ts = time.time()
        for ca in list(self.token_buyers.keys()):
            ttl = 72 * 3600.0 if ca in self.mature_tokens else 24 * 3600.0
            if now_ts - float(self.token_updated_at.get(ca) or 0.0) > ttl:
                self.token_buyers.pop(ca, None)
                self.alerted_milestones.pop(ca, None)
                self.token_updated_at.pop(ca, None)
                self.token_first_buy_ts.pop(ca, None)
                self.token_buyer_ts.pop(ca, None)
                self.token_exited_pre_alert.pop(ca, None)
                self.mature_tokens.discard(ca)
        for ca in list(self.token_buyer_ts.keys()):
            if ca not in self.token_buyers and (now_ts - float(self.token_updated_at.get(ca) or 0.0) > 24 * 3600.0):
                self.token_buyer_ts.pop(ca, None)
        for ca in list(self.token_exited_pre_alert.keys()):
            if ca not in self.token_buyers and (now_ts - float(self.token_updated_at.get(ca) or 0.0) > 24 * 3600.0):
                self.token_exited_pre_alert.pop(ca, None)
        for ca in [k for k, ts in self.ai_sent_at.items() if now_ts - ts > 24 * 3600.0]:
            self.ai_sent_at.pop(ca, None)
        for ca in [k for k, ts in self.onchain_sent_at.items() if now_ts - ts > 24 * 3600.0]:
            self.onchain_sent_at.pop(ca, None)
        for ca in [k for k, ts in self.muted_tokens.items() if now_ts - ts > 24 * 3600.0]:
            self.muted_tokens.pop(ca, None)
        for ca in [
            k
            for k, rec in self.tracked_alerts.items()
            if now_ts - float(rec.get("alerted_at_ts") or 0.0) > 72 * 3600.0
        ]:
            self.tracked_alerts.pop(ca, None)
            self.x_milestones_sent.pop(ca, None)
        for ca in [k for k in list(self.x_milestones_sent.keys()) if k not in self.tracked_alerts]:
            if now_ts - float(self.token_updated_at.get(ca) or 0.0) > 72 * 3600.0:
                self.x_milestones_sent.pop(ca, None)
        for ev_id in [k for k, ts in self.seen_ws_events.items() if now_ts - ts > 24 * 3600.0]:
            self.seen_ws_events.pop(ev_id, None)
        for ca in [k for k, ts in self.last_ws_buy_alert_ts.items() if now_ts - ts > 24 * 3600.0]:
            self.last_ws_buy_alert_ts.pop(ca, None)
        for tk in [k for k, ts in self.thesis_seen.items() if now_ts - ts > 24 * 3600.0]:
            self.thesis_seen.pop(tk, None)
        if len(self._recent_dca) > 300:
            for dk in list(self._recent_dca.keys())[: len(self._recent_dca) - 200]:
                self._recent_dca.pop(dk, None)
        for ca in [k for k, ts in self.last_combo_ts.items() if now_ts - ts > 24 * 3600.0]:
            self.last_combo_ts.pop(ca, None)
        for dp_k in [k for k, ts in self.dex_paid_seen.items() if now_ts - ts > 24 * 3600.0]:
            self.dex_paid_seen.pop(dp_k, None)
        for sm_k in [
            k
            for k, v in self.recent_sol_migrations.items()
            if now_ts - float((v or {}).get("ts") or 0.0) > 6 * 3600.0
        ]:
            self.recent_sol_migrations.pop(sm_k, None)
        for sp_k in [k for k, ts in self.sol_dex_paid_cache.items() if now_ts - ts > 24 * 3600.0]:
            self.sol_dex_paid_cache.pop(sp_k, None)
        if len(self.seen_ws_events) > 500:
            for old_k in list(self.seen_ws_events.keys())[:-500]:
                self.seen_ws_events.pop(old_k, None)
        if len(self.alert_cache) > 80:
            for old_k in list(self.alert_cache.keys())[:-80]:
                self.alert_cache.pop(old_k, None)
        if len(self.digest_snapshots) > 5:
            for old_k in list(self.digest_snapshots.keys())[:-5]:
                self.digest_snapshots.pop(old_k, None)
        if len(self.pullback_alerted_set) > 500:
            keep_pb = set(self.tracked_alerts.keys())
            self.pullback_alerted_set &= keep_pb
        if len(self.lead_exit_alerted_set) > 500:
            keep_le = set(self.tracked_alerts.keys())
            self.lead_exit_alerted_set &= keep_le
        if len(self.weak_5m_alerted_set) > 500:
            self.weak_5m_alerted_set &= set(self.tracked_alerts.keys())
        if len(self.lp_drain_alerted_set) > 500:
            self.lp_drain_alerted_set &= set(self.tracked_alerts.keys())
        if len(self.revival_alerted_set) > 500:
            self.revival_alerted_set &= set(self.tracked_alerts.keys())
        if len(self.fading_peak_alerted_set) > 500:
            self.fading_peak_alerted_set &= set(self.tracked_alerts.keys())
        for mk in list(self.midcap_accum.keys()):
            mb = (self.midcap_accum.get(mk) or {}).get("buyers")
            if not isinstance(mb, dict):
                self.midcap_accum.pop(mk, None)
                continue
            for bh in [k for k, v in mb.items() if (now_ts - float((v or {}).get("last_ts") or 0.0)) > 86_400.0]:
                mb.pop(bh, None)
            if not mb:
                self.midcap_accum.pop(mk, None)
        if len(self.midcap_accum) > 400:
            ord_ma = sorted(
                self.midcap_accum.items(),
                key=lambda kv: max((float((b or {}).get("last_ts") or 0.0) for b in ((kv[1] or {}).get("buyers") or {}).values()), default=0.0),
                reverse=True,
            )
            self.midcap_accum = dict(ord_ma[:400])
        if len(self.midcap_accum_alerted_set) > 500:
            self.midcap_accum_alerted_set &= set(self.midcap_accum.keys())
        for sb_k in list(self._proven_shadow_buyers.keys()):
            if sb_k not in self.tracked_alerts and sb_k not in self.token_buyers:
                self._proven_shadow_buyers.pop(sb_k, None)
        if self.security_blocked_ca:
            for blk_k in list(self.security_blocked_ca.keys()):
                rec_b = self.security_blocked_ca.get(blk_k)
                if not isinstance(rec_b, dict) or (now_ts - float(rec_b.get("ts") or 0.0)) > 7200.0:
                    self.security_blocked_ca.pop(blk_k, None)
            if len(self.security_blocked_ca) > 300:
                freshest_b = sorted(
                    self.security_blocked_ca.items(),
                    key=lambda kv: float((kv[1] or {}).get("ts") or 0.0),
                    reverse=True,
                )[:300]
                self.security_blocked_ca = dict(freshest_b)

    def mark_security_blocked(
        self,
        chain: str,
        ca: str,
        reason: str,
        now_ts: float | None = None,
    ) -> None:
        ch_l = str(chain or "").strip().lower()
        ca_l = str(ca or "").strip().lower()
        if not ch_l or not ca_l:
            return
        ts = float(now_ts if now_ts is not None else time.time())
        self.security_blocked_ca[f"{ch_l}:{ca_l}"] = {
            "ts": round(ts, 1),
            "reason": str(reason or "blocked")[:80],
        }
        self._dirty = True

    def is_security_blocked(
        self,
        chain: str,
        ca: str,
        ttl_sec: float = 7200.0,
        now_ts: float | None = None,
    ) -> str:
        ch_l = str(chain or "").strip().lower()
        ca_l = str(ca or "").strip().lower()
        if not ch_l or not ca_l:
            return ""
        rec = self.security_blocked_ca.get(f"{ch_l}:{ca_l}")
        if not isinstance(rec, dict):
            return ""
        now = float(now_ts if now_ts is not None else time.time())
        if (now - float(rec.get("ts") or 0.0)) > ttl_sec:
            self.security_blocked_ca.pop(f"{ch_l}:{ca_l}", None)
            return ""
        return str(rec.get("reason") or "blocked")

    def load_state(self) -> None:
        if not self.state_path or not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.token_buyers = {
                    str(k).lower(): {str(h): float(u) for h, u in (v or {}).items()}
                    for k, v in (raw.get("token_buyers") or {}).items()
                }
                self.alerted_milestones = {
                    str(k).lower(): {int(m) for m in (v or [])}
                    for k, v in (raw.get("alerted_milestones") or {}).items()
                }
                self.token_updated_at = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("token_updated_at") or {}).items()
                }
                self.token_first_buy_ts = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("token_first_buy_ts") or {}).items()
                }
                self.token_buyer_ts = {
                    str(k).lower(): {str(h): float(ts) for h, ts in (v or {}).items()}
                    for k, v in (raw.get("token_buyer_ts") or {}).items()
                    if isinstance(v, dict)
                }
                self.token_exited_pre_alert = {
                    str(k).lower(): {str(h).lower(): float(ts) for h, ts in (v or {}).items()}
                    for k, v in (raw.get("token_exited_pre_alert") or {}).items()
                    if isinstance(v, dict)
                }
                self.mature_tokens = {str(x).lower() for x in (raw.get("mature_tokens") or [])}
                self.ai_sent_at = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("ai_sent_at") or {}).items()
                }
                self.onchain_sent_at = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("onchain_sent_at") or {}).items()
                }
                self.muted_tokens = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("muted_tokens") or {}).items()
                }
                self.security_blocked_ca = {
                    str(k).lower(): {
                        "ts": float(v.get("ts") or 0.0),
                        "reason": str(v.get("reason") or "blocked")[:80],
                    }
                    for k, v in (raw.get("security_blocked_ca") or {}).items()
                    if isinstance(v, dict)
                }
                self.x_milestones_sent = {
                    str(k).lower(): {int(m) for m in (v or [])}
                    for k, v in (raw.get("x_milestones_sent") or {}).items()
                }
                loaded_tracked: dict[str, dict[str, Any]] = {}
                for k, rec in (raw.get("tracked_alerts") or {}).items():
                    if not isinstance(rec, dict):
                        continue
                    targets_clean: list[tuple[str, int, int | None]] = []
                    for t in rec.get("targets") or []:
                        if isinstance(t, (list, tuple)) and len(t) >= 2:
                            th = int(t[2]) if len(t) >= 3 and t[2] is not None else None
                            targets_clean.append((str(t[0]), int(t[1]), th))
                    loaded_tracked[str(k).lower()] = {
                        "symbol": str(rec.get("symbol") or "TOKEN"),
                        "entry_mcap": float(rec.get("entry_mcap") or 0.0),
                        "peak_mcap": float(rec.get("peak_mcap") or rec.get("entry_mcap") or 0.0),
                        "targets": targets_clean,
                        "buyers_wallets": {
                            str(w).lower(): str(h)
                            for w, h in (rec.get("buyers_wallets") or {}).items()
                        },
                        "initial_buyers": {str(h).lower() for h in (rec.get("initial_buyers") or [])},
                        "exited_handles": {str(h).lower() for h in (rec.get("exited_handles") or [])},
                        "exited_usd": {str(h): float(u) for h, u in (rec.get("exited_usd") or {}).items()},
                        "alerted_at_ts": float(rec.get("alerted_at_ts") or time.time()),
                        "sec_text": str(rec.get("sec_text") or ""),
                        "pool_address": str(rec.get("pool_address") or ""),
                        "creator_wallet": str(rec.get("creator_wallet") or "").lower(),
                        "raw_creator_wallet": str(rec.get("raw_creator_wallet") or rec.get("creator_wallet") or ""),
                        "initial_creator_pct": float(rec.get("initial_creator_pct") or 0.0),
                        "sol_dev_dumped": bool(rec.get("sol_dev_dumped", False)),
                        "total_supply_raw": int(rec.get("total_supply_raw") or 0),
                        "exit_events_ts": list(rec.get("exit_events_ts") or [])[-20:],
                        "mass_exit_alerted_at": float(rec.get("mass_exit_alerted_at") or 0.0),
                        "second_wave_buyers": list(rec.get("second_wave_buyers") or [])[-20:],
                        "second_wave_alerted_at": float(rec.get("second_wave_alerted_at") or 0.0),
                        "dev_dump_alerted_txs": list(rec.get("dev_dump_alerted_txs") or [])[-40:],
                        "dev_dump_buf": [
                            list(x)
                            for x in (rec.get("dev_dump_buf") or [])
                            if isinstance(x, list) and len(x) >= 4
                        ][-15:],
                        "lp_alerted_txs": list(rec.get("lp_alerted_txs") or [])[-40:],
                        "lp_last_alert_ts": float(rec.get("lp_last_alert_ts") or 0.0),
                        "auto_refreshed_marks": {int(m) for m in (rec.get("auto_refreshed_marks") or [])},
                        "alpha_score": _safe_int(rec.get("alpha_score"), 0),
                        "pullback_alerted": bool(rec.get("pullback_alerted", False)),
                        "lead_exit_alerted": bool(rec.get("lead_exit_alerted", False)),
                        "weak_5m_alerted": bool(rec.get("weak_5m_alerted", False)),
                        "lp_drain_alerted": bool(rec.get("lp_drain_alerted", False)),
                        "revival_alerted": bool(rec.get("revival_alerted", False)),
                        "fading_peak_alerted": bool(rec.get("fading_peak_alerted", False)),
                        "entry_liq": float(rec.get("entry_liq") or 0.0),
                        "peak_liq": float(rec.get("peak_liq") or rec.get("entry_liq") or 0.0),
                        "peak_liq_mcap": float(rec.get("peak_liq_mcap") or rec.get("entry_mcap") or 0.0),
                        "min_mcap": float(rec.get("min_mcap") or rec.get("entry_mcap") or 0.0),
                        "is_solo_entry": bool(rec.get("is_solo_entry", False)),
                        "chain": str(rec.get("chain") or "elysium"),
                        "raw_address": str(rec.get("raw_address") or k),
                        "setup": str(rec.get("setup") or "").strip().lower(),
                        "source": str(rec.get("source") or "").strip().lower(),
                        "lead": str(rec.get("lead") or "").strip().lstrip("@")[:32],
                        "lead_wallet": str(rec.get("lead_wallet") or "").strip(),
                        "backstage_add_wallets": {str(w).lower() for w in (rec.get("backstage_add_wallets") or []) if w},
                        "backstage_add_last_ts": float(rec.get("backstage_add_last_ts") or 0.0),
                        "backstage_add_count": _safe_int(rec.get("backstage_add_count"), 0),
                        "lead_trim_ts": {
                            str(tk).lower(): float(tv)
                            for tk, tv in (rec.get("lead_trim_ts") or {}).items()
                        },
                        "last_exit_push_ts": float(rec.get("last_exit_push_ts") or 0.0),
                        "last_btn_mcap": float(rec.get("last_btn_mcap") or 0.0),
                        "last_ui_edit_ts": float(rec.get("last_ui_edit_ts") or 0.0),
                        "shadow_win_recorded": bool(rec.get("shadow_win_recorded", False)),
                    }
                self.tracked_alerts = loaded_tracked
                if raw.get("last_block"):
                    try:
                        self.last_block = int(raw["last_block"])
                    except Exception:
                        self.last_block = None
                if raw.get("last_exit_block"):
                    try:
                        self.last_exit_block = int(raw["last_exit_block"])
                    except Exception:
                        self.last_exit_block = None
                if raw.get("last_lp_block"):
                    try:
                        self.last_lp_block = int(raw["last_lp_block"])
                    except Exception:
                        self.last_lp_block = None

                # Загружаем единый alert_cache (с обратной совместимостью со старыми 3 словарями)
                self.alert_cache = {}
                loaded_unified = raw.get("alert_cache")
                if isinstance(loaded_unified, dict) and loaded_unified:
                    for ck, cv in list(loaded_unified.items())[-80:]:
                        if isinstance(cv, dict):
                            self.alert_cache[str(ck)] = {
                                "html": str(cv.get("html") or ""),
                                "markup": cv.get("markup") if isinstance(cv.get("markup"), dict) else None,
                                "is_photo": bool(cv.get("is_photo", False)),
                            }
                else:
                    loaded_html = raw.get("alert_html_cache") if isinstance(raw.get("alert_html_cache"), dict) else {}
                    loaded_mk = raw.get("alert_markup_cache") if isinstance(raw.get("alert_markup_cache"), dict) else {}
                    loaded_ph = raw.get("alert_is_photo") if isinstance(raw.get("alert_is_photo"), dict) else {}
                    all_keys: list[str] = []
                    for d in (loaded_html, loaded_mk, loaded_ph):
                        for dk in d.keys():
                            sk = str(dk)
                            if sk not in all_keys:
                                all_keys.append(sk)
                    for ck in all_keys[-80:]:
                        mk_val = loaded_mk.get(ck)
                        self.alert_cache[ck] = {
                            "html": str(loaded_html.get(ck) or ""),
                            "markup": mk_val if isinstance(mk_val, dict) else None,
                            "is_photo": bool(loaded_ph.get(ck, False)),
                        }

                if isinstance(raw.get("last_digest_snapshot"), dict):
                    self.last_digest_snapshot = dict(raw["last_digest_snapshot"])
                loaded_ds = raw.get("digest_snapshots")
                if isinstance(loaded_ds, dict):
                    self.digest_snapshots = {
                        str(k): dict(v)
                        for k, v in list(loaded_ds.items())[-5:]
                        if isinstance(v, dict)
                    }
                loaded_ws = raw.get("seen_ws_events")
                if isinstance(loaded_ws, dict):
                    self.seen_ws_events = {str(k): float(v) for k, v in list(loaded_ws.items())[-500:]}
                loaded_ws_buy = raw.get("last_ws_buy_alert_ts")
                if isinstance(loaded_ws_buy, dict):
                    self.last_ws_buy_alert_ts = {
                        str(k).lower(): float(v) for k, v in loaded_ws_buy.items()
                    }
                loaded_th = raw.get("thesis_seen")
                if isinstance(loaded_th, dict):
                    self.thesis_seen = {str(k).lower(): float(v) for k, v in loaded_th.items()}
                loaded_lc = raw.get("last_combo_ts")
                if isinstance(loaded_lc, dict):
                    self.last_combo_ts = {str(k).lower(): float(v) for k, v in loaded_lc.items()}
                loaded_dp = raw.get("dex_paid_seen")
                if isinstance(loaded_dp, dict):
                    self.dex_paid_seen = {str(k).lower(): float(v) for k, v in loaded_dp.items()}
                loaded_rsm = raw.get("recent_sol_migrations")
                if isinstance(loaded_rsm, dict):
                    self.recent_sol_migrations = {
                        str(k).lower(): dict(v)
                        for k, v in loaded_rsm.items()
                        if isinstance(v, dict)
                    }
                loaded_sdp = raw.get("sol_dex_paid_cache")
                if isinstance(loaded_sdp, dict):
                    self.sol_dex_paid_cache = {
                        str(k).lower(): float(v) for k, v in loaded_sdp.items()
                    }
                loaded_ma = raw.get("midcap_accum")
                if isinstance(loaded_ma, dict):
                    self.midcap_accum = {
                        str(k).lower(): dict(v)
                        for k, v in loaded_ma.items()
                        if isinstance(v, dict) and isinstance(v.get("buyers"), dict)
                    }
                loaded_maa = raw.get("midcap_accum_alerted")
                if isinstance(loaded_maa, list):
                    self.midcap_accum_alerted_set = {str(x).lower() for x in loaded_maa if x}
                loaded_sda = raw.get("smart_dip_alerted")
                if isinstance(loaded_sda, list):
                    self.smart_dip_alerted_set = {str(x).lower() for x in loaded_sda if x}
                if raw.get("helius_day"):
                    try:
                        from solana_explorer import restore_helius_usage
                        restore_helius_usage(
                            str(raw.get("helius_day") or ""),
                            _safe_int(raw.get("helius_credits_today"), 0),
                        )
                    except Exception:
                        pass
                self._prune_state()
                logger.info(
                    "Загружен кэш FOMO-радара: %d активных токенов, %d трекинг-алертов, %d в муте, last_block=%s",
                    len(self.token_buyers),
                    len(self.tracked_alerts),
                    len(self.muted_tokens),
                    self.last_block,
                )
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s", self.state_path, exc)

    def save_state(self, force: bool = False) -> None:
        if not self.state_path:
            return
        now_m = time.monotonic()
        if not force and self._last_save_mono > 0.0 and (now_m - self._last_save_mono) < 4.0:
            self._dirty = True
            return
        try:
            self._prune_state()
            tmp = self.state_path.with_suffix(".tmp")
            helius_day, helius_used = "", 0
            try:
                from solana_explorer import get_helius_usage
                helius_day, helius_used = get_helius_usage()
            except Exception:
                pass
            serialized_tracked: dict[str, dict[str, Any]] = {}
            for k, rec in self.tracked_alerts.items():
                serialized_tracked[k] = {
                    "symbol": str(rec.get("symbol") or "TOKEN"),
                    "entry_mcap": float(rec.get("entry_mcap") or 0.0),
                    "peak_mcap": float(rec.get("peak_mcap") or rec.get("entry_mcap") or 0.0),
                    "targets": [list(t) for t in (rec.get("targets") or [])],
                    "buyers_wallets": dict(rec.get("buyers_wallets") or {}),
                    "initial_buyers": sorted(rec.get("initial_buyers") or set()),
                    "exited_handles": sorted(rec.get("exited_handles") or set()),
                    "exited_usd": dict(rec.get("exited_usd") or {}),
                    "alerted_at_ts": float(rec.get("alerted_at_ts") or time.time()),
                    "sec_text": str(rec.get("sec_text") or ""),
                    "pool_address": str(rec.get("pool_address") or ""),
                    "creator_wallet": str(rec.get("creator_wallet") or "").lower(),
                    "raw_creator_wallet": str(rec.get("raw_creator_wallet") or rec.get("creator_wallet") or ""),
                    "initial_creator_pct": float(rec.get("initial_creator_pct") or 0.0),
                    "sol_dev_dumped": bool(rec.get("sol_dev_dumped", False)),
                    "total_supply_raw": int(rec.get("total_supply_raw") or 0),
                    "exit_events_ts": list(rec.get("exit_events_ts") or [])[-20:],
                    "mass_exit_alerted_at": float(rec.get("mass_exit_alerted_at") or 0.0),
                    "second_wave_buyers": list(rec.get("second_wave_buyers") or [])[-20:],
                    "second_wave_alerted_at": float(rec.get("second_wave_alerted_at") or 0.0),
                    "dev_dump_alerted_txs": list(rec.get("dev_dump_alerted_txs") or [])[-40:],
                    "dev_dump_buf": [
                        list(x)
                        for x in (rec.get("dev_dump_buf") or [])
                        if isinstance(x, list) and len(x) >= 4
                    ][-15:],
                    "lp_alerted_txs": list(rec.get("lp_alerted_txs") or [])[-40:],
                    "lp_last_alert_ts": float(rec.get("lp_last_alert_ts") or 0.0),
                    "auto_refreshed_marks": sorted(rec.get("auto_refreshed_marks") or set()),
                    "alpha_score": int(rec.get("alpha_score") or 0),
                    "pullback_alerted": bool(rec.get("pullback_alerted", False)),
                    "lead_exit_alerted": bool(rec.get("lead_exit_alerted", False)),
                    "weak_5m_alerted": bool(rec.get("weak_5m_alerted", False)),
                    "lp_drain_alerted": bool(rec.get("lp_drain_alerted", False)),
                    "revival_alerted": bool(rec.get("revival_alerted", False)),
                    "fading_peak_alerted": bool(rec.get("fading_peak_alerted", False)),
                    "entry_liq": float(rec.get("entry_liq") or 0.0),
                    "peak_liq": float(rec.get("peak_liq") or rec.get("entry_liq") or 0.0),
                    "peak_liq_mcap": float(rec.get("peak_liq_mcap") or rec.get("entry_mcap") or 0.0),
                    "min_mcap": float(rec.get("min_mcap") or rec.get("entry_mcap") or 0.0),
                    "is_solo_entry": bool(rec.get("is_solo_entry", False)),
                    "chain": str(rec.get("chain") or "elysium"),
                    "raw_address": str(rec.get("raw_address") or k),
                    "setup": str(rec.get("setup") or "").strip().lower(),
                    "source": str(rec.get("source") or "").strip().lower(),
                    "lead": str(rec.get("lead") or "").strip().lstrip("@")[:32],
                    "lead_wallet": str(rec.get("lead_wallet") or "").strip(),
                    "backstage_add_wallets": sorted(str(w).lower() for w in (rec.get("backstage_add_wallets") or set()) if w)[-20:],
                    "backstage_add_last_ts": float(rec.get("backstage_add_last_ts") or 0.0),
                    "backstage_add_count": int(rec.get("backstage_add_count") or 0),
                    "lead_trim_ts": {
                        str(tk).lower(): float(tv)
                        for tk, tv in list((rec.get("lead_trim_ts") or {}).items())[-20:]
                    },
                    "last_exit_push_ts": float(rec.get("last_exit_push_ts") or 0.0),
                    "last_btn_mcap": float(rec.get("last_btn_mcap") or 0.0),
                    "last_ui_edit_ts": float(rec.get("last_ui_edit_ts") or 0.0),
                    "shadow_win_recorded": bool(rec.get("shadow_win_recorded", False)),
                }
            payload = {
                "token_buyers": self.token_buyers,
                "alerted_milestones": {k: sorted(v) for k, v in self.alerted_milestones.items()},
                "token_updated_at": self.token_updated_at,
                "token_first_buy_ts": self.token_first_buy_ts,
                "token_buyer_ts": self.token_buyer_ts,
                "token_exited_pre_alert": self.token_exited_pre_alert,
                "mature_tokens": sorted(self.mature_tokens),
                "ai_sent_at": self.ai_sent_at,
                "onchain_sent_at": self.onchain_sent_at,
                "muted_tokens": self.muted_tokens,
                "security_blocked_ca": dict(list(self.security_blocked_ca.items())[-300:]),
                "x_milestones_sent": {k: sorted(v) for k, v in self.x_milestones_sent.items()},
                "tracked_alerts": serialized_tracked,
                "last_block": self.last_block,
                "last_exit_block": self.last_exit_block,
                "last_lp_block": self.last_lp_block,
                "alert_cache": dict(list(self.alert_cache.items())[-80:]),
                "last_digest_snapshot": self.last_digest_snapshot,
                "digest_snapshots": dict(list(self.digest_snapshots.items())[-5:]),
                "seen_ws_events": dict(list(self.seen_ws_events.items())[-500:]),
                "last_ws_buy_alert_ts": self.last_ws_buy_alert_ts,
                "thesis_seen": self.thesis_seen,
                "last_combo_ts": self.last_combo_ts,
                "dex_paid_seen": self.dex_paid_seen,
                "recent_sol_migrations": self.recent_sol_migrations,
                "sol_dex_paid_cache": self.sol_dex_paid_cache,
                "midcap_accum": self.midcap_accum,
                "midcap_accum_alerted": sorted(self.midcap_accum_alerted_set)[-300:],
                "smart_dip_alerted": sorted(self.smart_dip_alerted_set)[-300:],
                "helius_day": helius_day,
                "helius_credits_today": helius_used,
                "saved_at": int(time.time()),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self.state_path)
            self._last_save_mono = time.monotonic()
            self._dirty = False
        except Exception as exc:
            logger.debug("Ошибка сохранения %s: %s", self.state_path, exc)

    def flush_state_if_dirty(self) -> None:
        if self._dirty:
            self.save_state(force=True)

    def export_dedup_state(self) -> dict[str, Any]:
        now = time.time()
        return {
            "alerted_milestones": {
                str(k): sorted(v)
                for k, v in self.alerted_milestones.items()
                if v
            },
            "last_combo_ts": {
                str(k): round(float(v), 1)
                for k, v in self.last_combo_ts.items()
                if (now - float(v or 0.0)) <= 24 * 3600.0
            },
            "last_ws_buy_alert_ts": {
                str(k): round(float(v), 1)
                for k, v in self.last_ws_buy_alert_ts.items()
                if (now - float(v or 0.0)) <= 24 * 3600.0
            },
            "thesis_seen": {
                str(k): round(float(v), 1)
                for k, v in self.thesis_seen.items()
                if (now - float(v or 0.0)) <= 24 * 3600.0
            },
            "dex_paid_seen": {
                str(k): round(float(v), 1)
                for k, v in self.dex_paid_seen.items()
                if (now - float(v or 0.0)) <= 72 * 3600.0
            },
            "x_milestones_sent": {
                str(k).lower(): sorted(v)
                for k, v in self.x_milestones_sent.items()
                if v
            },
            "pullback_alerted": sorted(
                self.pullback_alerted_set
                | {
                    str(k).lower()
                    for k, rec in self.tracked_alerts.items()
                    if isinstance(rec, dict) and rec.get("pullback_alerted")
                }
            )[-300:],
            "lead_exit_alerted": sorted(
                getattr(self, "lead_exit_alerted_set", set())
                | {
                    str(k).lower()
                    for k, rec in self.tracked_alerts.items()
                    if isinstance(rec, dict) and rec.get("lead_exit_alerted")
                }
            )[-300:],
            "weak_5m_alerted": sorted(
                getattr(self, "weak_5m_alerted_set", set())
                | {
                    str(k).lower()
                    for k, rec in self.tracked_alerts.items()
                    if isinstance(rec, dict) and rec.get("weak_5m_alerted")
                }
            )[-300:],
            "lp_drain_alerted": sorted(
                getattr(self, "lp_drain_alerted_set", set())
                | {
                    str(k).lower()
                    for k, rec in self.tracked_alerts.items()
                    if isinstance(rec, dict) and rec.get("lp_drain_alerted")
                }
            )[-300:],
            "revival_alerted": sorted(
                getattr(self, "revival_alerted_set", set())
                | {
                    str(k).lower()
                    for k, rec in self.tracked_alerts.items()
                    if isinstance(rec, dict) and rec.get("revival_alerted")
                }
            )[-300:],
            "fading_peak_alerted": sorted(
                getattr(self, "fading_peak_alerted_set", set())
                | {
                    str(k).lower()
                    for k, rec in self.tracked_alerts.items()
                    if isinstance(rec, dict) and rec.get("fading_peak_alerted")
                }
            )[-300:],
            "midcap_accum": {
                str(k).lower(): dict(v)
                for k, v in sorted(
                    (getattr(self, "midcap_accum", None) or {}).items(),
                    key=lambda kv: max((float((b or {}).get("last_ts") or 0.0) for b in ((kv[1] or {}).get("buyers") or {}).values()), default=0.0),
                    reverse=True,
                )[:200]
                if isinstance(v, dict) and isinstance(v.get("buyers"), dict)
            },
            "midcap_accum_alerted": sorted(getattr(self, "midcap_accum_alerted_set", set()))[-300:],
            "smart_dip_alerted": sorted(getattr(self, "smart_dip_alerted_set", set()))[-300:],
            "security_blocked_ca": {
                str(k).lower(): {
                    "ts": round(float(v.get("ts") or 0.0), 1),
                    "reason": str(v.get("reason") or "blocked")[:80],
                }
                for k, v in sorted(
                    (getattr(self, "security_blocked_ca", None) or {}).items(),
                    key=lambda kv: float((kv[1] or {}).get("ts") or 0.0) if isinstance(kv[1], dict) else 0.0,
                    reverse=True,
                )[:300]
                if isinstance(v, dict) and (now - float(v.get("ts") or 0.0)) <= 7200.0
            },
            "tracked_alerts_light": {
                str(ca_k).lower(): {
                    "chain": str(rec.get("chain") or "elysium"),
                    "raw_address": str(rec.get("raw_address") or ca_k),
                    "symbol": str(rec.get("symbol") or "TOKEN"),
                    "entry_mcap": float(rec.get("entry_mcap") or 0.0),
                    "peak_mcap": float(rec.get("peak_mcap") or rec.get("entry_mcap") or 0.0),
                    "targets": [
                        [str(t[0]), int(t[1]), (int(t[2]) if len(t) > 2 and t[2] is not None else None)]
                        for t in (rec.get("targets") or [])
                        if isinstance(t, (list, tuple)) and len(t) >= 2
                    ],
                    "buyers_wallets": dict(rec.get("buyers_wallets") or {}),
                    "alerted_at_ts": float(rec.get("alerted_at_ts") or now),
                    "pool_address": str(rec.get("pool_address") or ""),
                    "creator_wallet": str(rec.get("creator_wallet") or ""),
                    "raw_creator_wallet": str(rec.get("raw_creator_wallet") or ""),
                    "initial_creator_pct": float(rec.get("initial_creator_pct") or 0.0),
                    "total_supply_raw": int(rec.get("total_supply_raw") or 0),
                    "alpha_score": int(rec.get("alpha_score") or 0),
                    "is_solo_entry": bool(rec.get("is_solo_entry")),
                    "setup": str(rec.get("setup") or ""),
                    "source": str(rec.get("source") or ""),
                    "lead": str(rec.get("lead") or ""),
                    "last_btn_mcap": float(rec.get("last_btn_mcap") or 0.0),
                    "last_ui_edit_ts": float(rec.get("last_ui_edit_ts") or 0.0),
                    "entry_liq": float(rec.get("entry_liq") or 0.0),
                    "peak_liq": float(rec.get("peak_liq") or rec.get("entry_liq") or 0.0),
                    "peak_liq_mcap": float(rec.get("peak_liq_mcap") or rec.get("entry_mcap") or 0.0),
                    "min_mcap": float(rec.get("min_mcap") or rec.get("entry_mcap") or 0.0),
                    "whale_entry_mcap": float(rec.get("whale_entry_mcap") or 0.0),
                    "whale_entry_ts": float(rec.get("whale_entry_ts") or 0.0),
                }
                for ca_k, rec in sorted(
                    self.tracked_alerts.items(),
                    key=lambda kv: float((kv[1] or {}).get("alerted_at_ts") or 0.0) if isinstance(kv[1], dict) else 0.0,
                    reverse=True,
                )
                if isinstance(rec, dict)
                and rec.get("targets")
                and float(rec.get("entry_mcap") or 0.0) > 0.0
                and (now - float(rec.get("alerted_at_ts") or 0.0)) <= 72 * 3600.0
            } if self.tracked_alerts else {},
        }

    def merge_dedup_state(self, data: dict[str, Any]) -> None:
        if not isinstance(data, dict):
            return
        now = time.time()
        changed = False
        ms_map = data.get("alerted_milestones")
        if isinstance(ms_map, dict):
            for k, vals in ms_map.items():
                if not isinstance(vals, list):
                    continue
                ks = str(k).lower()
                cur = self.alerted_milestones.setdefault(ks, set())
                for m in vals:
                    try:
                        mi = int(m)
                    except (TypeError, ValueError):
                        continue
                    if mi not in cur:
                        cur.add(mi)
                        changed = True
        xms_map = data.get("x_milestones_sent")
        if isinstance(xms_map, dict):
            for k, vals in xms_map.items():
                if not isinstance(vals, list):
                    continue
                ks = str(k).lower()
                cur_x = self.x_milestones_sent.setdefault(ks, set())
                for m in vals:
                    try:
                        mi = int(m)
                    except (TypeError, ValueError):
                        continue
                    if mi not in cur_x:
                        cur_x.add(mi)
                        changed = True
        pb_list = data.get("pullback_alerted")
        if isinstance(pb_list, list):
            for k in pb_list:
                ks = str(k or "").strip().lower()
                if not ks:
                    continue
                if ks not in self.pullback_alerted_set:
                    self.pullback_alerted_set.add(ks)
                    changed = True
                tr_pb = self.tracked_alerts.get(ks)
                if isinstance(tr_pb, dict) and not tr_pb.get("pullback_alerted"):
                    tr_pb["pullback_alerted"] = True
                    changed = True
        le_list = data.get("lead_exit_alerted")
        if isinstance(le_list, list):
            le_set = getattr(self, "lead_exit_alerted_set", None)
            if le_set is None:
                le_set = set()
                self.lead_exit_alerted_set = le_set
            for k in le_list:
                ks = str(k or "").strip().lower()
                if not ks:
                    continue
                if ks not in le_set:
                    le_set.add(ks)
                    changed = True
                tr_le = self.tracked_alerts.get(ks)
                if isinstance(tr_le, dict) and not tr_le.get("lead_exit_alerted"):
                    tr_le["lead_exit_alerted"] = True
                    changed = True
        for list_key, set_attr, rec_flag in (
            ("weak_5m_alerted", "weak_5m_alerted_set", "weak_5m_alerted"),
            ("lp_drain_alerted", "lp_drain_alerted_set", "lp_drain_alerted"),
            ("revival_alerted", "revival_alerted_set", "revival_alerted"),
            ("fading_peak_alerted", "fading_peak_alerted_set", "fading_peak_alerted"),
        ):
            raw_lst = data.get(list_key)
            if isinstance(raw_lst, list):
                dst_s = getattr(self, set_attr, None)
                if dst_s is None:
                    dst_s = set()
                    setattr(self, set_attr, dst_s)
                for k in raw_lst:
                    ks = str(k or "").strip().lower()
                    if not ks:
                        continue
                    if ks not in dst_s:
                        dst_s.add(ks)
                        changed = True
                    tr_f = self.tracked_alerts.get(ks)
                    if isinstance(tr_f, dict) and not tr_f.get(rec_flag):
                        tr_f[rec_flag] = True
                        changed = True
        sec_blk = data.get("security_blocked_ca")
        raw_ma = data.get("midcap_accum")
        if isinstance(raw_ma, dict):
            dst_ma = getattr(self, "midcap_accum", None)
            if not isinstance(dst_ma, dict):
                dst_ma = {}
                self.midcap_accum = dst_ma
            for mk, mv in raw_ma.items():
                if not isinstance(mv, dict) or not isinstance(mv.get("buyers"), dict):
                    continue
                mkl = str(mk).lower()
                cur_b = dst_ma.setdefault(mkl, {"buyers": {}})["buyers"]
                for hk, bv in mv["buyers"].items():
                    if not isinstance(bv, dict):
                        continue
                    lt = float(bv.get("last_ts") or 0.0)
                    if lt <= 0.0 or (now - lt) > 86_400.0:
                        continue
                    hkl = str(hk).lower()
                    ex_b = cur_b.get(hkl)
                    if ex_b is None or lt > float(ex_b.get("last_ts") or 0.0):
                        cur_b[hkl] = {
                            "handle": str(bv.get("handle") or hk),
                            "usd": max(float((ex_b or {}).get("usd") or 0.0), float(bv.get("usd") or 0.0)),
                            "is_proven": bool((ex_b or {}).get("is_proven") or bv.get("is_proven")),
                            "first_ts": min(float((ex_b or {}).get("first_ts") or lt), float(bv.get("first_ts") or lt)),
                            "last_ts": lt,
                        }
                        changed = True
                if not cur_b:
                    dst_ma.pop(mkl, None)
        raw_maa = data.get("midcap_accum_alerted")
        if isinstance(raw_maa, list):
            for x in raw_maa:
                xs = str(x or "").strip().lower()
                if xs and xs not in self.midcap_accum_alerted_set:
                    self.midcap_accum_alerted_set.add(xs)
                    changed = True
        raw_sda = data.get("smart_dip_alerted")
        if isinstance(raw_sda, list):
            dst_sda = getattr(self, "smart_dip_alerted_set", None)
            if dst_sda is None:
                dst_sda = set()
                self.smart_dip_alerted_set = dst_sda
            for x in raw_sda:
                xs = str(x or "").strip().lower()
                if xs and xs not in dst_sda:
                    dst_sda.add(xs)
                    changed = True
        if isinstance(sec_blk, dict):
            dst_blk = getattr(self, "security_blocked_ca", None)
            if not isinstance(dst_blk, dict):
                dst_blk = {}
                self.security_blocked_ca = dst_blk
            for k, v in sec_blk.items():
                if not isinstance(v, dict):
                    continue
                try:
                    ts_b = float(v.get("ts") or 0.0)
                except (TypeError, ValueError):
                    continue
                if ts_b <= 0.0 or (now - ts_b) > 7200.0:
                    continue
                ks = str(k).strip().lower()
                cur_b = dst_blk.get(ks)
                if cur_b is None or ts_b > float(cur_b.get("ts") or 0.0):
                    dst_blk[ks] = {"ts": round(ts_b, 1), "reason": str(v.get("reason") or "blocked")[:80]}
                    changed = True
        for attr, ttl in (
            ("last_combo_ts", 24 * 3600.0),
            ("last_ws_buy_alert_ts", 24 * 3600.0),
            ("thesis_seen", 24 * 3600.0),
            ("dex_paid_seen", 72 * 3600.0),
        ):
            src = data.get(attr)
            if not isinstance(src, dict):
                continue
            dst = getattr(self, attr, None)
            if not isinstance(dst, dict):
                continue
            for k, v in src.items():
                try:
                    ts = float(v)
                except (TypeError, ValueError):
                    continue
                if (now - ts) > ttl:
                    continue
                ks = str(k).lower()
                if ts > float(dst.get(ks) or 0.0):
                    dst[ks] = ts
                    changed = True
        if changed:
            self._dirty = True
        tal = data.get("tracked_alerts_light")
        if isinstance(tal, dict):
            tal_changed = False
            for k, item in tal.items():
                if not isinstance(item, dict):
                    continue
                ca_l = str(k or item.get("raw_address") or "").strip().lower()
                if not ca_l:
                    continue
                al_ts = float(item.get("alerted_at_ts") or 0.0)
                if al_ts <= 0.0 or (now - al_ts) > 72 * 3600.0:
                    continue
                entry_mc = float(item.get("entry_mcap") or 0.0)
                if entry_mc <= 0.0:
                    continue
                raw_targets = item.get("targets") or []
                norm_targets: list[tuple[str, int, int | None]] = []
                for t in raw_targets:
                    if isinstance(t, (list, tuple)) and len(t) >= 2:
                        try:
                            mid = int(t[1])
                        except (TypeError, ValueError):
                            continue
                        tid = int(t[2]) if len(t) > 2 and t[2] is not None else None
                        norm_targets.append((str(t[0]), mid, tid))
                if not norm_targets:
                    continue
                peak_mc = max(entry_mc, float(item.get("peak_mcap") or entry_mc))
                bw_in = item.get("buyers_wallets") if isinstance(item.get("buyers_wallets"), dict) else {}
                existing = self.tracked_alerts.get(ca_l)
                if existing is None:
                    self.tracked_alerts[ca_l] = {
                        "chain": str(item.get("chain") or "elysium"),
                        "raw_address": str(item.get("raw_address") or ca_l),
                        "symbol": str(item.get("symbol") or "TOKEN"),
                        "entry_mcap": entry_mc,
                        "peak_mcap": peak_mc,
                        "targets": norm_targets,
                        "buyers_wallets": dict(bw_in),
                        "initial_buyers": set(),
                        "exited_handles": set(),
                        "exited_usd": {},
                        "alerted_at_ts": al_ts,
                        "sec_text": "",
                        "pool_address": str(item.get("pool_address") or ""),
                        "creator_wallet": str(item.get("creator_wallet") or ""),
                        "raw_creator_wallet": str(item.get("raw_creator_wallet") or ""),
                        "initial_creator_pct": float(item.get("initial_creator_pct") or 0.0),
                        "sol_dev_dumped": False,
                        "total_supply_raw": int(item.get("total_supply_raw") or 0),
                        "exit_events_ts": [],
                        "mass_exit_alerted_at": 0.0,
                        "second_wave_buyers": [],
                        "second_wave_alerted_at": 0.0,
                        "dev_dump_alerted_txs": [],
                        "lp_alerted_txs": [],
                        "lp_last_alert_ts": 0.0,
                        "auto_refreshed_marks": set(),
                        "alpha_score": int(item.get("alpha_score") or 0),
                        "pullback_alerted": ca_l in self.pullback_alerted_set,
                        "lead_exit_alerted": ca_l in getattr(self, "lead_exit_alerted_set", set()),
                        "weak_5m_alerted": ca_l in getattr(self, "weak_5m_alerted_set", set()),
                        "lp_drain_alerted": ca_l in getattr(self, "lp_drain_alerted_set", set()),
                        "revival_alerted": ca_l in getattr(self, "revival_alerted_set", set()),
                        "fading_peak_alerted": ca_l in getattr(self, "fading_peak_alerted_set", set()),
                        "entry_liq": float(item.get("entry_liq") or 0.0),
                        "peak_liq": float(item.get("peak_liq") or item.get("entry_liq") or 0.0),
                        "peak_liq_mcap": float(item.get("peak_liq_mcap") or entry_mc),
                        "min_mcap": float(item.get("min_mcap") or entry_mc),
                        "is_solo_entry": bool(item.get("is_solo_entry")),
                        "setup": str(item.get("setup") or ""),
                        "source": str(item.get("source") or ""),
                        "lead": str(item.get("lead") or ""),
                        "last_btn_mcap": float(item.get("last_btn_mcap") or 0.0),
                        "last_ui_edit_ts": float(item.get("last_ui_edit_ts") or 0.0),
                        "whale_entry_mcap": float(item.get("whale_entry_mcap") or 0.0),
                        "whale_entry_ts": float(item.get("whale_entry_ts") or 0.0),
                    }
                    tal_changed = True
                else:
                    if peak_mc > float(existing.get("peak_mcap") or 0.0):
                        existing["peak_mcap"] = peak_mc
                        tal_changed = True
                    in_el = float(item.get("entry_liq") or 0.0)
                    if in_el > 0.0 and float(existing.get("entry_liq") or 0.0) <= 0.0:
                        existing["entry_liq"] = in_el
                        tal_changed = True
                    in_pl = float(item.get("peak_liq") or 0.0)
                    if in_pl > float(existing.get("peak_liq") or 0.0):
                        existing["peak_liq"] = in_pl
                        if float(item.get("peak_liq_mcap") or 0.0) > 0.0:
                            existing["peak_liq_mcap"] = float(item.get("peak_liq_mcap"))
                        tal_changed = True
                    in_mm = float(item.get("min_mcap") or 0.0)
                    cur_mm = float(existing.get("min_mcap") or existing.get("entry_mcap") or 0.0)
                    if in_mm > 0.0 and (cur_mm <= 0.0 or in_mm < cur_mm):
                        existing["min_mcap"] = in_mm
                        tal_changed = True
                    in_btn_mc = float(item.get("last_btn_mcap") or 0.0)
                    in_ui_ts = float(item.get("last_ui_edit_ts") or 0.0)
                    if in_ui_ts > float(existing.get("last_ui_edit_ts") or 0.0):
                        existing["last_ui_edit_ts"] = in_ui_ts
                        if in_btn_mc > 0.0:
                            existing["last_btn_mcap"] = in_btn_mc
                        tal_changed = True
                    cur_bw = existing.setdefault("buyers_wallets", {})
                    for wk, wv in bw_in.items():
                        if wk and wk not in cur_bw:
                            cur_bw[wk] = wv
                            tal_changed = True
            if tal_changed:
                self._dirty = True

    def mark_ws_event_seen(self, event_id: str) -> bool:
        """Возвращает True, если WS-событие новое (и запоминает его); False — если дубль."""
        if not event_id:
            return False
        if event_id in self.seen_ws_events:
            return False
        self.seen_ws_events[event_id] = time.time()
        self._dirty = True
        return True

    def is_cross_source_duplicate(
        self,
        chain: str,
        alert_type: str,
        handle: str,
        token_address: str,
        source: str,
        window_sec: float = 90.0,
    ) -> bool:
        """
        Отсекает дубли одной и той же сделки, пришедшей из разных источников
        (например, evm_wss/helius_ws в T=0с и fomo_ws в T=+15с), не блокируя
        повторные реальные докупки из одного и того же ончейн-источника.
        """
        ch = str(chain or "").strip().lower()
        side = str(alert_type or "").strip().lower()
        h = str(handle or "").strip().lower().lstrip("@")
        ca = str(token_address or "").strip().lower()
        src = str(source or "onchain").strip().lower()
        if not (ch and side and h and ca):
            return False
        now_mono = time.monotonic()
        if len(self._recent_trade_sources) > 600:
            max_age = max(window_sec * 3.0, 300.0)
            stale_keys = [
                k for k, (ts, _) in self._recent_trade_sources.items()
                if (now_mono - ts) > max_age
            ]
            for sk in stale_keys:
                self._recent_trade_sources.pop(sk, None)
            if len(self._recent_trade_sources) > 600:
                for ok in list(self._recent_trade_sources.keys())[: len(self._recent_trade_sources) - 400]:
                    self._recent_trade_sources.pop(ok, None)
        key = (ch, side, h, ca)
        prev = self._recent_trade_sources.get(key)
        if prev is not None:
            prev_mono, prev_src = prev
            if (now_mono - prev_mono) <= window_sec and prev_src != src:
                return True
        self._recent_trade_sources[key] = (now_mono, src)
        return False

    def can_alert_ws_buy(self, token_address: str, cooldown_sec: float = 7200.0) -> bool:
        """Проверяет анти-спам кулдаун на одиночные FOMO WS BUY карточки по одному токену (по умолчанию 2ч)."""
        ts = self.last_ws_buy_alert_ts.get(token_address.lower())
        return not bool(ts and (time.time() - ts < cooldown_sec))

    def mark_ws_buy_alerted(self, token_address: str) -> None:
        self.last_ws_buy_alert_ts[token_address.lower()] = time.time()
        self.save_state()

    def record_buyer_ts(self, token_address: str, handle: str, ts: float | None = None) -> None:
        """Запоминает время последней покупки кита для скользящего окна COMBO и очищает пре-алерт выход при ре-энтри."""
        ca = str(token_address or "").strip().lower()
        h = str(handle or "").strip()
        if not ca or not h:
            return
        now_t = float(ts if ts is not None else time.time())
        self.token_buyer_ts.setdefault(ca, {})[h] = now_t
        if now_t > float(self.token_updated_at.get(ca) or 0.0):
            self.token_updated_at[ca] = now_t
        ex_map = self.token_exited_pre_alert.get(ca)
        if ex_map:
            ex_map.pop(h.lower(), None)
        self._dirty = True

    def record_pre_alert_exit(self, token_address: str, handle: str, ts: float | None = None) -> None:
        """Фиксирует продажу кита до выхода карточки, чтобы не собирать COMBO из вышедших китов."""
        ca = str(token_address or "").strip().lower()
        h_low = str(handle or "").strip().lower()
        if not ca or not h_low:
            return
        now_t = float(ts if ts is not None else time.time())
        self.token_exited_pre_alert.setdefault(ca, {})[h_low] = now_t
        self.save_state()

    def get_recent_buyers(self, token_address: str, window_sec: float = 1800.0) -> dict[str, float]:
        """Возвращает активных покупателей в скользящем окне window_sec без вышедших до алерта."""
        ca = str(token_address or "").strip().lower()
        buyers = self.token_buyers.get(ca) or {}
        if not buyers:
            return {}
        ts_map = self.token_buyer_ts.get(ca) or {}
        ts_map_low = {k.lower(): float(v) for k, v in ts_map.items()}
        ex_map = self.token_exited_pre_alert.get(ca) or {}
        now_t = time.time()
        out: dict[str, float] = {}
        for h, usd in buyers.items():
            u = float(usd or 0.0)
            if u <= 0.0:
                continue
            h_low = str(h).lower()
            buy_t = float(ts_map.get(h) or ts_map_low.get(h_low) or 0.0)
            ex_t = float(ex_map.get(h_low) or 0.0)
            if ex_t > 0.0 and (buy_t <= 0.0 or ex_t >= buy_t):
                continue
            if buy_t > 0.0 and window_sec > 0.0 and (now_t - buy_t) > window_sec:
                continue
            out[h] = u
        return out

    def get_recent_first_buy_ts(self, token_address: str, active_handles: Any) -> float:
        """Возвращает самый ранний timestamp покупки среди переданных активных покупателей."""
        ca = str(token_address or "").strip().lower()
        ts_map = self.token_buyer_ts.get(ca) or {}
        ts_map_low = {k.lower(): float(v) for k, v in ts_map.items()}
        found: list[float] = []
        for h in (active_handles or ()):
            t_v = float(ts_map.get(h) or ts_map_low.get(str(h).lower()) or 0.0)
            if t_v > 0.0:
                found.append(t_v)
        if found:
            return min(found)
        return float(self.token_first_buy_ts.get(ca) or time.time())

    def get_digest_snapshot(self, msg_id: int) -> dict[str, Any] | None:
        """Возвращает снимок дайджеста по конкретному message_id с фоллбэком на last_digest_snapshot."""
        snap = self.digest_snapshots.get(str(int(msg_id)))
        if isinstance(snap, dict) and snap:
            return dict(snap)
        if isinstance(self.last_digest_snapshot, dict) and self.last_digest_snapshot:
            return dict(self.last_digest_snapshot)
        return None

    def set_digest_snapshot(self, msg_id: int, snap: dict[str, Any]) -> None:
        """Сохраняет снимок дайджеста по message_id (хранит последние 5) и обновляет fallback."""
        if not isinstance(snap, dict):
            return
        now_ts = time.time()
        key = str(int(msg_id))
        snap_copy = dict(snap)
        self.digest_snapshots.pop(key, None)
        self.digest_snapshots[key] = snap_copy
        if len(self.digest_snapshots) > 5:
            for old_k in list(self.digest_snapshots.keys())[:-5]:
                self.digest_snapshots.pop(old_k, None)
        if len(self.pullback_alerted_set) > 500:
            keep_pb = set(self.tracked_alerts.keys())
            self.pullback_alerted_set &= keep_pb
        if len(self.lead_exit_alerted_set) > 500:
            keep_le = set(self.tracked_alerts.keys())
            self.lead_exit_alerted_set &= keep_le
        if len(self.weak_5m_alerted_set) > 500:
            self.weak_5m_alerted_set &= set(self.tracked_alerts.keys())
        if len(self.lp_drain_alerted_set) > 500:
            self.lp_drain_alerted_set &= set(self.tracked_alerts.keys())
        if len(self.revival_alerted_set) > 500:
            self.revival_alerted_set &= set(self.tracked_alerts.keys())
        if len(self.fading_peak_alerted_set) > 500:
            self.fading_peak_alerted_set &= set(self.tracked_alerts.keys())
        for mk in list(self.midcap_accum.keys()):
            mb = (self.midcap_accum.get(mk) or {}).get("buyers")
            if not isinstance(mb, dict):
                self.midcap_accum.pop(mk, None)
                continue
            for bh in [k for k, v in mb.items() if (now_ts - float((v or {}).get("last_ts") or 0.0)) > 86_400.0]:
                mb.pop(bh, None)
            if not mb:
                self.midcap_accum.pop(mk, None)
        if len(self.midcap_accum) > 400:
            ord_ma = sorted(
                self.midcap_accum.items(),
                key=lambda kv: max((float((b or {}).get("last_ts") or 0.0) for b in ((kv[1] or {}).get("buyers") or {}).values()), default=0.0),
                reverse=True,
            )
            self.midcap_accum = dict(ord_ma[:400])
        if len(self.midcap_accum_alerted_set) > 500:
            self.midcap_accum_alerted_set &= set(self.midcap_accum.keys())
        for sb_k in list(self._proven_shadow_buyers.keys()):
            if sb_k not in self.tracked_alerts and sb_k not in self.token_buyers:
                self._proven_shadow_buyers.pop(sb_k, None)
        self.last_digest_snapshot = snap_copy
        self.save_state()

    def cache_alert_html(
        self,
        chat_id: str,
        message_id: int,
        html_text: str,
        reply_markup: dict[str, Any] | None = None,
        is_photo: bool | None = None,
    ) -> None:
        key = f"{chat_id}:{int(message_id)}"
        prev = self.alert_cache.pop(key, None) or {}
        entry: dict[str, Any] = {
            "html": html_text,
            "markup": reply_markup if isinstance(reply_markup, dict) else prev.get("markup"),
            "is_photo": bool(is_photo) if is_photo is not None else bool(prev.get("is_photo", False)),
        }
        self.alert_cache[key] = entry
        self._dirty = True
        if len(self.alert_cache) > 80:
            for old_k in list(self.alert_cache.keys())[:-80]:
                self.alert_cache.pop(old_k, None)

    def get_cached_alert_html(self, chat_id: str, message_id: int) -> str | None:
        entry = self.alert_cache.get(f"{chat_id}:{int(message_id)}")
        if not entry:
            return None
        val = entry.get("html")
        return str(val) if val else None

    def get_cached_alert_markup(self, chat_id: str, message_id: int) -> dict[str, Any] | None:
        entry = self.alert_cache.get(f"{chat_id}:{int(message_id)}")
        if not entry:
            return None
        mk = entry.get("markup")
        return mk if isinstance(mk, dict) else None

    def is_cached_alert_photo(self, chat_id: str, message_id: int) -> bool:
        entry = self.alert_cache.get(f"{chat_id}:{int(message_id)}")
        return bool(entry.get("is_photo", False)) if entry else False

    def set_token_sec_text(self, token_address: str, sec_text: str) -> None:
        rec = self.tracked_alerts.get(token_address.lower())
        if rec is not None and sec_text and rec.get("sec_text") != sec_text:
            rec["sec_text"] = sec_text
            self.save_state()

    def set_token_dev_meta(
        self,
        token_address: str,
        creator_wallet: str,
        total_supply_raw: int = 0,
        initial_creator_pct: float | None = None,
    ) -> None:
        """Запоминает адрес дева и totalSupply токена для живого DEV DUMP радара (Elysium & Solana)."""
        rec = self.tracked_alerts.get(token_address.lower())
        if rec is None:
            return
        cw_raw = (creator_wallet or "").strip()
        cw = cw_raw.lower()
        changed = False
        is_valid_cw = (cw.startswith("0x") and len(cw) == 42) or (
            not cw.startswith("0x") and 32 <= len(cw_raw) <= 44
        )
        if is_valid_cw and (rec.get("creator_wallet") != cw or rec.get("raw_creator_wallet") != cw_raw):
            rec["creator_wallet"] = cw
            rec["raw_creator_wallet"] = cw_raw
            changed = True
        if total_supply_raw > 0 and int(rec.get("total_supply_raw") or 0) != int(total_supply_raw):
            rec["total_supply_raw"] = int(total_supply_raw)
            changed = True
        if initial_creator_pct is not None and float(rec.get("initial_creator_pct") or 0.0) <= 0.0:
            rec["initial_creator_pct"] = float(initial_creator_pct)
            changed = True
        if changed:
            self.save_state()

    def commit_whale_exit(
        self,
        token_address: str,
        handle: str,
        sell_usd: float,
        count_as_exited: bool = True,
    ) -> None:
        """Фиксирует подтверждённый выход/TP кита ПОСЛЕ прохождения порогов.
        Только крупный выход (count_as_exited=True, >= 60% позиции) добавляет кита в exited_handles (MASS EXIT)."""
        ca = token_address.lower()
        h_clean = str(handle or "").strip()
        h_low = h_clean.lower()
        if not h_low:
            return
        self._recent_exits[(h_low, ca)] = time.monotonic()
        rec = self.tracked_alerts.get(ca)
        if rec is not None:
            exited_set = rec.setdefault("exited_handles", set())
            already_recorded = h_low in exited_set
            if count_as_exited:
                exited_set.add(h_low)
            exited_usd = rec.setdefault("exited_usd", {})
            prev_usd = _safe_float(exited_usd.get(h_clean), 0.0)
            if not already_recorded:
                exited_usd[h_clean] = round(prev_usd + max(0.0, float(sell_usd)), 1)
            else:
                exited_usd[h_clean] = round(max(prev_usd, max(0.0, float(sell_usd))), 1)
            self.save_state()

    def commit_dev_dump(self, token_address: str, tx_hash: str) -> None:
        """Фиксирует отправленный DEV DUMP / DEV MOVE алерт ПОСЛЕ прохождения порогов."""
        ca = token_address.lower()
        tx_l = str(tx_hash or "").strip().lower()
        rec = self.tracked_alerts.get(ca)
        if rec is None:
            return
        changed = False
        if tx_l:
            txs = rec.setdefault("dev_dump_alerted_txs", [])
            if tx_l not in txs:
                txs.append(tx_l)
                if len(txs) > 40:
                    del txs[:-40]
                changed = True
        # Если creator_wallet одновременно является tracked buyer — отмечаем его выход и в exited_handles
        cw = str(rec.get("creator_wallet") or "").lower()
        if cw:
            buyer_h = rec.get("buyers_wallets", {}).get(cw)
            if buyer_h:
                exited_set = rec.setdefault("exited_handles", set())
                if str(buyer_h).lower() not in exited_set:
                    exited_set.add(str(buyer_h).lower())
                    changed = True
        if changed:
            self.save_state()

    def commit_lp_removal(self, token_address: str, tx_hash: str) -> None:
        """Фиксирует отправленный LP REMOVED алерт по tx_hash и обновляет cooldown токена."""
        ca = token_address.lower()
        tx_l = str(tx_hash or "").strip().lower()
        rec = self.tracked_alerts.get(ca)
        if rec is None or not tx_l:
            return
        txs = rec.setdefault("lp_alerted_txs", [])
        if tx_l not in txs:
            txs.append(tx_l)
            if len(txs) > 40:
                del txs[:-40]
        rec["lp_last_alert_ts"] = time.time()
        self.save_state()

    def can_alert_thesis(self, handle: str, token_address: str, ttl_sec: float = 24 * 3600.0) -> bool:
        key = f"{handle.strip().lower()}:{token_address.strip().lower()}"
        ts = self.thesis_seen.get(key)
        return not (ts and (time.time() - ts) < ttl_sec)

    def can_alert_thesis_card(self, token_address: str, ttl_sec: float = 24 * 3600.0) -> bool:
        key = f"card:{token_address.strip().lower()}"
        ts = self.thesis_seen.get(key)
        return not (ts and (time.time() - ts) < ttl_sec)

    def mark_thesis_alerted(self, handle: str, token_address: str, is_card: bool = False) -> None:
        now_ts = time.time()
        ca = token_address.strip().lower()
        self.thesis_seen[f"{handle.strip().lower()}:{ca}"] = now_ts
        if is_card:
            self.thesis_seen[f"card:{ca}"] = now_ts
        self.save_state()

    def is_token_muted(self, token_address: str) -> bool:
        ts = self.muted_tokens.get(token_address.lower())
        return bool(ts and (time.time() - ts <= 24 * 3600.0))

    def toggle_mute_token(self, token_address: str) -> bool:
        ca = token_address.lower()
        if self.is_token_muted(ca):
            self.muted_tokens.pop(ca, None)
            self.save_state()
            return False
        self.muted_tokens[ca] = time.time()
        self.save_state()
        return True

    def mark_token_activity(self, token_address: str, is_mature: bool = False) -> None:
        ca = token_address.lower()
        self.token_updated_at[ca] = time.time()
        if is_mature:
            self.mature_tokens.add(ca)
        self.save_state()

    def has_ai_sent(self, token_address: str) -> bool:
        ts = self.ai_sent_at.get(token_address.lower())
        return bool(ts and (time.time() - ts <= 24 * 3600.0))

    def mark_ai_sent(self, token_address: str) -> None:
        self.ai_sent_at[token_address.lower()] = time.time()
        self.save_state()

    def has_onchain_sent(self, token_address: str) -> bool:
        ts = self.onchain_sent_at.get(token_address.lower())
        return bool(ts and (time.time() - ts <= 24 * 3600.0))

    def mark_onchain_sent(self, token_address: str) -> None:
        self.onchain_sent_at[token_address.lower()] = time.time()
        self.save_state()

    def record_midcap_accum_buy(
        self,
        chain: str,
        token_address: str,
        handle: str,
        buy_usd: float,
        mcap_val: float,
        *,
        is_proven: bool = False,
        ts: float | None = None,
    ) -> dict[str, Any] | None:
        ch = str(chain or "").strip().lower()
        ca_l = str(token_address or "").strip().lower()
        h_raw = str(handle or "").strip().lstrip("@")
        h_low = h_raw.lower()
        if ch not in ("solana", "base", "bsc", "ethereum", "xlayer", "ink") or not ca_l or not h_low:
            return None
        if float(mcap_val or 0.0) < 150_000.0 or float(buy_usd or 0.0) < 300.0:
            return None
        now = float(ts if ts is not None else time.time())
        key = f"{ch}:{ca_l}"
        bucket = self.midcap_accum.setdefault(key, {"buyers": {}})
        buyers = bucket.setdefault("buyers", {})
        for bh in [k for k, v in buyers.items() if (now - float((v or {}).get("last_ts") or 0.0)) > 86_400.0]:
            buyers.pop(bh, None)
        cur = buyers.get(h_low)
        if cur is None:
            buyers[h_low] = {
                "handle": h_raw,
                "usd": round(float(buy_usd), 1),
                "entry_mcap": round(float(mcap_val or 0.0), 1),
                "is_proven": bool(is_proven),
                "first_ts": round(now, 1),
                "last_ts": round(now, 1),
            }
        else:
            prev_u = float(cur.get("usd") or 0.0)
            prev_mc = float(cur.get("entry_mcap") or 0.0)
            new_u = prev_u + float(buy_usd)
            if prev_mc > 0.0 and float(mcap_val or 0.0) > 0.0 and new_u > 0.0:
                cur["entry_mcap"] = round((prev_mc * prev_u + float(mcap_val) * float(buy_usd)) / new_u, 1)
            elif float(mcap_val or 0.0) > 0.0:
                cur["entry_mcap"] = round(float(mcap_val), 1)
            cur["usd"] = round(new_u, 1)
            cur["is_proven"] = bool(cur.get("is_proven") or is_proven)
            cur["first_ts"] = round(min(float(cur.get("first_ts") or now), now), 1)
            cur["last_ts"] = round(max(float(cur.get("last_ts") or now), now), 1)
        if len(self.midcap_accum) > 400:
            oldest_k = min(
                self.midcap_accum.keys(),
                key=lambda k: max((float((b or {}).get("last_ts") or 0.0) for b in ((self.midcap_accum[k] or {}).get("buyers") or {}).values()), default=0.0),
            )
            self.midcap_accum.pop(oldest_k, None)
        self._dirty = True
        return bucket

    def register_alert_for_exit_tracking(
        self,
        token_address: str,
        symbol: str,
        entry_mcap: float,
        targets: list[tuple[str, int, int | None]],
        buyer_wallet: str,
        handle: str,
        pool_address: str = "",
        chain: str = "elysium",
        creator_wallet: str = "",
        initial_creator_pct: float = 0.0,
        total_supply_raw: int = 0,
        alpha_score: int = 0,
        setup: str = "",
        source: str = "",
        lead: str = "",
        buyers_wallets_map: dict[str, str] | None = None,
        is_solo_entry: bool = False,
        entry_liq: float = 0.0,
        whale_entry_mcap: float = 0.0,
        whale_entry_ts: float = 0.0,
    ) -> None:
        """Запоминает алертованный токен и кошельки вошедших китов для Smart Exit, DCA, Потока и 2x..50x."""
        t_key = token_address.lower()
        w_raw = str(buyer_wallet or "").strip()
        w_key = w_raw.lower()
        cw_raw = str(creator_wallet or "").strip()
        cw_low = cw_raw.lower()
        rec = self.tracked_alerts.get(t_key)
        setup_s = str(setup or "").strip().lower()
        source_s = str(source or "").strip().lower()
        lead_s = str(lead or handle or "").strip().lstrip("@")
        if rec is None:
            existing_b = {h.lower() for h in (self.token_buyers.get(t_key) or {}).keys() if h}
            if handle:
                existing_b.add(handle.lower())
            rec = {
                "chain": str(chain or "elysium"),
                "raw_address": str(token_address),
                "symbol": symbol,
                "entry_mcap": entry_mcap,
                "peak_mcap": entry_mcap,
                "targets": list(targets),
                "buyers_wallets": {},
                "initial_buyers": existing_b,
                "exited_handles": set(),
                "exited_usd": {},
                "alerted_at_ts": time.time(),
                "sec_text": "",
                "pool_address": pool_address if chain == "solana" else pool_address.lower(),
                "creator_wallet": cw_low,
                "raw_creator_wallet": cw_raw,
                "initial_creator_pct": float(initial_creator_pct or 0.0),
                "sol_dev_dumped": False,
                "total_supply_raw": int(total_supply_raw or 0),
                "exit_events_ts": [],
                "mass_exit_alerted_at": 0.0,
                "second_wave_buyers": [],
                "second_wave_alerted_at": 0.0,
                "dev_dump_alerted_txs": [],
                "lp_alerted_txs": [],
                "lp_last_alert_ts": 0.0,
                "auto_refreshed_marks": set(),
                "alpha_score": int(alpha_score or 0),
                "pullback_alerted": False,
                "lead_exit_alerted": False,
                "weak_5m_alerted": False,
                "lp_drain_alerted": False,
                "revival_alerted": False,
                "fading_peak_alerted": False,
                "entry_liq": float(entry_liq or 0.0),
                "peak_liq": float(entry_liq or 0.0),
                "peak_liq_mcap": float(entry_mcap or 0.0),
                "min_mcap": float(entry_mcap or 0.0),
                "whale_entry_mcap": float(whale_entry_mcap or 0.0),
                "whale_entry_ts": float(whale_entry_ts or 0.0),
                "is_solo_entry": bool(is_solo_entry or len(existing_b) <= 1),
                "setup": setup_s,
                "source": source_s,
                "lead": lead_s[:32],
            }
            self.tracked_alerts[t_key] = rec
        else:
            if targets:
                merged: list[tuple[str, int, int | None]] = list(rec.get("targets") or [])
                seen_t = {(str(t[0]), int(t[1])) for t in merged}
                for t in targets:
                    tk = (str(t[0]), int(t[1]))
                    if tk not in seen_t:
                        merged.append((str(t[0]), int(t[1]), t[2] if len(t) >= 3 else None))
                        seen_t.add(tk)
                rec["targets"] = merged[-6:]
            if not rec.get("entry_mcap") and entry_mcap > 0:
                rec["entry_mcap"] = entry_mcap
            if entry_mcap > float(rec.get("peak_mcap") or 0.0):
                rec["peak_mcap"] = entry_mcap
            if handle and (time.time() - float(rec.get("alerted_at_ts") or 0.0)) <= 900.0:
                rec.setdefault("initial_buyers", set()).add(handle.lower())
            if pool_address and not rec.get("pool_address"):
                rec["pool_address"] = pool_address if chain == "solana" else pool_address.lower()
            if cw_raw and not rec.get("creator_wallet"):
                rec["creator_wallet"] = cw_low
                rec["raw_creator_wallet"] = cw_raw
            if initial_creator_pct > 0 and float(rec.get("initial_creator_pct") or 0.0) <= 0.0:
                rec["initial_creator_pct"] = float(initial_creator_pct)
            if total_supply_raw > 0 and int(rec.get("total_supply_raw") or 0) <= 0:
                rec["total_supply_raw"] = int(total_supply_raw)
            if alpha_score > 0 and int(rec.get("alpha_score") or 0) < int(alpha_score):
                rec["alpha_score"] = int(alpha_score)
            if setup_s and not rec.get("setup"):
                rec["setup"] = setup_s
            if source_s and not rec.get("source"):
                rec["source"] = source_s
            if lead_s and not rec.get("lead"):
                rec["lead"] = lead_s[:32]
            if float(entry_liq or 0.0) > 0.0 and float(rec.get("entry_liq") or 0.0) <= 0.0:
                rec["entry_liq"] = float(entry_liq)
                if float(rec.get("peak_liq") or 0.0) <= 0.0:
                    rec["peak_liq"] = float(entry_liq)
                    rec["peak_liq_mcap"] = float(entry_mcap or rec.get("entry_mcap") or 0.0)
            if float(rec.get("min_mcap") or 0.0) <= 0.0 and float(entry_mcap or 0.0) > 0.0:
                rec["min_mcap"] = float(entry_mcap)
            if float(whale_entry_mcap or 0.0) > 0.0 and float(rec.get("whale_entry_mcap") or 0.0) <= 0.0:
                rec["whale_entry_mcap"] = float(whale_entry_mcap)
            if float(whale_entry_ts or 0.0) > 0.0 and float(rec.get("whale_entry_ts") or 0.0) <= 0.0:
                rec["whale_entry_ts"] = float(whale_entry_ts)
            if len(rec.get("initial_buyers") or set()) >= 2:
                rec["is_solo_entry"] = False
        if (w_key.startswith("0x") and len(w_key) == 42) or (32 <= len(w_raw) <= 46 and w_raw.isalnum()):
            rec["buyers_wallets"][w_key] = handle
        if isinstance(buyers_wallets_map, dict):
            for bw_raw, bh in buyers_wallets_map.items():
                bw_s = str(bw_raw or "").strip()
                bw_k = bw_s.lower()
                if bh and ((bw_k.startswith("0x") and len(bw_k) == 42) or (32 <= len(bw_s) <= 46 and bw_s.isalnum())):
                    rec["buyers_wallets"][bw_k] = str(bh).strip()
        self.save_state()

    def add_buyer_to_tracked(self, token_address: str, buyer_wallet: str, handle: str) -> None:
        rec = self.tracked_alerts.get(token_address.lower())
        w_raw = str(buyer_wallet or "").strip()
        w_key = w_raw.lower()
        if rec is not None and ((w_key.startswith("0x") and len(w_key) == 42) or (32 <= len(w_raw) <= 46 and w_raw.isalnum())):
            rec["buyers_wallets"][w_key] = handle
            self._dirty = True

    def get_primary_reply_targets(
        self,
        token_address: str,
        topics_map: dict[str, int] | None = None,
    ) -> list[tuple[str, int, int | None]]:
        """
        Возвращает ровно 1 приоритетную цель для реплая на каждый chat_id
        (приоритет тем: combo > vip > feed, при равенстве — самый свежий message_id).
        Полный список rec['targets'] сохраняется для авто-обновления карточек.
        """
        rec = self.tracked_alerts.get(token_address.lower())
        raw_targets = (rec or {}).get("targets") or []
        if not raw_targets:
            return []
        prio_by_thread: dict[int, int] = {}
        if isinstance(topics_map, dict):
            for slot, score in (("combo", 1), ("multichain", 3), ("xlayer_ink", 3), ("solana", 3)):
                tid = topics_map.get(slot)
                if tid is not None:
                    try:
                        prio_by_thread[int(tid)] = score
                    except (TypeError, ValueError):
                        pass
        best_by_chat: dict[str, tuple[tuple[int, int], tuple[str, int, int | None]]] = {}
        for item in raw_targets:
            if not isinstance(item, (list, tuple)) or len(item) < 2:
                continue
            c_id = str(item[0])
            m_id = int(item[1])
            th_id = int(item[2]) if len(item) >= 3 and item[2] is not None else None
            rank = (prio_by_thread.get(th_id, 0) if th_id is not None else 0, m_id)
            prev = best_by_chat.get(c_id)
            if prev is None or rank > prev[0]:
                best_by_chat[c_id] = (rank, (c_id, m_id, th_id))
        return [v[1] for v in best_by_chat.values()]







