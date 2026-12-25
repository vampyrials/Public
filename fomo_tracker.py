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

logger = logging.getLogger("dexscreener-bot")

_SOL_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_KEY_QS_RE = re.compile(r"([?&](?:key|api_key|api-key|apikey|token)=)[^&\s'\"]+", re.IGNORECASE)
_BEARER_RE = re.compile(r"(Bearer\s+)[A-Za-z0-9._\-]+", re.IGNORECASE)


def _redact_fomo_secrets(text: Any, secret: str = "") -> str:
    s = str(text or "")
    if secret:
        s = s.replace(secret, "<REDACTED>")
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


async def check_elysium_v4_lp_trap(client: httpx.AsyncClient, token_addr: str) -> bool:
    """
    Мгновенная (0.2 сек) проверка шаблона рага KALOS / Bound / AKA на Elysium:
    если внутри байткода самого токена (или его EIP-1167/ERC-1967 implementation) зашит адрес
    Uniswap v4 PoolManager, значит сам контракт токена владеет LP-позицией и дев может выдернуть
    100% ликвидности в $0 одной транзакцией.
    """
    if not token_addr or not token_addr.lower().startswith("0x"):
        return False
    code = await _eth_get_code(client, token_addr)
    if not code or len(code) <= 2:
        return False
    if ELYSIUM_V4_POOL_MANAGER_HEX in code:
        return True
    impl = await _resolve_proxy_impl(client, token_addr, code)
    if impl:
        if impl.lower() in SAFE_LAUNCHPAD_IMPLEMENTATIONS:
            return False
        impl_code = await _eth_get_code(client, impl)
        if impl_code and ELYSIUM_V4_POOL_MANAGER_HEX in impl_code:
            return True
    return False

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
            sec_parts = ["Mint/Freeze OK"]
            if lp_locked_pct is not None:
                sec_parts.append(f"LP {lp_locked_pct:.0f}%")
            if top10_pct is not None:
                sec_parts.append(f"Top-10 {top10_pct:.0f}%")
            res["sec_text"] = " · ".join(sec_parts)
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
}
_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


async def check_evm_multichain_security(
    client: httpx.AsyncClient,
    chain: str,
    token_address: str,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """
    Бесплатная ($0) GoPlus проверка безопасности для Base / Ethereum / BSC:
    ловит honeypot, высокие налоги (>=25%), mintable, proxy, reclaim ownership и Top-1/Top-10 холдеров.
    Fail-open при таймауте или сбое API.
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
        "holder_count": 0,
        "lp_locked_pct": None,
        "sec_text": "",
    }
    chain_num = _GOPLUS_CHAIN_IDS.get(str(chain or "").strip().lower())
    ca = str(token_address or "").strip().lower()
    if not chain_num or not _EVM_ADDR_RE.match(ca):
        return res
    gp_key = f"{chain_num}:{ca}"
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

        people_pcts: list[float] = []
        for h in d.get("holders") or []:
            if not isinstance(h, dict):
                continue
            h_addr = str(h.get("address") or "").strip().lower()
            if h_addr in BURN_AND_ZERO_ADDRS or str(h.get("is_contract") or "0") == "1":
                continue
            pct = max(0.0, _safe_float(h.get("percent"), 0.0) * 100.0)
            if pct > 0.0:
                people_pcts.append(pct)
        people_pcts.sort(reverse=True)
        top1_pct = round(min(100.0, people_pcts[0]), 1) if people_pcts else 0.0
        top10_pct = round(min(100.0, sum(people_pcts[:10])), 1) if people_pcts else 0.0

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
        elif lp_locked_pct is not None and lp_locked_pct < 50.0 and holder_count < 1500:
            res["blocked"] = True
            res["reason"] = f"LP lock {lp_locked_pct:.0f}%"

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

        if flags:
            t10_tail = f" · Top-10 {top10_pct:.0f}%" if top10_pct > 0.0 else ""
            res["sec_text"] = "⚠️ " + " · ".join(flags[:3]) + t10_tail
        elif dev_pct > 0.0 or top10_pct > 0.0:
            res["sec_text"] = f"Dev {dev_pct:.0f}% · Top-10 {top10_pct:.0f}%"
        else:
            res["sec_text"] = "Clean"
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
        self._token_holders_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._holders_lock: asyncio.Lock | None = None
        self._holders_lock_loop_id: int | None = None
        self._holders_inflight: dict[str, asyncio.Future[dict[str, Any] | None]] = {}
        self.load()

    def _get_holders_lock(self) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        if self._holders_lock is None or self._holders_lock_loop_id != loop_id:
            self._holders_lock = asyncio.Lock()
            self._holders_lock_loop_id = loop_id
        return self._holders_lock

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
            for item in items:
                if not isinstance(item, dict) or not item.get("handle"):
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

    def save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            rows = sorted(
                self.by_handle.values(),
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

    async def resolve_and_add_handle(
        self,
        client: httpx.AsyncClient,
        raw_input: str,
        fomo_api_key: str,
        radar: ElysiumFomoRadar | None = None,
    ) -> tuple[bool, str]:
        """Разрешает ник или ссылку fomo.family/profile/... в Solana+EVM кошельки и сохраняет в базу."""
        clean = raw_input.strip()
        m = re.search(r"fomo\.family/profile/([A-Za-z0-9_.-]+)", clean, re.IGNORECASE)
        handle = m.group(1) if m else clean.lstrip("@").split("?")[0].strip()
        if not handle:
            return False, "Could not parse FOMO handle."

        safe_h = html.escape(handle)
        existing = self.by_handle.get(handle.lower())
        if existing and existing.get("solana") and existing.get("evm"):
            ex_h = html.escape(str(existing["handle"]))
            return (
                True,
                f"Already tracked: <b>@{ex_h}</b>\n"
                f"• EVM: <code>{html.escape(str(existing['evm']))}</code>\n"
                f"• SOL: <code>{html.escape(str(existing['solana']))}</code>",
            )

        if not fomo_api_key:
            return False, "FOMO_API_KEY is not set for online profile lookup."

        if radar is not None and not radar.can_spend_fomo_credits(credits=250):
            return False, "FOMO API temporarily paused due to credit limit — try later."

        headers = {"Authorization": f"Bearer {fomo_api_key}"}
        q_handle = quote(handle, safe="")
        # Сначала пробуем быстрый store-эндпоинт /v2/wallets/{handle} (250 кред), затем live /v2/users/{handle} (2500 кред)
        for url, est_credits in (
            (f"https://api.fomoapi.io/v2/wallets/{q_handle}", 250),
            (f"https://api.fomoapi.io/v2/users/{q_handle}", 2500),
        ):
            if radar is not None and not radar.can_spend_fomo_credits(credits=est_credits):
                return False, "FOMO API monthly/temporary credit limit exceeded."
            try:
                resp = await client.get(url, headers=headers, timeout=35.0)
                if resp.status_code == 402:
                    if radar is not None:
                        radar.mark_fomo_credits_exhausted(hours=6.0)
                    return False, "FOMO API credits exhausted (402)."
                if resp.status_code in (401, 403):
                    if radar is not None:
                        radar.mark_fomo_credits_exhausted(hours=6.0)
                    logger.warning("FOMO API auth error (%d) при /addfomo", resp.status_code)
                    return False, f"FOMO API auth error ({resp.status_code})."
                if resp.status_code == 429:
                    if radar is not None:
                        radar.mark_fomo_credits_exhausted(hours=0.25)
                    return False, "FOMO API rate-limit (429) — retry in a few minutes."
                if resp.status_code != 200:
                    continue
                if radar is not None:
                    radar.record_fomo_credits(est_credits)
                data = resp.json()
                if not isinstance(data, dict):
                    continue
                wallets = data.get("wallets") or {}
                sol = wallets.get("solana")
                evm = (wallets.get("evm") or "").lower() or None
                if not sol and not evm:
                    continue

                resolved_handle = str(data.get("userHandle") or data.get("handle") or handle).strip()
                pnl = data.get("pnl") or {}
                uid = data.get("userId")
                item = {
                    "handle": resolved_handle,
                    "displayName": data.get("displayName") or resolved_handle,
                    "userId": uid if _has_real_fomo_uid(uid) else None,
                    "solana": sol,
                    "evm": evm,
                    "followers": _safe_int(data.get("followers"), _safe_int((existing or {}).get("followers"), 0)),
                    "pnl_24h": pnl.get("24h") if isinstance(pnl, dict) else None,
                    "pnl_7d": pnl.get("7d") if isinstance(pnl, dict) else None,
                    "pnl_30d": pnl.get("30d") if isinstance(pnl, dict) else None,
                    "pnl_all": data.get("pnlUsd") or (pnl.get("all") if isinstance(pnl, dict) else None),
                    "windows": ["manual"],
                }
                self._index_item(item)
                self.save()
                res_h = html.escape(resolved_handle)
                return (
                    True,
                    f"✅ Added to radar: <b>@{res_h}</b>\n"
                    f"• EVM: <code>{html.escape(str(evm or 'none'))}</code>\n"
                    f"• SOL: <code>{html.escape(str(sol or 'none'))}</code>",
                )
            except Exception as exc:
                logger.warning("Ошибка запроса FOMO API (%s): %s", url, _redact_fomo_secrets(exc, fomo_api_key))

        return False, f"Could not find wallets for <code>@{safe_h}</code> via FOMO API."

    async def refresh_leaderboard_from_fomo_api(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        min_pnl_usd: float = 5000.0,
        radar: ElysiumFomoRadar | None = None,
        windows: tuple[str, ...] = ("24h", "7d"),
    ) -> tuple[int, int]:
        """Подтягивает плюсовых EVM + Solana топов из FOMO API (250 кредитов за окно)."""
        if not api_key or not windows:
            return 0, 0
        if radar is not None and not radar.can_spend_fomo_credits(credits=250):
            return 0, 0
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
        added_cnt = 0
        updated_cnt = 0
        for win in windows:
            if radar is not None and not radar.can_spend_fomo_credits(credits=250):
                break
            try:
                r = await client.get(
                    f"https://api.fomoapi.io/v2/leaderboard/{win}?limit=150",
                    headers=headers,
                    timeout=18.0,
                )
                if r.status_code == 402:
                    if radar is not None:
                        radar.mark_fomo_credits_exhausted(hours=6.0)
                    logger.info("FOMO leaderboard 402: кредиты временно исчерпаны")
                    break
                if r.status_code in (401, 403):
                    if radar is not None:
                        radar.mark_fomo_credits_exhausted(hours=6.0)
                    logger.warning("FOMO leaderboard auth error (%d)", r.status_code)
                    break
                if r.status_code == 429:
                    if radar is not None:
                        radar.mark_fomo_credits_exhausted(hours=0.25)
                    logger.warning("FOMO leaderboard rate-limited (429)")
                    break
                if r.status_code != 200:
                    continue
                if radar is not None:
                    radar.record_fomo_credits(250)
                data = r.json()
                rows = (
                    data
                    if isinstance(data, list)
                    else (data.get("traders") or data.get("leaderboard") or data.get("data") or [])
                )
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    handle = str(row.get("handle") or row.get("username") or "").strip().lstrip("@")
                    if not handle:
                        continue
                    wallets = row.get("wallets") if isinstance(row.get("wallets"), dict) else {}
                    evm = str(wallets.get("evm") or row.get("evm") or "").strip().lower()
                    sol = str(wallets.get("solana") or row.get("solana") or "").strip()
                    is_evm = evm.startswith("0x") and len(evm) == 42
                    is_sol = (not sol.startswith("0x")) and (32 <= len(sol) <= 44)
                    pnl_raw = row.get("pnlUsd") if row.get("pnlUsd") is not None else row.get("pnl")
                    if isinstance(pnl_raw, dict):
                        pnl_val = _safe_float(pnl_raw.get(win) or pnl_raw.get("all"), 0.0)
                    else:
                        pnl_val = _safe_float(pnl_raw, 0.0)
                    followers = _safe_int(row.get("followers"), 0)
                    uid_raw = row.get("userId") or row.get("id")
                    uid = str(uid_raw).strip() if _has_real_fomo_uid(uid_raw) else None

                    existing = (
                        self.by_handle.get(handle.lower())
                        or (self.by_evm.get(evm) if is_evm else None)
                        or (self.by_solana.get(sol) if is_sol else None)
                    )
                    if existing is not None:
                        if uid and not _has_real_fomo_uid(existing.get("userId")):
                            existing["userId"] = uid
                        if is_evm and not existing.get("evm"):
                            existing["evm"] = evm
                        if is_sol and not existing.get("solana"):
                            existing["solana"] = sol
                        if followers > _safe_int(existing.get("followers"), 0):
                            existing["followers"] = followers
                        if pnl_val:
                            existing[f"pnl_{win}"] = round(pnl_val, 1)
                        if uid:
                            existing["fomo_verified"] = True
                        elif existing.get("fomo_verified") is not None:
                            existing["fomo_verified"] = bool(existing["fomo_verified"])
                        if existing.get("balance_usd") is not None:
                            existing["balance_usd"] = round(_safe_float(existing.get("balance_usd"), 0.0), 1)
                        wins_list = existing.get("windows")
                        if not isinstance(wins_list, list):
                            wins_list = []
                            existing["windows"] = wins_list
                        if win not in wins_list:
                            wins_list.append(win)
                        self._index_item(existing)
                        updated_cnt += 1
                    else:
                        if not (is_evm or is_sol) or pnl_val < min_pnl_usd:
                            continue
                        new_item = {
                            "handle": handle,
                            "displayName": row.get("displayName") or handle,
                            "userId": uid,
                            "solana": sol if is_sol else None,
                            "evm": evm if is_evm else None,
                            "followers": followers,
                            "pnl_24h": round(pnl_val, 1) if win == "24h" else None,
                            "pnl_7d": round(pnl_val, 1) if win == "7d" else None,
                            "pnl_30d": round(pnl_val, 1) if win == "30d" else None,
                            "pnl_all": round(pnl_val, 1) if win == "all" else None,
                            "windows": [win],
                        }
                        self._index_item(new_item)
                        added_cnt += 1
            except Exception as exc:
                logger.debug("Ошибка авто-обновления FOMO leaderboard (%s): %s", win, exc)
        if added_cnt > 0 or updated_cnt > 0:
            self.save()
            logger.info("🔄 Авто-обновление FOMO базы: +%d новых, %d обновлено (всего %d)", added_cnt, updated_cnt, len(self.by_handle))
        return added_cnt, updated_cnt

    async def fetch_token_fomo_holders(
        self,
        client: httpx.AsyncClient,
        token_address: str,
        api_key: str,
        limit: int = 10,
        is_auto: bool = False,
        radar: ElysiumFomoRadar | None = None,
    ) -> dict[str, Any] | None:
        """
        Подтягивает живых FOMO-холдеров токена (/token/{ca}/holders, 250 кредитов):
        сумки ($), средняя точка входа, нереализованный PnL и тезисы.
        Бонус: строго отбирает качественных верифицированных EVM-китов (без девов и мелкого шума) в fomo_kols.json.
        Защищено asyncio.Lock + in-flight дедупликацией + дневным/месячным лимитом кредитов + 402/429/401/403 бэкоффом.
        """
        ca = token_address.strip().lower()
        if not api_key or not ca.startswith("0x") or is_ignored_token(ca):
            return None

        cached = self._token_holders_cache.get(ca)
        if cached and (time.monotonic() - cached[0] < 600.0):
            return cached[1]

        shared_fut: asyncio.Future[dict[str, Any] | None] | None = None
        owner_fut: asyncio.Future[dict[str, Any] | None] | None = None
        reserved = False

        async with self._get_holders_lock():
            cached = self._token_holders_cache.get(ca)
            if cached and (time.monotonic() - cached[0] < 600.0):
                return cached[1]
            existing_fut = self._holders_inflight.get(ca)
            if existing_fut is not None and not existing_fut.done():
                shared_fut = existing_fut
            else:
                if radar is not None:
                    if not radar.reserve_fomo_holders_call(is_auto=is_auto):
                        return None
                    reserved = True
                loop = asyncio.get_running_loop()
                owner_fut = loop.create_future()
                self._holders_inflight[ca] = owner_fut

        if shared_fut is not None:
            try:
                return await asyncio.shield(shared_fut)
            except Exception:
                return None

        result: dict[str, Any] | None = None
        try:
            data: dict[str, Any] | None = None
            try:
                r = await client.get(
                    f"https://api.fomoapi.io/token/{ca}/holders",
                    params={"limit": max(1, min(20, int(limit)))},
                    headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                    timeout=10.0,
                )
                if r.status_code == 402:
                    if radar is not None:
                        radar.refund_fomo_holders_call(is_auto=is_auto)
                        radar.mark_fomo_credits_exhausted(hours=6.0)
                    logger.info("FOMO API кредиты временно исчерпаны (402) — переходим на бесплатный ончейн-фоллбэк")
                    return None
                if r.status_code in (401, 403):
                    if radar is not None:
                        radar.refund_fomo_holders_call(is_auto=is_auto)
                        radar.mark_fomo_credits_exhausted(hours=6.0)
                    logger.warning("FOMO API auth error (%d) на /token/%s/holders", r.status_code, ca[:10])
                    return None
                if r.status_code == 429:
                    if radar is not None:
                        radar.refund_fomo_holders_call(is_auto=is_auto)
                        radar.mark_fomo_credits_exhausted(hours=0.25)
                    logger.warning("FOMO API rate-limit (429) на /token/%s/holders — пауза 15м", ca[:10])
                    return None
                if r.status_code != 200:
                    if radar is not None and reserved and r.status_code >= 500:
                        radar.refund_fomo_holders_call(is_auto=is_auto)
                    return None
                raw_json = r.json()
                if isinstance(raw_json, dict):
                    data = raw_json
            except Exception as exc:
                if radar is not None and reserved:
                    radar.refund_fomo_holders_call(is_auto=is_auto)
                logger.debug("Ошибка запроса FOMO /token/%s/holders: %s", ca[:10], exc)
                return None

            if data is None:
                return None

            raw_holders = data.get("holders") or []
            parsed_holders: list[dict[str, Any]] = []
            harvested_new = 0
            updated_existing = False
            cur_harvested = self._harvested_count()
            max_harvested_cap = 100

            for row in raw_holders:
                if not isinstance(row, dict):
                    continue
                try:
                    handle = str(row.get("handle") or "").strip().lstrip("@")
                    if not handle:
                        continue
                    wallet_obj = row.get("wallet") if isinstance(row.get("wallet"), dict) else {}
                    evm = str(wallet_obj.get("evm") or "").strip().lower()
                    sol = str(wallet_obj.get("solana") or "").strip()
                    verified = bool(wallet_obj.get("verified"))
                    followers = _safe_int(row.get("followers"), 0)
                    val_usd = _safe_float(row.get("valueUsd"), 0.0)
                    cost_usd = _safe_float(row.get("costBasisUsd"), 0.0)
                    raw_pnl = row.get("unrealizedPnlUsd") if row.get("unrealizedPnlUsd") is not None else row.get("pnlUsd")
                    pnl_usd = _safe_float(raw_pnl, 0.0)
                    thesis = str(row.get("thesis") or "").strip()
                    is_dev = bool(row.get("isDev"))
                except Exception:
                    continue

                parsed_holders.append(
                    {
                        "handle": handle,
                        "value_usd": val_usd,
                        "cost_usd": cost_usd,
                        "pnl_usd": pnl_usd,
                        "followers": followers,
                        "is_dev": is_dev,
                        "thesis": thesis,
                        "evm": evm,
                    }
                )

                # Строгий автодобор качественных верифицированных EVM-китов (без девов и 0-флв шума)
                if evm.startswith("0x") and len(evm) == 42 and verified and not is_dev:
                    existing = self.by_handle.get(handle.lower()) or self.by_evm.get(evm)
                    if existing is None:
                        qualifies_harvest = (
                            followers >= 2000
                            or (val_usd >= 2000.0 and pnl_usd >= 500.0)
                        )
                        if qualifies_harvest and (cur_harvested + harvested_new) < max_harvested_cap:
                            uid_raw = row.get("userId")
                            new_item = {
                                "handle": handle,
                                "displayName": str(row.get("displayName") or handle),
                                "userId": str(uid_raw).strip() if _has_real_fomo_uid(uid_raw) else None,
                                "solana": sol or None,
                                "evm": evm,
                                "followers": followers,
                                "pnl_24h": None,
                                "pnl_7d": None,
                                "pnl_30d": None,
                                "pnl_all": None,
                                "windows": ["elysium_holders"],
                            }
                            self._index_item(new_item)
                            harvested_new += 1
                    else:
                        if not existing.get("evm"):
                            existing["evm"] = evm
                            self._index_item(existing)
                            updated_existing = True
                        if followers > _safe_int(existing.get("followers"), 0):
                            existing["followers"] = followers
                            updated_existing = True

            if harvested_new > 0 or updated_existing:
                self.save()
                if harvested_new > 0:
                    logger.info(
                        "🧲 Автодобор из FOMO holders (%s): +%d качественных EVM-китов (всего %d)",
                        ca[:10],
                        harvested_new,
                        len(self.by_handle),
                    )

            result = {
                "total_holders": _safe_int(data.get("totalHolders"), len(parsed_holders)),
                "holders": parsed_holders,
                "harvested_new": harvested_new,
            }
            self._token_holders_cache.pop(ca, None)
            self._token_holders_cache[ca] = (time.monotonic(), result)
            if len(self._token_holders_cache) > 200:
                for old_k in list(self._token_holders_cache.keys())[:60]:
                    self._token_holders_cache.pop(old_k, None)
            return result
        finally:
            if owner_fut is not None and not owner_fut.done():
                owner_fut.set_result(result)
            self._holders_inflight.pop(ca, None)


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
        self._proven_shadow_buyers: dict[str, set[str]] = {}
        # Единый атомарный LRU-кэш карточек: "chat_id:msg_id" -> {"html": str, "markup": dict|None, "is_photo": bool}
        self.alert_cache: dict[str, dict[str, Any]] = {}
        self.last_fomo_refresh_ts: float = 0.0
        self.last_digest_snapshot: dict[str, Any] = {}
        self.digest_snapshots: dict[str, dict[str, Any]] = {}
        self.fomo_holders_day: str = ""
        self.fomo_holders_auto_calls: int = 0
        self.fomo_holders_manual_calls: int = 0
        self.fomo_credits_month: str = ""
        self.fomo_credits_month_used: int = 0
        self.fomo_credits_exhausted_until: float = 0.0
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

                self.last_fomo_refresh_ts = float(raw.get("last_fomo_refresh_ts") or 0.0)
                if isinstance(raw.get("last_digest_snapshot"), dict):
                    self.last_digest_snapshot = dict(raw["last_digest_snapshot"])
                loaded_ds = raw.get("digest_snapshots")
                if isinstance(loaded_ds, dict):
                    self.digest_snapshots = {
                        str(k): dict(v)
                        for k, v in list(loaded_ds.items())[-5:]
                        if isinstance(v, dict)
                    }
                self.fomo_holders_day = str(raw.get("fomo_holders_day") or "")
                self.fomo_holders_auto_calls = _safe_int(raw.get("fomo_holders_auto_calls"), 0)
                self.fomo_holders_manual_calls = _safe_int(raw.get("fomo_holders_manual_calls"), 0)
                self.fomo_credits_month = str(raw.get("fomo_credits_month") or "")
                self.fomo_credits_month_used = _safe_int(raw.get("fomo_credits_month_used"), 0)
                self.fomo_credits_exhausted_until = float(raw.get("fomo_credits_exhausted_until") or 0.0)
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
                "x_milestones_sent": {k: sorted(v) for k, v in self.x_milestones_sent.items()},
                "tracked_alerts": serialized_tracked,
                "last_block": self.last_block,
                "last_exit_block": self.last_exit_block,
                "last_lp_block": self.last_lp_block,
                "alert_cache": dict(list(self.alert_cache.items())[-80:]),
                "last_fomo_refresh_ts": self.last_fomo_refresh_ts,
                "last_digest_snapshot": self.last_digest_snapshot,
                "digest_snapshots": dict(list(self.digest_snapshots.items())[-5:]),
                "fomo_holders_day": self.fomo_holders_day,
                "fomo_holders_auto_calls": self.fomo_holders_auto_calls,
                "fomo_holders_manual_calls": self.fomo_holders_manual_calls,
                "fomo_credits_month": self.fomo_credits_month,
                "fomo_credits_month_used": self.fomo_credits_month_used,
                "fomo_credits_exhausted_until": self.fomo_credits_exhausted_until,
                "seen_ws_events": dict(list(self.seen_ws_events.items())[-500:]),
                "last_ws_buy_alert_ts": self.last_ws_buy_alert_ts,
                "thesis_seen": self.thesis_seen,
                "last_combo_ts": self.last_combo_ts,
                "dex_paid_seen": self.dex_paid_seen,
                "recent_sol_migrations": self.recent_sol_migrations,
                "sol_dex_paid_cache": self.sol_dex_paid_cache,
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
                        "is_solo_entry": bool(item.get("is_solo_entry")),
                        "setup": str(item.get("setup") or ""),
                        "source": str(item.get("source") or ""),
                        "lead": str(item.get("lead") or ""),
                    }
                    tal_changed = True
                else:
                    if peak_mc > float(existing.get("peak_mcap") or 0.0):
                        existing["peak_mcap"] = peak_mc
                        tal_changed = True
                    cur_bw = existing.setdefault("buyers_wallets", {})
                    for wk, wv in bw_in.items():
                        if wk and wk not in cur_bw:
                            cur_bw[wk] = wv
                            tal_changed = True
            if tal_changed:
                self._dirty = True

    def _roll_credit_windows(self) -> None:
        now_utc = datetime.now(timezone.utc)
        today = now_utc.strftime("%Y-%m-%d")
        month = now_utc.strftime("%Y-%m")
        if self.fomo_holders_day != today:
            self.fomo_holders_day = today
            self.fomo_holders_auto_calls = 0
            self.fomo_holders_manual_calls = 0
        if self.fomo_credits_month != month:
            self.fomo_credits_month = month
            self.fomo_credits_month_used = 0

    def can_spend_fomo_credits(self, credits: int = 250, monthly_cap: int = 240_000) -> bool:
        """Общий предохранитель месячного лимита (250K/мес с буфером) и паузы при 402/429/401."""
        if self.fomo_credits_exhausted_until > time.time():
            return False
        self._roll_credit_windows()
        return (self.fomo_credits_month_used + max(0, int(credits))) <= monthly_cap

    def record_fomo_credits(self, credits: int) -> None:
        self._roll_credit_windows()
        self.fomo_credits_month_used += max(0, int(credits))
        self.save_state()

    def can_spend_fomo_holders(
        self,
        is_auto: bool = False,
        max_daily_auto: int = 20,
        max_daily_manual: int = 40,
        monthly_cap: int = 240_000,
    ) -> bool:
        """Дневной и месячный предохранитель FOMO-кредитов: max 20 авто + 40 ручных/сутки, 240K/мес + пауза при 402."""
        if not self.can_spend_fomo_credits(credits=250, monthly_cap=monthly_cap):
            return False
        if is_auto:
            return self.fomo_holders_auto_calls < max_daily_auto
        return self.fomo_holders_manual_calls < max_daily_manual

    def reserve_fomo_holders_call(
        self,
        is_auto: bool = False,
        max_daily_auto: int = 20,
        max_daily_manual: int = 40,
        monthly_cap: int = 240_000,
    ) -> bool:
        """Атомарно проверяет и резервирует 250 кредитов ДО HTTP-запроса (исключает race double-spend)."""
        if not self.can_spend_fomo_holders(
            is_auto=is_auto,
            max_daily_auto=max_daily_auto,
            max_daily_manual=max_daily_manual,
            monthly_cap=monthly_cap,
        ):
            return False
        if is_auto:
            self.fomo_holders_auto_calls += 1
        else:
            self.fomo_holders_manual_calls += 1
        self.fomo_credits_month_used += 250
        self.save_state()
        return True

    def refund_fomo_holders_call(self, is_auto: bool = False) -> None:
        """Возвращает зарезервированный вызов при сетевом сбое / 402 / 429 / 5xx."""
        self._roll_credit_windows()
        if is_auto and self.fomo_holders_auto_calls > 0:
            self.fomo_holders_auto_calls -= 1
        elif (not is_auto) and self.fomo_holders_manual_calls > 0:
            self.fomo_holders_manual_calls -= 1
        self.fomo_credits_month_used = max(0, self.fomo_credits_month_used - 250)
        self.save_state()

    def record_fomo_holders_call(self, is_auto: bool = False) -> None:
        self._roll_credit_windows()
        if is_auto:
            self.fomo_holders_auto_calls += 1
        else:
            self.fomo_holders_manual_calls += 1
        self.fomo_credits_month_used += 250
        self.save_state()

    def mark_fomo_credits_exhausted(self, hours: float = 6.0) -> None:
        self.fomo_credits_exhausted_until = max(
            self.fomo_credits_exhausted_until,
            time.time() + hours * 3600.0,
        )
        self.save_state()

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
        src = str(source or "fomo_ws").strip().lower()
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
        key = str(int(msg_id))
        snap_copy = dict(snap)
        self.digest_snapshots.pop(key, None)
        self.digest_snapshots[key] = snap_copy
        if len(self.digest_snapshots) > 5:
            for old_k in list(self.digest_snapshots.keys())[:-5]:
                self.digest_snapshots.pop(old_k, None)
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
            for slot, score in (("combo", 1), ("multichain", 3), ("solana", 3)):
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

    async def _rpc_call(self, client: httpx.AsyncClient, method: str, params: list[Any]) -> Any:
        resp = await client.post(
            ELYSIUM_RPC_URL,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
            timeout=12.0,
        )
        resp.raise_for_status()
        data = resp.json()
        if "error" in data:
            raise RuntimeError(str(data["error"]))
        return data.get("result")

    async def _get_decimals(self, client: httpx.AsyncClient, token_addr: str) -> int:
        cached = self._decimals_cache.get(token_addr)
        if cached is not None:
            return cached
        try:
            res = await self._rpc_call(
                client,
                "eth_call",
                [{"to": token_addr, "data": "0x313ce567"}, "latest"],
            )
            parsed = _parse_hex_uint(res)
            if parsed is None:
                return 18
            dec = parsed if 0 <= parsed <= 36 else 18
            self._decimals_cache[token_addr] = dec
            if len(self._decimals_cache) > 500:
                for old_k in list(self._decimals_cache.keys())[:100]:
                    self._decimals_cache.pop(old_k, None)
            return dec
        except Exception:
            # НЕ кэшируем fallback 18 при сбое RPC, чтобы не сломать оценку 6/8/9-decimal токенов на всю смену
            return 18

    async def _get_token_balance_raw_strict(
        self, client: httpx.AsyncClient, token_addr: str, holder_addr: str
    ) -> int | None:
        """Читает balanceOf(holder) напрямую через RPC. Возвращает None при сбое RPC (fail-safe)."""
        h_clean = holder_addr.lower().removeprefix("0x")
        if len(h_clean) != 40:
            return None
        try:
            res = await self._rpc_call(
                client,
                "eth_call",
                [{"to": token_addr, "data": "0x70a08231" + ("0" * 24) + h_clean}, "latest"],
            )
            return _parse_hex_uint(res)
        except Exception:
            return None

    async def _get_token_balance_raw(self, client: httpx.AsyncClient, token_addr: str, holder_addr: str) -> int:
        """Читает balanceOf(holder) напрямую через RPC (для показа остатка у дева после DEV DUMP)."""
        val = await self._get_token_balance_raw_strict(client, token_addr, holder_addr)
        return val if val is not None else 0

    async def poll_new_buys(
        self,
        client: httpx.AsyncClient,
        extra_wallets: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        """Возвращает список подтверждённых новых покупок FOMO-трейдеров и SHADOW SMART на Elysium."""
        topics_to = list(self.directory.padded_evm_topics())
        extra_lower = {w.lower() for w in (extra_wallets or set()) if w.startswith("0x") and len(w) == 42}
        if extra_lower:
            existing = set(topics_to)
            for w in extra_lower:
                padded = "0x" + ("0" * 24) + w[2:]
                if padded not in existing:
                    topics_to.append(padded)
                    existing.add(padded)
        if not topics_to:
            return []

        try:
            head_hex = await self._rpc_call(client, "eth_blockNumber", [])
            head = int(head_hex, 16)
        except Exception as exc:
            self.rpc_consecutive_errors += 1
            logger.debug("ElysiumFomoRadar eth_blockNumber error: %s", exc)
            return []

        if self.last_block is None or self.last_block > head:
            # При первом старте сканируем последние ~2 минуты блоков и запоминаем позицию
            self.last_block = max(0, head - 120)

        if head <= self.last_block:
            self.last_rpc_ok_mono = time.monotonic()
            self.rpc_consecutive_errors = 0
            self.rpc_alert_sent = False
            self._last_block_range = None
            return []

        scan_start = max(self.last_block + 1, head - 2400)
        topic_chunks = [topics_to[i : i + 300] for i in range(0, len(topics_to), 300)]

        all_logs: list[dict[str, Any]] = []
        seen_log_keys: set[tuple[str, str]] = set()
        cur_from = scan_start
        scanned_to: int | None = None

        # Сканируем чанками <= 400 блоков и <= 300 адресов (параллельно до 6 чанков адресов);
        # last_block сдвигаем ТОЛЬКО после успеха всех чанков блока
        log_sem = asyncio.Semaphore(6)

        async def _fetch_chunk_logs(f_blk: int, t_blk: int, t_chunk: list[str]) -> list[dict[str, Any]]:
            async with log_sem:
                res = await self._rpc_call(
                    client,
                    "eth_getLogs",
                    [
                        {
                            "fromBlock": hex(f_blk),
                            "toBlock": hex(t_blk),
                            "topics": [ERC20_TRANSFER_TOPIC, None, t_chunk],
                        }
                    ],
                )
                return res if isinstance(res, list) else []

        while cur_from <= head:
            cur_to = min(head, cur_from + 399)
            chunk_logs: list[dict[str, Any]] = []
            try:
                chunk_results = await asyncio.gather(
                    *(_fetch_chunk_logs(cur_from, cur_to, tc) for tc in topic_chunks)
                )
                for res_list in chunk_results:
                    chunk_logs.extend(res_list)
            except Exception as exc:
                self.rpc_consecutive_errors += 1
                logger.warning("ElysiumFomoRadar eth_getLogs error (%d-%d): %s", cur_from, cur_to, exc)
                break

            self.last_block = cur_to
            scanned_to = cur_to
            self.last_rpc_ok_mono = time.monotonic()
            self.rpc_consecutive_errors = 0
            self.rpc_alert_sent = False

            for lg in chunk_logs:
                if not isinstance(lg, dict):
                    continue
                lk = (str(lg.get("transactionHash") or "").lower(), str(lg.get("logIndex") or ""))
                if lk in seen_log_keys:
                    continue
                seen_log_keys.add(lk)
                all_logs.append(lg)

            cur_from = cur_to + 1

        self._last_block_range = (scan_start, scanned_to) if scanned_to is not None else None
        if not all_logs:
            return []

        # Очистка старых кулдаунов (>60 мин)
        now = time.monotonic()
        for k in [k for k, ts in self._recent_alerts.items() if now - ts > 3600.0]:
            self._recent_alerts.pop(k, None)

        # Группируем входящие ERC-20 трансферы (строго len(topics)==3 и непустой hex data — защита от ERC-721!)
        grouped: dict[tuple[str, str, str], int] = {}
        for lg in all_logs:
            token_addr = str(lg.get("address") or "").lower()
            if not token_addr or is_ignored_token(token_addr):
                continue
            topics = lg.get("topics") or []
            if len(topics) != 3:
                continue
            raw_amt = _parse_hex_uint(lg.get("data"))
            if raw_amt is None or raw_amt <= 0:
                continue
            t2 = str(topics[2])
            if len(t2) < 42:
                continue
            kol_addr = "0x" + t2[-40:].lower()
            tx_hash = str(lg.get("transactionHash") or "").lower()
            if tx_hash:
                grouped[(tx_hash, token_addr, kol_addr)] = (
                    grouped.get((tx_hash, token_addr, kol_addr), 0) + raw_amt
                )

        if not grouped:
            return []

        receipt_cache: dict[str, dict[str, Any] | None] = {}
        confirmed_events: list[dict[str, Any]] = []
        pending_items: list[tuple[str, str, str, int, dict[str, Any], bool, bool]] = []
        txs_to_fetch: list[str] = []
        seen_txs: set[str] = set()

        for (tx_hash, token_addr, kol_addr), raw_amt in grouped.items():
            if self.is_token_muted(token_addr):
                continue
            trader = self.directory.lookup_wallet(kol_addr)
            is_shadow = False
            if not trader:
                if kol_addr in extra_lower:
                    is_shadow = True
                    trader = {"handle": f"shadow_{kol_addr[2:8]}", "followers": 0}
                else:
                    continue
            handle = str(trader["handle"])
            dedupe_key = (handle.lower(), token_addr)
            is_repeat_buy = False
            if dedupe_key in self._recent_alerts:
                # Повторную докупку (DCA) пропускаем только для отслеживаемых токенов и с кулдауном >= 3 мин
                if (
                    token_addr in self.tracked_alerts
                    and (now - self._recent_alerts[dedupe_key]) >= 180.0
                ):
                    is_repeat_buy = True
                else:
                    continue
            pending_items.append((tx_hash, token_addr, kol_addr, raw_amt, trader, is_repeat_buy, is_shadow))
            if tx_hash not in seen_txs:
                seen_txs.add(tx_hash)
                txs_to_fetch.append(tx_hash)

        if txs_to_fetch:
            rcpt_sem = asyncio.Semaphore(10)

            async def _fetch_rcpt(txh: str) -> tuple[str, dict[str, Any] | None]:
                async with rcpt_sem:
                    try:
                        r = await self._rpc_call(client, "eth_getTransactionReceipt", [txh])
                        return txh, (r if isinstance(r, dict) else None)
                    except Exception:
                        return txh, None

            fetched_rcpts = await asyncio.gather(*(_fetch_rcpt(txh) for txh in txs_to_fetch))
            for txh, r_obj in fetched_rcpts:
                receipt_cache[txh] = r_obj

        for tx_hash, token_addr, kol_addr, raw_amt, trader, is_repeat_buy, is_shadow in pending_items:
            rcpt = receipt_cache.get(tx_hash)
            if not isinstance(rcpt, dict):
                continue

            rcpt_logs = rcpt.get("logs") or []
            # 1. Анти-аирдроп проверка: в транзакции обязан быть реальный Swap на DEX
            has_dex_swap = any(
                str((rl.get("topics") or [""])[0] or "").lower() in DEX_SWAP_TOPICS
                for rl in rcpt_logs
                if isinstance(rl, dict)
            )
            if not has_dex_swap:
                continue

            # 2. Анти-арбитраж / MEV (с защитой tax/fee-on-transfer токенов):
            # скипаем только если в этой же tx обратно ушло >= 50% купленного объёма
            same_tx_out = 0
            unique_recipients: set[str] = set()
            for rl in rcpt_logs:
                if not isinstance(rl, dict):
                    continue
                if str(rl.get("address") or "").lower() != token_addr:
                    continue
                rl_topics = rl.get("topics") or []
                if len(rl_topics) != 3 or str(rl_topics[0]).lower() != ERC20_TRANSFER_TOPIC:
                    continue
                t_from = str(rl_topics[1])
                t_to = str(rl_topics[2])
                if len(t_to) >= 42:
                    unique_recipients.add("0x" + t_to[-40:].lower())
                if len(t_from) >= 42 and ("0x" + t_from[-40:].lower()) == kol_addr:
                    out_v = _parse_hex_uint(rl.get("data"))
                    if out_v and out_v > 0:
                        same_tx_out += out_v

            if same_tx_out >= raw_amt * 0.5:
                continue

            # 3. В транзакции не должно быть массовой ERC-20 рассылки этого токена десяткам получателей
            if len(unique_recipients) > 4:
                continue

            decimals = await self._get_decimals(client, token_addr)
            token_amount = raw_amt / (10 ** decimals)

            confirmed_events.append(
                {
                    "chain_id": "elysium",
                    "token_address": token_addr,
                    "token_amount": token_amount,
                    "tx_hash": tx_hash,
                    "trader": trader,
                    "wallet": kol_addr,
                    "is_repeat_buy": is_repeat_buy,
                    "is_shadow": is_shadow,
                }
            )

        return confirmed_events

    async def poll_new_exits(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        """
        Отслеживает продажи (Smart Exit / DEV DUMP) и прямые крупные переводы дева (DEV MOVE >= 2% supply без Swap).
        Использует независимый курсор last_exit_block (не пропускает блоки при сбое RPC) и НЕ фиксирует
        _recent_exits / dev_dump_alerted_txs до подтверждения порогов через commit_whale_exit / commit_dev_dump.
        """
        if self.last_block is None:
            return []

        now = time.monotonic()
        now_ts = time.time()
        self._prune_state()
        for k in [k for k, ts in self._recent_exits.items() if now - ts > 900.0]:
            self._recent_exits.pop(k, None)

        if not self.tracked_alerts:
            self.last_exit_block = self.last_block
            return []

        # Для Smart Exit / DEV DUMP берём активные не-замученные токены не старше 6ч
        active_exit_tokens = {
            k: v
            for k, v in self.tracked_alerts.items()
            if k.startswith("0x")
            and str(v.get("chain") or "elysium") == "elysium"
            and not self.is_token_muted(k)
            and not is_ignored_token(k, str(v.get("symbol") or ""))
            and (now_ts - float(v.get("alerted_at_ts") or 0.0)) <= 6 * 3600.0
        }
        if not active_exit_tokens:
            self.last_exit_block = self.last_block
            return []

        target_head = self.last_block
        if self.last_exit_block is None or self.last_exit_block > target_head:
            if self._last_block_range:
                self.last_exit_block = max(0, self._last_block_range[0] - 1)
            else:
                self.last_exit_block = max(0, target_head - 120)

        if target_head <= self.last_exit_block:
            return []

        token_addrs = list(active_exit_tokens.keys())
        all_wallets: set[str] = set()
        for rec in active_exit_tokens.values():
            all_wallets.update(rec.get("buyers_wallets", {}).keys())
            cw = str(rec.get("creator_wallet") or "").lower()
            if cw.startswith("0x") and len(cw) == 42:
                all_wallets.add(cw)
        if not all_wallets:
            self.last_exit_block = target_head
            return []

        topics_from = ["0x" + ("0" * 24) + w[2:] for w in all_wallets if w.startswith("0x") and len(w) == 42]
        topic_chunks = [topics_from[i : i + 300] for i in range(0, len(topics_from), 300)]

        scan_start = max(self.last_exit_block + 1, target_head - 2400)
        all_logs: list[dict[str, Any]] = []
        seen_log_keys: set[tuple[str, str]] = set()
        cur_from = scan_start

        exit_log_sem = asyncio.Semaphore(4)

        async def _fetch_exit_chunk(f_blk: int, t_blk: int, t_chunk: list[str]) -> list[dict[str, Any]]:
            async with exit_log_sem:
                res = await self._rpc_call(
                    client,
                    "eth_getLogs",
                    [
                        {
                            "fromBlock": hex(f_blk),
                            "toBlock": hex(t_blk),
                            "address": token_addrs,
                            "topics": [ERC20_TRANSFER_TOPIC, t_chunk, None],
                        }
                    ],
                )
                return res if isinstance(res, list) else []

        while cur_from <= target_head:
            cur_to = min(target_head, cur_from + 399)
            chunk_logs: list[dict[str, Any]] = []
            try:
                chunk_results = await asyncio.gather(
                    *(_fetch_exit_chunk(cur_from, cur_to, tc) for tc in topic_chunks)
                )
                for res_list in chunk_results:
                    chunk_logs.extend(res_list)
            except Exception as exc:
                logger.debug("ElysiumFomoRadar poll_new_exits eth_getLogs error (%d-%d): %s", cur_from, cur_to, exc)
                break

            self.last_exit_block = cur_to
            for lg in chunk_logs:
                if not isinstance(lg, dict):
                    continue
                lk = (str(lg.get("transactionHash") or "").lower(), str(lg.get("logIndex") or ""))
                if lk in seen_log_keys:
                    continue
                seen_log_keys.add(lk)
                all_logs.append(lg)
            cur_from = cur_to + 1

        if not all_logs:
            return []

        # Группируем исходящие ERC-20 трансферы (строго len(topics)==3, исключаем burn и self-transfer)
        grouped_amt: dict[tuple[str, str, str], int] = {}
        grouped_tos: dict[tuple[str, str, str], set[str]] = {}
        for lg in all_logs:
            token_addr = str(lg.get("address") or "").lower()
            rec = self.tracked_alerts.get(token_addr)
            if not rec:
                continue
            topics = lg.get("topics") or []
            if len(topics) != 3:
                continue
            raw_amt = _parse_hex_uint(lg.get("data"))
            if raw_amt is None or raw_amt <= 0:
                continue
            t1 = str(topics[1])
            t2 = str(topics[2])
            if len(t1) < 42 or len(t2) < 42:
                continue
            seller_addr = "0x" + t1[-40:].lower()
            to_addr = "0x" + t2[-40:].lower()
            # Пропускаем сжигания и переводы самому себе (исключает ложные DEV DUMP на burn/self-transfer)
            if to_addr in BURN_AND_ZERO_ADDRS or to_addr == seller_addr:
                continue
            is_known_buyer = seller_addr in rec.get("buyers_wallets", {})
            is_creator = bool(rec.get("creator_wallet")) and (seller_addr == str(rec.get("creator_wallet")).lower())
            if not (is_known_buyer or is_creator):
                continue
            tx_hash = str(lg.get("transactionHash") or "").lower()
            if tx_hash:
                gk = (tx_hash, token_addr, seller_addr)
                grouped_amt[gk] = grouped_amt.get(gk, 0) + raw_amt
                grouped_tos.setdefault(gk, set()).add(to_addr)

        if not grouped_amt:
            return []

        receipt_cache: dict[str, dict[str, Any] | None] = {}
        eoa_cache: dict[str, bool] = {}
        confirmed_exits: list[dict[str, Any]] = []
        pending_exits: list[tuple[str, str, str, int, dict[str, Any], bool, str]] = []
        txs_to_fetch: list[str] = []
        seen_txs: set[str] = set()

        for (tx_hash, token_addr, seller_addr), raw_out in grouped_amt.items():
            rec = self.tracked_alerts.get(token_addr)
            if not rec:
                continue
            creator_w = str(rec.get("creator_wallet") or "").lower()
            is_dev_seller = bool(creator_w) and (seller_addr == creator_w)
            buyer_handle = str(rec.get("buyers_wallets", {}).get(seller_addr) or "")
            handle = "DEV" if is_dev_seller else buyer_handle
            if not handle:
                continue

            if is_dev_seller:
                if tx_hash in (rec.get("dev_dump_alerted_txs") or []):
                    continue
            else:
                if handle.lower() in rec.get("exited_handles", set()):
                    continue
                dedupe_key = (handle.lower(), token_addr)
                if dedupe_key in self._recent_exits:
                    continue
            pending_exits.append((tx_hash, token_addr, seller_addr, raw_out, rec, is_dev_seller, handle))
            if tx_hash not in seen_txs:
                seen_txs.add(tx_hash)
                txs_to_fetch.append(tx_hash)

        if txs_to_fetch:
            rcpt_sem = asyncio.Semaphore(10)

            async def _fetch_exit_rcpt(txh: str) -> tuple[str, dict[str, Any] | None]:
                async with rcpt_sem:
                    try:
                        r = await self._rpc_call(client, "eth_getTransactionReceipt", [txh])
                        return txh, (r if isinstance(r, dict) else None)
                    except Exception:
                        return txh, None

            for txh, r_obj in await asyncio.gather(*(_fetch_exit_rcpt(txh) for txh in txs_to_fetch)):
                receipt_cache[txh] = r_obj

        for tx_hash, token_addr, seller_addr, raw_out, rec, is_dev_seller, handle in pending_exits:
            creator_w = str(rec.get("creator_wallet") or "").lower()
            buyer_handle = str(rec.get("buyers_wallets", {}).get(seller_addr) or "")
            rcpt = receipt_cache.get(tx_hash)
            if not isinstance(rcpt, dict):
                continue

            rcpt_logs = rcpt.get("logs") or []

            # Вычитаем встречные входящие трансферы этого же токена обратно продавцу (анти-арб / возврат / рефанд)
            same_tx_in = 0
            has_dex_swap = False
            for rl in rcpt_logs:
                if not isinstance(rl, dict):
                    continue
                rl_topics = rl.get("topics") or []
                if rl_topics and str(rl_topics[0] or "").lower() in DEX_SWAP_TOPICS:
                    has_dex_swap = True
                if (
                    str(rl.get("address") or "").lower() == token_addr
                    and len(rl_topics) == 3
                    and str(rl_topics[0]).lower() == ERC20_TRANSFER_TOPIC
                ):
                    t_to = str(rl_topics[2])
                    if len(t_to) >= 42 and ("0x" + t_to[-40:].lower()) == seller_addr:
                        in_v = _parse_hex_uint(rl.get("data"))
                        if in_v and in_v > 0:
                            same_tx_in += in_v

            net_out = raw_out - same_tx_in
            if net_out <= 0:
                continue

            supply_raw = int(rec.get("total_supply_raw") or 0)
            has_supply = supply_raw > 0
            decimals = await self._get_decimals(client, token_addr)
            token_amount = net_out / (10 ** decimals)

            if has_dex_swap:
                if is_dev_seller:
                    dumped_pct = (net_out / supply_raw * 100.0) if has_supply else 0.0
                    rem_pct = 0.0
                    if has_supply:
                        rem_raw = await self._get_token_balance_raw(client, token_addr, creator_w or seller_addr)
                        rem_pct = rem_raw / supply_raw * 100.0
                    confirmed_exits.append(
                        {
                            "chain_id": "elysium",
                            "token_address": token_addr,
                            "token_amount": token_amount,
                            "tx_hash": tx_hash,
                            "handle": "DEV",
                            "wallet": seller_addr,
                            "also_buyer_handle": buyer_handle,
                            "alert_meta": rec,
                            "is_dev_dump": True,
                            "is_dev_transfer": False,
                            "dumped_pct": round(dumped_pct, 2),
                            "dev_remaining_pct": round(rem_pct, 2),
                            "has_supply": has_supply,
                        }
                    )
                else:
                    rem_raw_w = await self._get_token_balance_raw_strict(client, token_addr, seller_addr)
                    if rem_raw_w is not None:
                        total_before_w = net_out + rem_raw_w
                        sold_pct_w: float | None = round((net_out / total_before_w) * 100.0, 1) if total_before_w > 0 else 100.0
                        rem_tokens_w = rem_raw_w / (10 ** decimals)
                        has_bal_w = True
                    else:
                        sold_pct_w = None
                        rem_tokens_w = 0.0
                        has_bal_w = False
                    confirmed_exits.append(
                        {
                            "chain_id": "elysium",
                            "token_address": token_addr,
                            "token_amount": token_amount,
                            "tx_hash": tx_hash,
                            "handle": handle,
                            "wallet": seller_addr,
                            "alert_meta": rec,
                            "is_dev_dump": False,
                            "is_dev_transfer": False,
                            "dumped_pct": 0.0,
                            "dev_remaining_pct": 0.0,
                            "has_supply": has_supply,
                            "sold_pct": sold_pct_w,
                            "rem_tokens": rem_tokens_w,
                            "has_balance": has_bal_w,
                        }
                    )
            elif is_dev_seller and has_supply:
                # Без DEX Swap: ловим прямой перевод девом >= 2.0% сапплая на сторонний EOA (подготовка к дампу с бёрнера!)
                moved_pct = net_out / supply_raw * 100.0
                if moved_pct < 2.0:
                    continue
                pool_addr = str(rec.get("pool_address") or "").lower()
                excluded_tos = set(BURN_AND_ZERO_ADDRS)
                excluded_tos.add(V4_POOL_MANAGER_ADDR)
                excluded_tos.add(seller_addr)
                if pool_addr:
                    excluded_tos.add(pool_addr)
                cand_tos = [a for a in sorted(grouped_tos.get((tx_hash, token_addr, seller_addr), set())) if a not in excluded_tos]
                target_eoa = ""
                for dst in cand_tos:
                    if dst not in eoa_cache:
                        code = await _eth_get_code(client, dst, timeout=5.0)
                        # Fail-closed: считаем EOA только при валидном ответе RPC ('0x' или EIP-7702 '0xef0100')
                        eoa_cache[dst] = bool(code is not None and (len(code) <= 2 or code.startswith("0xef0100")))
                    if eoa_cache[dst]:
                        target_eoa = dst
                        break
                if not target_eoa:
                    continue
                rem_raw = await self._get_token_balance_raw(client, token_addr, creator_w or seller_addr)
                rem_pct = rem_raw / supply_raw * 100.0
                confirmed_exits.append(
                    {
                        "chain_id": "elysium",
                        "token_address": token_addr,
                        "token_amount": token_amount,
                        "tx_hash": tx_hash,
                        "handle": "DEV",
                        "wallet": seller_addr,
                        "to_wallet": target_eoa,
                        "also_buyer_handle": buyer_handle,
                        "alert_meta": rec,
                        "is_dev_dump": False,
                        "is_dev_transfer": True,
                        "dumped_pct": round(moved_pct, 2),
                        "dev_remaining_pct": round(rem_pct, 2),
                        "has_supply": True,
                    }
                )

        return confirmed_exits

    async def poll_new_lp_removals(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        """
        5-секундный радар реального вывода ликвидности Uniswap v4 (PoolManager ModifyLiquidity с liquidityDelta < 0).
        Строго игнорирует liquidityDelta == 0 (сбор комиссий poke) и liquidityDelta > 0 (добавление LP).
        """
        if self.last_block is None:
            return []

        now_ts = time.time()
        pool_to_ca: dict[str, tuple[str, dict[str, Any]]] = {}
        for ca, rec in self.tracked_alerts.items():
            if self.is_token_muted(ca) or is_ignored_token(ca, str(rec.get("symbol") or "")):
                continue
            if (now_ts - float(rec.get("alerted_at_ts") or 0.0)) > 6 * 3600.0:
                continue
            pid = str(rec.get("pool_address") or "").strip().lower()
            if pid.startswith("0x") and len(pid) == 66:
                pool_to_ca[pid] = (ca, rec)

        target_head = self.last_block
        if not pool_to_ca:
            self.last_lp_block = target_head
            return []

        if self.last_lp_block is None or self.last_lp_block > target_head:
            self.last_lp_block = max(0, target_head - 60)

        if target_head <= self.last_lp_block:
            return []

        pool_ids = list(pool_to_ca.keys())
        scan_start = max(self.last_lp_block + 1, target_head - 1600)
        all_logs: list[dict[str, Any]] = []
        seen_keys: set[tuple[str, str]] = set()
        cur_from = scan_start

        lp_log_sem = asyncio.Semaphore(4)

        async def _fetch_lp_chunk(f_blk: int, t_blk: int, c_pids: list[str]) -> list[dict[str, Any]]:
            async with lp_log_sem:
                res = await self._rpc_call(
                    client,
                    "eth_getLogs",
                    [
                        {
                            "fromBlock": hex(f_blk),
                            "toBlock": hex(t_blk),
                            "address": V4_POOL_MANAGER_ADDR,
                            "topics": [V4_MODIFY_LIQUIDITY_TOPIC, c_pids],
                        }
                    ],
                )
                return res if isinstance(res, list) else []

        pid_chunks = [pool_ids[idx : idx + 150] for idx in range(0, len(pool_ids), 150)]
        while cur_from <= target_head:
            cur_to = min(target_head, cur_from + 399)
            try:
                chunk_results = await asyncio.gather(
                    *(_fetch_lp_chunk(cur_from, cur_to, cp) for cp in pid_chunks)
                )
            except Exception as exc:
                logger.debug("poll_new_lp_removals eth_getLogs error (%d-%d): %s", cur_from, cur_to, exc)
                break
            for res in chunk_results:
                for lg in res:
                    if not isinstance(lg, dict):
                        continue
                    lk = (str(lg.get("transactionHash") or "").lower(), str(lg.get("logIndex") or ""))
                    if lk not in seen_keys:
                        seen_keys.add(lk)
                        all_logs.append(lg)
            self.last_lp_block = cur_to
            cur_from = cur_to + 1

        if not all_logs:
            return []

        # Отбираем строго события с liquidityDelta < 0 (реальный вывод ликвидности)
        neg_by_tx: dict[tuple[str, str], tuple[str, int]] = {}
        for lg in all_logs:
            topics = lg.get("topics") or []
            if len(topics) < 3:
                continue
            pid = str(topics[1] or "").lower()
            if pid not in pool_to_ca:
                continue
            data_hex = str(lg.get("data") or "").removeprefix("0x")
            if len(data_hex) < 192:
                continue
            try:
                liq_raw = int(data_hex[128:192], 16)
                liq_delta = liq_raw - (1 << 256) if liq_raw >= (1 << 255) else liq_raw
            except ValueError:
                continue
            if liq_delta >= 0:
                continue
            tx_hash = str(lg.get("transactionHash") or "").lower()
            if not tx_hash:
                continue
            sender = "0x" + str(topics[2])[-40:].lower()
            ca, rec = pool_to_ca[pid]
            if tx_hash in (rec.get("lp_alerted_txs") or []):
                continue
            prev = neg_by_tx.get((tx_hash, pid))
            neg_by_tx[(tx_hash, pid)] = (sender, (prev[1] if prev else 0) + abs(liq_delta))

        if not neg_by_tx:
            return []

        events: list[dict[str, Any]] = []
        receipt_cache: dict[str, dict[str, Any] | None] = {}
        for (tx_hash, pid), (sender, abs_delta) in neg_by_tx.items():
            ca, rec = pool_to_ca[pid]
            if tx_hash not in receipt_cache:
                try:
                    receipt_cache[tx_hash] = await self._rpc_call(client, "eth_getTransactionReceipt", [tx_hash])
                except Exception:
                    receipt_cache[tx_hash] = None
            rcpt = receipt_cache.get(tx_hash)
            tx_from = str((rcpt or {}).get("from") or "").lower()
            actor = tx_from if (tx_from.startswith("0x") and len(tx_from) == 42) else sender

            # Суммируем реальный вывод целевого токена из PoolManager в этой транзакции
            pulled_raw = 0
            if isinstance(rcpt, dict):
                for rl in rcpt.get("logs") or []:
                    if not isinstance(rl, dict):
                        continue
                    if str(rl.get("address") or "").lower() != ca:
                        continue
                    rt = rl.get("topics") or []
                    if len(rt) != 3 or str(rt[0]).lower() != ERC20_TRANSFER_TOPIC:
                        continue
                    fr_a = "0x" + str(rt[1])[-40:].lower()
                    to_a = "0x" + str(rt[2])[-40:].lower()
                    if fr_a == V4_POOL_MANAGER_ADDR and to_a not in BURN_AND_ZERO_ADDRS:
                        amt = _parse_hex_uint(rl.get("data"))
                        if amt and amt > 0:
                            pulled_raw += amt

            decimals = await self._get_decimals(client, ca)
            token_amount = pulled_raw / (10 ** decimals) if pulled_raw > 0 else 0.0
            supply_raw = int(rec.get("total_supply_raw") or 0)
            has_supply = supply_raw > 0
            removed_pct = (pulled_raw / supply_raw * 100.0) if (has_supply and pulled_raw > 0) else 0.0

            events.append(
                {
                    "token_address": ca,
                    "pool_id": pid,
                    "tx_hash": tx_hash,
                    "actor": actor,
                    "sender": sender,
                    "abs_liq_delta": abs_delta,
                    "token_amount": token_amount,
                    "removed_pct": round(removed_pct, 2),
                    "has_supply": has_supply,
                    "alert_meta": rec,
                }
            )
        return events
