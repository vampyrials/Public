from __future__ import annotations

"""
Unified Anti-Scam Firewall, Auto-Pilot Setup Circuit Breaker, and Narrative Meta Radar
for HEX // ORACLE v9.
Zero extra pip dependencies; Python 3.11+ compatible.
"""

import asyncio
import logging
import re
import time
from typing import Any

import httpx

logger = logging.getLogger("hex-oracle")

_HONEYPOT_CHAIN_IDS: dict[str, str] = {
    "ethereum": "1",
    "bsc": "56",
    "base": "8453",
}
_EVM_HTTP_RPCS: dict[str, str] = {
    "ethereum": "https://ethereum-rpc.publicnode.com",
    "bsc": "https://bsc-rpc.publicnode.com",
    "base": "https://base-rpc.publicnode.com",
    "xlayer": "https://rpc.xlayer.tech",
    "ink": "https://ink-rpc.publicnode.com",
}
_HONEYPOT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_RPC_SAFETY_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_GT_INFO_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_ZERO_ADDR_HEX = "0x" + ("0" * 40)
_EIP1967_IMPL_SLOT = "0x360894a13ba1a3210667c828492db98dca3e2076cc3735a920a3ca505d382bbc"
_EIP1967_BEACON_SLOT = "0xa3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6cb3582b35133d50"
_EIP1822_IMPL_SLOT = "0xc5f16f0fcc639fa48a6947836d9850f504798523bf8c9a3a87d5876e6f6f8d54"
_EVM_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_LATIN_STEM_RE = re.compile(r"[a-z]{4,}")
_CJK_STEM_RE = re.compile(r"[\u4e00-\u9fff]{2,}")

_META_STOPWORDS: set[str] = {
    "coin", "token", "inu", "pepe", "doge", "sol", "solana", "bsc", "base", "eth",
    "ethereum", "bnb", "meme", "cat", "dog", "moon", "pump", "swap", "dao", "finance",
    "network", "protocol", "official", "new", "baby", "super", "mega", "mini", "king",
    "queen", "trump", "elon", "grok", "agent", "bot", "labs", "chain", "cash", "gold",
    "frog", "bear", "bull", "wolf", "duck", "wif", "bonk", "chad", "ai", "the", "and",
    "for", "with", "from", "this", "that", "your", "real", "true", "best", "top",
    "cash", "money", "rich", "world", "club", "fun", "play", "game", "verse", "meta",
}


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        out = float(val)
        return out if out == out else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return default


def detect_equal_slice_farm(
    holders: list[dict[str, Any]] | None,
    *,
    min_pct: float = 0.35,
    max_holders: int = 20,
) -> tuple[bool, float, int]:
    """
    Pure-Python detector for sybil equal-slice holder farms.
    Flags:
      - >= 4 wallets (>= min_pct) with near-identical shares summing >= 3.5%, OR
      - >= 3 wallets (>= 0.8%) with near-identical shares summing >= 4.5%.
    Returns (is_farm, cluster_sum_pct, cluster_count).
    """
    cands: list[float] = []
    for h in (holders or [])[:max_holders]:
        if not isinstance(h, dict):
            continue
        pct = _safe_float(h.get("pct"), 0.0)
        if pct >= min_pct:
            cands.append(pct)
    if len(cands) < 3:
        return (False, 0.0, 0)
    cands.sort()
    i = 0
    while i < len(cands):
        base = cands[i]
        cluster = [base]
        j = i + 1
        tol = max(0.08 * base, 0.05)
        while j < len(cands) and (cands[j] - base) <= tol:
            cluster.append(cands[j])
            j += 1
        cl_sum = sum(cluster)
        if (len(cluster) >= 4 and cl_sum >= 3.5) or (len(cluster) >= 3 and base >= 0.8 and cl_sum >= 4.5):
            return (True, round(cl_sum, 1), len(cluster))
        i = j
    return (False, 0.0, 0)


async def check_evm_honeypot_is(
    client: httpx.AsyncClient,
    chain: str,
    token_address: str,
    timeout: float = 3.5,
) -> dict[str, Any]:
    """
    Verified free ($0) sell simulation via honeypot.is/v2/IsHoneypot.
    CRITICAL: Four.meme BSC tokens (*7777 / *4444) report summary.risk='high' (riskLevel=51)
    purely for closed_source bytecode even when simulationSuccess=True & sellTax=1%.
    NEVER block on closed_source or summary.risk=='high' alone!
    """
    res: dict[str, Any] = {
        "ok": False,
        "blocked": False,
        "reason": "",
        "holders": 0,
        "buy_tax": 0.0,
        "sell_tax": 0.0,
        "transfer_tax": 0.0,
        "risk_level": 0,
        "is_honeypot": False,
        "simulation_success": False,
    }
    chain_num = _HONEYPOT_CHAIN_IDS.get(str(chain or "").strip().lower())
    ca = str(token_address or "").strip().lower()
    if not chain_num or not _EVM_ADDR_RE.match(ca):
        return res
    cache_k = f"{chain_num}:{ca}"
    hit = _HONEYPOT_CACHE.get(cache_k)
    if hit and (time.monotonic() - hit[0]) <= 90.0:
        return dict(hit[1])
    try:
        r = await client.get(
            "https://api.honeypot.is/v2/IsHoneypot",
            params={"address": ca, "chainID": chain_num},
            headers={"User-Agent": "hex-oracle/1.0", "Accept": "application/json"},
            timeout=timeout,
        )
        if r.status_code != 200:
            return res
        d = r.json()
        if not isinstance(d, dict):
            return res
        summary = d.get("summary") if isinstance(d.get("summary"), dict) else {}
        hp_res = d.get("honeypotResult") if isinstance(d.get("honeypotResult"), dict) else {}
        sim_res = d.get("simulationResult") if isinstance(d.get("simulationResult"), dict) else {}
        ha = d.get("holderAnalysis") if isinstance(d.get("holderAnalysis"), dict) else {}

        sim_ok = bool(d.get("simulationSuccess"))
        is_hp = bool(hp_res.get("isHoneypot"))
        risk_str = str(summary.get("risk") or "").strip().lower()
        risk_lvl = _safe_int(summary.get("riskLevel"), 0)
        buy_tax = round(_safe_float(sim_res.get("buyTax"), 0.0), 2)
        sell_tax = round(_safe_float(sim_res.get("sellTax"), 0.0), 2)
        xfer_tax = round(_safe_float(sim_res.get("transferTax"), 0.0), 2)
        holders = _safe_int(ha.get("holders"), 0)
        failed = _safe_int(ha.get("failed"), 0)
        siphoned = _safe_int(ha.get("siphoned"), 0)
        high_tax_w = _safe_int(ha.get("highTaxWallets"), 0)

        res["ok"] = True
        res["simulation_success"] = sim_ok
        res["is_honeypot"] = is_hp
        res["risk_level"] = risk_lvl
        res["buy_tax"] = buy_tax
        res["sell_tax"] = sell_tax
        res["transfer_tax"] = xfer_tax
        res["holders"] = holders

        if is_hp:
            res["blocked"] = True
            res["reason"] = "Honeypot sim"
        elif not sim_ok:
            res["blocked"] = True
            res["reason"] = "Sell simulation failed"
        elif risk_str == "honeypot" or risk_lvl >= 80:
            res["blocked"] = True
            res["reason"] = f"High honeypot risk ({risk_lvl})"
        elif sell_tax >= 10.0:
            res["blocked"] = True
            res["reason"] = f"Sim sell tax {sell_tax:.0f}%"
        elif buy_tax >= 10.0:
            res["blocked"] = True
            res["reason"] = f"Sim buy tax {buy_tax:.0f}%"
        elif xfer_tax >= 5.0:
            res["blocked"] = True
            res["reason"] = f"Transfer tax {xfer_tax:.0f}%"
        elif siphoned > 0:
            res["blocked"] = True
            res["reason"] = f"Siphoned wallets ({siphoned})"
        elif holders >= 10 and (failed / max(holders, 1)) >= 0.25:
            res["blocked"] = True
            res["reason"] = f"Failed sells {failed}/{holders}"
        elif high_tax_w >= 5:
            res["blocked"] = True
            res["reason"] = f"High-tax wallets ({high_tax_w})"

        if len(_HONEYPOT_CACHE) > 300:
            for old_k in list(_HONEYPOT_CACHE.keys())[:100]:
                _HONEYPOT_CACHE.pop(old_k, None)
        _HONEYPOT_CACHE[cache_k] = (time.monotonic(), dict(res))
    except Exception as exc:
        logger.debug("honeypot.is unavailable for %s (%s): %s", ca[:10], chain, type(exc).__name__)
    return res


async def check_evm_fresh_cabal_rpc(
    client: httpx.AsyncClient,
    chain: str,
    top_people_holders: list[dict[str, Any]] | None,
    timeout: float = 3.0,
) -> dict[str, Any]:
    """
    Single JSON-RPC batch eth_getTransactionCount over up to 8 top human holders (pct >= 1.0%).
    Fail-soft on RPC errors (checked=False).
    Blocks when >= 4 of top-8 have nonce <= 5 AND combined share >= 15.0%.
    """
    res: dict[str, Any] = {
        "checked": False,
        "blocked": False,
        "reason": "",
        "fresh_count": 0,
        "fresh_pct": 0.0,
    }
    rpc_url = _EVM_HTTP_RPCS.get(str(chain or "").strip().lower())
    cands: list[tuple[str, float]] = []
    for h in (top_people_holders or []):
        if not isinstance(h, dict):
            continue
        addr = str(h.get("address") or "").strip().lower()
        pct = _safe_float(h.get("pct"), 0.0)
        if _EVM_ADDR_RE.match(addr) and pct >= 1.0:
            cands.append((addr, pct))
        if len(cands) >= 8:
            break
    if not rpc_url or len(cands) < 4:
        return res
    batch = [
        {"jsonrpc": "2.0", "id": idx + 1, "method": "eth_getTransactionCount", "params": [addr, "latest"]}
        for idx, (addr, _) in enumerate(cands)
    ]
    try:
        r = await client.post(rpc_url, json=batch, timeout=timeout)
        if r.status_code != 200:
            return res
        rows = r.json()
        if not isinstance(rows, list):
            return res
        by_id: dict[int, int] = {}
        for row in rows:
            if not isinstance(row, dict) or row.get("error"):
                continue
            rid = _safe_int(row.get("id"), 0)
            hex_n = row.get("result")
            if isinstance(hex_n, str) and hex_n.startswith("0x"):
                try:
                    by_id[rid] = int(hex_n, 16)
                except ValueError:
                    continue
        if len(by_id) < 4:
            return res
        res["checked"] = True
        fresh_cnt = 0
        fresh_pct = 0.0
        for idx, (_, pct) in enumerate(cands):
            nonce = by_id.get(idx + 1)
            if nonce is not None and nonce <= 5:
                fresh_cnt += 1
                fresh_pct += pct
        res["fresh_count"] = fresh_cnt
        res["fresh_pct"] = round(fresh_pct, 1)
        if fresh_cnt >= 4 and fresh_pct >= 15.0:
            res["blocked"] = True
            res["reason"] = f"Fresh cabal wallets ({fresh_cnt}, {fresh_pct:.1f}%)"
    except Exception as exc:
        logger.debug("EVM fresh cabal RPC error (%s): %s", chain, type(exc).__name__)
    return res


def _min_lp_mc_ratio(mcap_val: float, *, is_l2: bool = False) -> tuple[float, float]:
    """Returns (min_lp_mc_ratio, min_abs_liq_usd) tiered by market cap (AMM x*y=k aware)."""
    mc = _safe_float(mcap_val, 0.0)
    if mc < 150_000.0:
        return (0.10 if is_l2 else 0.12, 15_000.0 if is_l2 else 18_000.0)
    if mc < 500_000.0:
        return (0.05 if is_l2 else 0.07, 15_000.0 if is_l2 else 20_000.0)
    if mc < 2_000_000.0:
        return (0.04, 20_000.0 if is_l2 else 30_000.0)
    return (0.025, 35_000.0 if is_l2 else 65_000.0)


def check_pair_pool_health(
    best_pair: dict[str, Any] | None,
    mcap_val: float,
    liq_usd: float,
    *,
    chain: str = "solana",
) -> tuple[bool, str]:
    """
    Shared pool health & wash-volume check for both Solana and EVM:
    - Tiered LP/MC ratio by market cap (AMM x*y=k aware) with absolute liquidity floor.
    - One-sided pool check when DexScreener quote/base + native price allow clean quote USD estimate.
    - Wash volume check on ALL setups (Solana & EVM).
    """
    mc = _safe_float(mcap_val, 0.0)
    liq = _safe_float(liq_usd, 0.0)
    ch_low_p = str(chain or "").strip().lower()
    is_l2_p = ch_low_p in ("xlayer", "x-layer", "ink")
    if mc > 0.0 and liq > 0.0:
        ratio = liq / mc
        min_ratio, min_abs_liq = _min_lp_mc_ratio(mc, is_l2=is_l2_p)
        if ratio < min_ratio:
            return (False, f"Low LP/MC {ratio * 100.0:.1f}%")
        if mc >= 500_000.0 and liq < min_abs_liq:
            return (False, f"Thin midcap LP (${liq / 1000.0:.0f}K)")

    if not isinstance(best_pair, dict):
        return (True, "")

    # One-sided pool check (only when DexScreener gives clean numeric base/quote + usd + native price)
    liq_obj = best_pair.get("liquidity") if isinstance(best_pair.get("liquidity"), dict) else {}
    q_amt = _safe_float(liq_obj.get("quote"), 0.0)
    b_amt = _safe_float(liq_obj.get("base"), 0.0)
    px_usd = _safe_float(best_pair.get("priceUsd"), 0.0)
    px_nat = _safe_float(best_pair.get("priceNative"), 0.0)
    if liq > 0.0 and q_amt > 0.0 and b_amt > 0.0 and px_usd > 0.0 and px_nat > 0.0:
        q_usd_price = px_usd / px_nat
        q_usd_val = q_amt * q_usd_price
        # Guard against mis-scaled quote tokens by verifying base + quote approx matches listed liq
        b_usd_val = b_amt * px_usd
        tot_est = b_usd_val + q_usd_val
        if 0.5 * liq <= tot_est <= 2.0 * liq and (q_usd_val / max(tot_est, 1.0)) < 0.20:
            return (False, f"One-sided pool ({q_usd_val / max(tot_est, 1.0) * 100.0:.0f}% quote)")

    vol_h1 = _safe_float((best_pair.get("volume") or {}).get("h1"), 0.0)
    tx_h1 = (best_pair.get("txns") or {}).get("h1") or {}
    tot_tx_1h = _safe_int(tx_h1.get("buys"), 0) + _safe_int(tx_h1.get("sells"), 0)
    if tot_tx_1h <= 0:
        tx_m5 = (best_pair.get("txns") or {}).get("m5") or {}
        tot_tx_1h = _safe_int(tx_m5.get("buys"), 0) + _safe_int(tx_m5.get("sells"), 0)
    if liq > 0.0:
        ch_low = str(chain or "").strip().lower()
        min_vol = 80_000.0 if ch_low == "solana" else 100_000.0
        min_avg = 18.0 if ch_low == "solana" else 15.0
        if vol_h1 >= min_vol and tot_tx_1h > 0:
            avg_tx = vol_h1 / max(tot_tx_1h, 1)
            if avg_tx < min_avg and (vol_h1 / liq) > 15.0:
                return (False, f"Wash volume (avg ${avg_tx:.0f}/tx)")

    return (True, "")


def _scan_evm_bytecode_traps(code_hex: str) -> dict[str, bool]:
    """Scans EVM runtime bytecode opcodes & PUSH4 selectors (skipping PUSH1..PUSH32 immediate data)."""
    out = {"has_selfdestruct": False, "has_mint": False, "has_blacklist": False, "has_pause": False}
    raw = str(code_hex or "").strip().lower()
    if raw.startswith("0x"):
        raw = raw[2:]
    if not raw:
        return out
    try:
        from launch_check_pkg.contract_traps import BLACKLIST_SELECTORS, MINT_SELECTORS, PAUSE_SELECTORS
    except Exception:
        return out
    try:
        b = bytes.fromhex(raw)
    except ValueError:
        return out
    i = 0
    n = len(b)
    while i < n:
        op = b[i]
        if op == 0xFF:
            out["has_selfdestruct"] = True
        elif op == 0x63 and i + 4 < n:
            sel = "0x" + b[i + 1 : i + 5].hex()
            if sel in MINT_SELECTORS:
                out["has_mint"] = True
            if sel in BLACKLIST_SELECTORS:
                out["has_blacklist"] = True
            if sel in PAUSE_SELECTORS:
                out["has_pause"] = True
            i += 5
            continue
        if 0x60 <= op <= 0x7F:
            i += 1 + (op - 0x5F)
            continue
        i += 1
    return out


def _extract_eip1167_impl(code_hex: str) -> str:
    """Returns immutable implementation address for EIP-1167 45-byte minimal proxy clones, else ''."""
    s = str(code_hex or "").strip().lower()
    if s.startswith("0x"):
        s = s[2:]
    if len(s) == 90 and s.startswith("363d3d373d3d3d363d73") and s[60:64] == "5af4":
        cand = "0x" + s[20:60]
        if cand != _ZERO_ADDR_HEX and _EVM_ADDR_RE.match(cand):
            return cand
    return ""


async def check_evm_rpc_contract_safety(
    client: httpx.AsyncClient,
    chain: str,
    token_address: str,
    timeout: float = 3.5,
) -> dict[str, Any]:
    """
    Single batched JSON-RPC contract safety probe (eth_getCode, owner(), EIP-1967/1822 slots)
    with EIP-1167 minimal proxy clone resolution (never flags EIP-1167 clones as upgradable proxies).
    """
    res: dict[str, Any] = {
        "ok": False,
        "owner": "",
        "owner_active": False,
        "is_proxy": False,
        "is_eip1167": False,
        "has_selfdestruct": False,
        "has_mint": False,
        "has_blacklist": False,
        "has_pause": False,
        "code_bytes": 0,
    }
    ch_l = str(chain or "").strip().lower()
    rpc_url = _EVM_HTTP_RPCS.get(ch_l)
    ca = str(token_address or "").strip().lower()
    if not rpc_url or not _EVM_ADDR_RE.match(ca):
        return res
    cache_k = f"{ch_l}:{ca}"
    hit = _RPC_SAFETY_CACHE.get(cache_k)
    if hit and (time.monotonic() - hit[0]) <= 90.0:
        return dict(hit[1])

    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "eth_getCode", "params": [ca, "latest"]},
        {"jsonrpc": "2.0", "id": 2, "method": "eth_call", "params": [{"to": ca, "data": "0x8da5cb5b"}, "latest"]},
        {"jsonrpc": "2.0", "id": 3, "method": "eth_getStorageAt", "params": [ca, _EIP1967_IMPL_SLOT, "latest"]},
        {"jsonrpc": "2.0", "id": 4, "method": "eth_getStorageAt", "params": [ca, _EIP1967_BEACON_SLOT, "latest"]},
        {"jsonrpc": "2.0", "id": 5, "method": "eth_getStorageAt", "params": [ca, _EIP1822_IMPL_SLOT, "latest"]},
    ]
    try:
        r = await client.post(rpc_url, json=batch, timeout=timeout)
        if r.status_code != 200:
            return res
        rows = r.json()
        if not isinstance(rows, list):
            return res
        by_id: dict[int, Any] = {}
        for row in rows:
            if isinstance(row, dict) and not row.get("error"):
                by_id[_safe_int(row.get("id"), 0)] = row.get("result")
        code_hex = str(by_id.get(1) or "").strip().lower()
        if not code_hex.startswith("0x"):
            return res
        code_bytes = max(0, (len(code_hex) - 2) // 2)
        if code_bytes == 0:
            return res

        res["ok"] = True
        res["code_bytes"] = code_bytes

        own_raw = str(by_id.get(2) or "").strip().lower()
        if own_raw.startswith("0x") and len(own_raw) >= 42:
            own_addr = "0x" + own_raw[-40:]
            if _EVM_ADDR_RE.match(own_addr):
                res["owner"] = own_addr
                res["owner_active"] = own_addr not in (
                    _ZERO_ADDR_HEX,
                    "0x000000000000000000000000000000000000dead",
                )

        # Upgradable proxy slots (EIP-1967 impl/beacon & EIP-1822)
        for sid in (3, 4, 5):
            slot_val = str(by_id.get(sid) or "").strip().lower()
            if slot_val.startswith("0x") and len(slot_val) >= 42:
                addr_s = "0x" + slot_val[-40:]
                if addr_s != _ZERO_ADDR_HEX:
                    res["is_proxy"] = True
                    break

        # EIP-1167 minimal proxy clone: immutable impl -> scan impl bytecode, do NOT mark upgradable proxy
        scan_code = code_hex
        eip1167_impl = _extract_eip1167_impl(code_hex)
        if eip1167_impl:
            res["is_eip1167"] = True
            ri = await client.post(
                rpc_url,
                json={"jsonrpc": "2.0", "id": 1, "method": "eth_getCode", "params": [eip1167_impl, "latest"]},
                timeout=timeout,
            )
            if ri.status_code == 200:
                impl_code = str((ri.json() or {}).get("result") or "").strip().lower()
                if impl_code.startswith("0x") and len(impl_code) > 2:
                    scan_code = impl_code

        traps = _scan_evm_bytecode_traps(scan_code)
        res.update(traps)

        if len(_RPC_SAFETY_CACHE) > 300:
            for old_k in list(_RPC_SAFETY_CACHE.keys())[:100]:
                _RPC_SAFETY_CACHE.pop(old_k, None)
        _RPC_SAFETY_CACHE[cache_k] = (time.monotonic(), dict(res))
    except Exception as exc:
        logger.debug("RPC contract safety error (%s %s): %s", ch_l, ca[:10], type(exc).__name__)
    return res


async def fetch_geckoterminal_token_info(
    client: httpx.AsyncClient,
    chain: str,
    token_address: str,
    timeout: float = 3.5,
) -> dict[str, Any]:
    """Fetches GeckoTerminal /tokens/{ca}/info (gt_score, holders count, top_10%, socials) with 120s cache."""
    from web_intel import GECKO_NETWORK_SLUGS

    res: dict[str, Any] = {
        "ok": False,
        "gt_score": 0.0,
        "holder_count": 0,
        "top10_pct": 0.0,
        "twitter_handle": "",
        "websites": [],
    }
    ch_l = str(chain or "").strip().lower()
    gt_slug = GECKO_NETWORK_SLUGS.get(ch_l)
    ca = str(token_address or "").strip().lower()
    if not gt_slug or not _EVM_ADDR_RE.match(ca):
        return res
    cache_k = f"{gt_slug}:{ca}"
    hit = _GT_INFO_CACHE.get(cache_k)
    if hit and (time.monotonic() - hit[0]) <= 120.0:
        return dict(hit[1])
    try:
        from web_intel import gt_rate_limit_wait

        await gt_rate_limit_wait(1.6)
        r = await client.get(
            f"https://api.geckoterminal.com/api/v2/networks/{gt_slug}/tokens/{ca}/info",
            headers={"Accept": "application/json", "User-Agent": "hex-oracle/13.7"},
            timeout=timeout,
        )
        if r.status_code != 200:
            return res
        attrs = ((r.json() or {}).get("data") or {}).get("attributes") or {}
        if not isinstance(attrs, dict):
            return res
        h_obj = attrs.get("holders") if isinstance(attrs.get("holders"), dict) else {}
        dist = h_obj.get("distribution_percentage") if isinstance(h_obj.get("distribution_percentage"), dict) else {}
        res["ok"] = True
        res["gt_score"] = round(_safe_float(attrs.get("gt_score"), 0.0), 1)
        res["holder_count"] = _safe_int(h_obj.get("count"), 0)
        res["top10_pct"] = round(_safe_float(dist.get("top_10"), 0.0), 1)
        res["twitter_handle"] = str(attrs.get("twitter_handle") or "").strip().lstrip("@")
        raw_webs = attrs.get("websites")
        if isinstance(raw_webs, list):
            res["websites"] = [str(w).strip() for w in raw_webs if isinstance(w, str) and w.strip()]
        if len(_GT_INFO_CACHE) > 300:
            for old_k in list(_GT_INFO_CACHE.keys())[:100]:
                _GT_INFO_CACHE.pop(old_k, None)
        _GT_INFO_CACHE[cache_k] = (time.monotonic(), dict(res))
    except Exception as exc:
        logger.debug("GT token info error (%s %s): %s", gt_slug, ca[:10], type(exc).__name__)
    return res


def check_pair_live_sellability(
    best_pair: dict[str, Any] | None,
    mcap_val: float,
) -> tuple[bool, str]:
    """
    Live sellability guard for chains unsupported by Honeypot.is (X Layer, Ink).
    Checks real observed buys/sells on-chain to catch zero-sell / blocked-sell honeypots.
    """
    if not isinstance(best_pair, dict):
        return (False, "Unproven sellability (no pair)")
    tx_d = best_pair.get("txns") if isinstance(best_pair.get("txns"), dict) else {}
    t1 = tx_d.get("h1") if isinstance(tx_d.get("h1"), dict) else {}
    t6 = tx_d.get("h6") if isinstance(tx_d.get("h6"), dict) else {}
    b1 = _safe_int(t1.get("buys"), 0)
    s1 = _safe_int(t1.get("sells"), 0)
    s6 = _safe_int(t6.get("sells"), 0)
    if b1 >= 8 and s1 == 0:
        return (False, "Zero sells (honeypot suspect)")
    if b1 >= 20 and (s1 / max(1, b1 + s1)) < 0.05:
        return (False, "Blocked sells (<5% ratio)")
    if s1 < 2 and s6 < 3 and _safe_float(mcap_val, 0.0) < 2_000_000.0:
        return (False, "Unproven sellability (<3 sells)")
    return (True, "")


async def evaluate_evm_firewall(
    client: httpx.AsyncClient,
    chain: str,
    ca: str,
    best_pair: dict[str, Any] | None,
    age_min: float | None,
    *,
    alpha_hunter: Any = None,
    mcap_val: float = 0.0,
    liq_usd: float = 0.0,
) -> tuple[bool, str, dict[str, Any]]:
    """
    Strict fail-closed EVM security firewall:
    - base/bsc/ethereum: GoPlus (strict traps <$5M & <7d) + Honeypot.is sell sim + Rugger Dev
      + Top-20 + Equal-Slice Farm + Pool Health / Wash Volume + Fresh Cabal RPC batch.
    - xlayer: GoPlus (196) + GeckoTerminal /info (holders, top10, gt_score) + RPC bytecode safety
      + live sellability + Pool Health.
    - ink: RPC bytecode safety (EIP-1167 clone aware) + GeckoTerminal /info + live sellability
      + Pool Health.
    """
    from fomo_tracker import check_evm_multichain_security

    ch_l = str(chain or "").strip().lower()
    if ch_l == "x-layer":
        ch_l = "xlayer"
    mc = _safe_float(mcap_val, 0.0)
    liq = _safe_float(liq_usd, 0.0)
    strict_traps = bool(mc < 5_000_000.0 and (age_min is None or float(age_min) < 10080.0))

    if ch_l == "xlayer":
        gp_sec, gt_info, rpc_sec = await asyncio.gather(
            check_evm_multichain_security(client, "xlayer", ca, strict_traps=strict_traps),
            fetch_geckoterminal_token_info(client, "xlayer", ca),
            check_evm_rpc_contract_safety(client, "xlayer", ca),
        )
        merged = dict(gp_sec or {})
        merged["gt_info"] = dict(gt_info or {})
        merged["rpc_safety"] = dict(rpc_sec or {})
        used_gt_t10 = False
        if not merged.get("ok"):
            return (False, "GoPlus unavailable", merged)
        if merged.get("blocked"):
            return (False, str(merged.get("reason") or "GoPlus blocked"), merged)
        if (rpc_sec or {}).get("has_selfdestruct"):
            return (False, "Selfdestruct bytecode", merged)
        creator_addr = str(merged.get("creator_address") or "").strip().lower()
        if alpha_hunter is not None and creator_addr and hasattr(alpha_hunter, "get_rugger_dev"):
            if alpha_hunter.get_rugger_dev(creator_addr, min_rugs=1) is not None:
                return (False, "Serial rugger dev", merged)

        gt_hld = _safe_int((gt_info or {}).get("holder_count"), 0)
        gt_t10 = _safe_float((gt_info or {}).get("top10_pct"), 0.0)
        gt_score = _safe_float((gt_info or {}).get("gt_score"), 0.0)
        if _safe_int(merged.get("holder_count"), 0) <= 0 and gt_hld > 0:
            merged["holder_count"] = gt_hld
        if _safe_float(merged.get("top10_pct"), 0.0) <= 0.0 and gt_t10 > 0.0:
            merged["top10_pct"] = gt_t10
            used_gt_t10 = True
        eff_hld = _safe_int(merged.get("holder_count"), 0)
        eff_t10 = _safe_float(merged.get("top10_pct"), 0.0)
        merged["effective_holders"] = eff_hld

        max_xl_t10 = 60.0 if used_gt_t10 else 40.0
        if mc < 5_000_000.0 and eff_t10 >= max_xl_t10:
            return (False, f"Top-10 {eff_t10:.0f}%", merged)
        if mc < 500_000.0 and 0 < eff_hld < 45:
            return (False, f"Low holders ({eff_hld})", merged)
        if mc < 500_000.0 and 0.0 < gt_score < 25.0:
            return (False, f"Low GT score ({gt_score:.0f})", merged)

        sell_ok, sell_reason = check_pair_live_sellability(best_pair, mc)
        if not sell_ok:
            return (False, sell_reason, merged)
        pool_ok, pool_reason = check_pair_pool_health(best_pair, mc, liq, chain="xlayer")
        if not pool_ok:
            return (False, pool_reason, merged)

        sec_bits: list[str] = []
        if eff_t10 > 0.0:
            sec_bits.append(f"Top10 {eff_t10:.0f}%")
        if eff_hld > 0:
            h_lbl = f"{eff_hld / 1000.0:.1f}K" if eff_hld >= 1000 else str(eff_hld)
            sec_bits.append(f"{h_lbl} hld")
        if not sec_bits and gt_score > 0.0:
            sec_bits.append(f"GT {gt_score:.0f}")
        base_sec = str(merged.get("sec_text") or "").strip()
        if sec_bits:
            merged["sec_text"] = f"{base_sec} · {' · '.join(sec_bits)}" if base_sec else " · ".join(sec_bits)
        return (True, "", merged)

    if ch_l == "ink":
        rpc_sec, gt_info = await asyncio.gather(
            check_evm_rpc_contract_safety(client, "ink", ca),
            fetch_geckoterminal_token_info(client, "ink", ca),
        )
        merged = {
            "ok": bool((rpc_sec or {}).get("ok")),
            "blocked": False,
            "reason": "",
            "creator_address": "",
            "top10_pct": _safe_float((gt_info or {}).get("top10_pct"), 0.0),
            "dev_pct": 0.0,
            "holder_count": _safe_int((gt_info or {}).get("holder_count"), 0),
            "effective_holders": _safe_int((gt_info or {}).get("holder_count"), 0),
            "rpc_safety": dict(rpc_sec or {}),
            "gt_info": dict(gt_info or {}),
            "sec_text": "",
        }
        if not merged["ok"]:
            return (False, "RPC contract check unavailable", merged)
        if rpc_sec.get("has_selfdestruct"):
            merged["blocked"] = True
            return (False, "Selfdestruct bytecode", merged)
        if strict_traps and rpc_sec.get("owner_active"):
            bad_traps: list[str] = []
            if rpc_sec.get("is_proxy"):
                bad_traps.append("Upgradable proxy")
            if rpc_sec.get("has_mint"):
                bad_traps.append("Active mint")
            if rpc_sec.get("has_blacklist"):
                bad_traps.append("Active blacklist")
            if rpc_sec.get("has_pause"):
                bad_traps.append("Active pause")
            if bad_traps:
                merged["blocked"] = True
                return (False, bad_traps[0], merged)

        gt_t10 = _safe_float((gt_info or {}).get("top10_pct"), 0.0)
        gt_hld = _safe_int((gt_info or {}).get("holder_count"), 0)
        gt_score = _safe_float((gt_info or {}).get("gt_score"), 0.0)
        # GT distribution_percentage.top_10 often includes AMM LP pools & burn addresses
        if mc < 5_000_000.0 and gt_t10 >= 60.0:
            return (False, f"Top-10 {gt_t10:.0f}%", merged)
        if mc < 500_000.0 and 0 < gt_hld < 45:
            return (False, f"Low holders ({gt_hld})", merged)
        if mc < 500_000.0 and 0.0 < gt_score < 25.0:
            return (False, f"Low GT score ({gt_score:.0f})", merged)

        sell_ok, sell_reason = check_pair_live_sellability(best_pair, mc)
        if not sell_ok:
            return (False, sell_reason, merged)
        pool_ok, pool_reason = check_pair_pool_health(best_pair, mc, liq, chain="ink")
        if not pool_ok:
            return (False, pool_reason, merged)

        ink_bits = ["RPC Clean"]
        if not rpc_sec.get("owner_active"):
            ink_bits.append("Renounced")
        elif gt_score > 0.0:
            ink_bits.append(f"GT {gt_score:.0f}")
        if gt_t10 > 0.0:
            ink_bits.append(f"Top10 {gt_t10:.0f}%")
        if rpc_sec.get("owner_active"):
            ink_bits.append("⚠️ Active Owner")
        merged["sec_text"] = " · ".join(ink_bits)
        return (True, "", merged)

    gp_sec, hp_sec = await asyncio.gather(
        check_evm_multichain_security(client, ch_l, ca, strict_traps=strict_traps),
        check_evm_honeypot_is(client, ch_l, ca),
    )
    merged = dict(gp_sec or {})
    merged["honeypot_is"] = dict(hp_sec or {})
    hp_holders = _safe_int((hp_sec or {}).get("holders"), 0)
    gp_holders = _safe_int(merged.get("holder_count"), 0)
    eff_holders = max(gp_holders, hp_holders)
    merged["effective_holders"] = eff_holders

    # Strict fail-closed API checks (allow live-sellable GoPlus-clean pass if Honeypot.is times out on >=$500K)
    if not merged.get("ok"):
        return (False, "GoPlus unavailable", merged)
    if not (hp_sec or {}).get("ok") and mc < 500_000.0:
        return (False, "Honeypot sim unavailable", merged)
    if not (hp_sec or {}).get("ok") and mc >= 500_000.0:
        sell_ok_fb, sell_r_fb = check_pair_live_sellability(best_pair, mc)
        if not sell_ok_fb:
            return (False, f"Honeypot sim unavailable ({sell_r_fb})", merged)

    if merged.get("blocked"):
        return (False, str(merged.get("reason") or "GoPlus blocked"), merged)
    if (hp_sec or {}).get("blocked"):
        return (False, str((hp_sec or {}).get("reason") or "Honeypot sim blocked"), merged)

    creator_addr = str(merged.get("creator_address") or "").strip().lower()
    if alpha_hunter is not None and creator_addr and hasattr(alpha_hunter, "get_rugger_dev"):
        if alpha_hunter.get_rugger_dev(creator_addr, min_rugs=1) is not None:
            return (False, "Serial rugger dev", merged)

    top20_pct = _safe_float(merged.get("top20_pct"), 0.0)
    if mc < 5_000_000.0 and top20_pct >= 48.0:
        return (False, f"Top-20 {top20_pct:.0f}%", merged)
    if mc < 500_000.0 and 0 < eff_holders < 80:
        return (False, f"Low holders ({eff_holders})", merged)

    top_people = merged.get("top_people_holders") or []
    is_farm, farm_sum, farm_n = detect_equal_slice_farm(top_people, min_pct=0.35, max_holders=20)
    if is_farm:
        return (False, f"Equal-slice farm ({farm_n}w, {farm_sum:.1f}%)", merged)

    pool_ok, pool_reason = check_pair_pool_health(best_pair, mc, liq, chain=chain)
    if not pool_ok:
        return (False, pool_reason, merged)

    if mc < 1_000_000.0 and top_people:
        cabal = await check_evm_fresh_cabal_rpc(client, chain, top_people)
        merged["fresh_cabal"] = cabal
        if cabal.get("blocked"):
            return (False, str(cabal.get("reason") or "Fresh cabal wallets"), merged)

    return (True, "", merged)


def evaluate_solana_firewall(
    snap: dict[str, Any] | None,
    bundle: dict[str, Any] | None,
    best_pair: dict[str, Any] | None,
    mcap_val: float,
    liq_usd: float,
    *,
    alpha_hunter: Any = None,
    helius_api_key: str = "",
    max_top10_pct: float = 24.0,
    max_top1_pct: float = 6.0,
    max_bundle_pct: float = 12.0,
) -> tuple[bool, str]:
    """
    Pure fail-closed Solana security firewall covering snapshot, Top-20, split-farms,
    total_holders, creator_tokens, graph_insiders, bundle check up to $2M MC, and pool health.
    """
    mc = _safe_float(mcap_val, 0.0)
    liq = _safe_float(liq_usd, 0.0)
    if not isinstance(snap, dict) or not snap.get("ok"):
        return (False, "Snapshot unavailable")

    lp_l = snap.get("lp_locked_pct")
    if snap.get("rugged"):
        return (False, "RugCheck: RUGGED")
    if snap.get("danger_risks"):
        return (False, f"Danger risk: {str((snap.get('danger_risks') or ['?'])[0])}")
    if snap.get("mint_active"):
        return (False, "Mint enabled")
    if snap.get("freeze_active"):
        return (False, "Freeze enabled")
    if snap.get("has_toxic_ext"):
        return (False, f"Toxic ext: {snap.get('toxic_reason') or 'Token-2022'}")
    if lp_l is None and mc < 150_000.0:
        return (False, "LP lock unknown")
    if lp_l is not None and _safe_float(lp_l, 0.0) < 80.0:
        return (False, f"LP lock {_safe_float(lp_l, 0.0):.0f}%")

    creator_s = str(snap.get("creator") or "").strip()
    if alpha_hunter is not None and creator_s and hasattr(alpha_hunter, "get_rugger_dev"):
        if alpha_hunter.get_rugger_dev(creator_s, min_rugs=1) is not None:
            return (False, "Serial rugger dev")

    creator_pct = _safe_float(snap.get("creator_pct"), 0.0)
    top1_pct = _safe_float(snap.get("top1_pct"), 0.0)
    top10_pct = _safe_float(snap.get("people_top10_pct"), 0.0)
    top20_pct = _safe_float(snap.get("people_top20_pct"), 0.0)
    ins_net_pct = _safe_float(snap.get("insider_networks_pct"), 0.0)
    tot_holders = _safe_int(snap.get("total_holders"), 0)
    creator_tokens_cnt = _safe_int(snap.get("creator_tokens_cnt"), 0)
    graph_ins = _safe_int(snap.get("graph_insiders_detected"), 0)

    if creator_pct > 5.0:
        return (False, f"Dev holds {creator_pct:.1f}%")
    if top1_pct > max_top1_pct:
        return (False, f"Top-1 {top1_pct:.1f}%")
    if top10_pct > max_top10_pct:
        return (False, f"Top-10 {top10_pct:.1f}%")
    if top20_pct > 44.0:
        return (False, f"Top-20 {top20_pct:.1f}%")
    if ins_net_pct >= 15.0:
        return (False, f"Insider networks {ins_net_pct:.1f}%")
    if mc < 500_000.0 and 0 < tot_holders < 80:
        return (False, f"Low holders ({tot_holders})")
    if creator_tokens_cnt >= 4 and (tot_holders < 1000 or mc < 500_000.0):
        return (False, f"Serial creator ({creator_tokens_cnt} tokens)")
    if graph_ins >= 8 and (
        tot_holders <= 0
        or (tot_holders < 500 and (graph_ins / max(tot_holders, 1)) >= 0.10)
        or (graph_ins / max(tot_holders, 1)) >= 0.20
    ):
        return (False, f"Graph insiders ({graph_ins})")

    # Bundle check (fail-closed up to $2M MC when Helius key is configured)
    b_obj = bundle if isinstance(bundle, dict) else {}
    if helius_api_key and mc < 2_000_000.0 and not b_obj.get("checked"):
        return (False, "Bundle check unavailable")
    b_pct = _safe_float(b_obj.get("pct"), 0.0)
    f_pct = _safe_float(b_obj.get("fresh_pct"), 0.0)
    ei_pct = _safe_float(b_obj.get("early_insiders_pct"), 0.0)
    same_slot = _safe_int(b_obj.get("same_slot_buyers"), 0)
    if b_pct >= max_bundle_pct:
        return (False, f"Bundle {b_pct:.1f}%")
    if f_pct >= 20.0:
        return (False, f"Fresh wallets {f_pct:.1f}%")
    if ei_pct >= 25.0:
        return (False, f"Early insiders {ei_pct:.1f}%")
    if same_slot >= 5:
        return (False, f"Same-slot buyers ({same_slot})")

    pool_ok, pool_reason = check_pair_pool_health(best_pair, mc, liq, chain="solana")
    if not pool_ok:
        return (False, pool_reason)

    return (True, "")


def check_entry_volume_quality(
    best_pair: dict[str, Any] | None,
    mcap_val: float,
    liq_usd: float,
    *,
    age_min: float | None = None,
    min_buys_pct: float = 46.0,
    pairs: list[dict[str, Any]] | None = None,
    whale_count: int = 1,
    chain: str = "",
) -> tuple[bool, str]:
    """
    Shared entry volume & buy-pressure filter (kept separate from evaluate_*_firewall so legacy
    security-only mocks stay isolated). Aggregates volume/txns across live pools when `pairs`
    is supplied, caps liquidity-scaled floors for multi-whale combos, and rejects dead or
    sell-dominated tokens before alerts.
    """
    _ = mcap_val
    if not isinstance(best_pair, dict):
        return (True, "")

    agg_pairs: list[dict[str, Any]] = [best_pair]
    if isinstance(pairs, list) and pairs:
        bp_chain = str(best_pair.get("chainId") or "").strip().lower()
        bp_ca = str((best_pair.get("baseToken") or {}).get("address") or "").strip().lower()
        seen_pa: set[str] = set()
        bp_pa = str(best_pair.get("pairAddress") or "").strip().lower()
        if bp_pa:
            seen_pa.add(bp_pa)
        for p in pairs:
            if not isinstance(p, dict) or p is best_pair:
                continue
            p_pa = str(p.get("pairAddress") or "").strip().lower()
            if p_pa:
                if p_pa in seen_pa:
                    continue
            if bp_chain and str(p.get("chainId") or "").strip().lower() != bp_chain:
                continue
            if bp_ca and str((p.get("baseToken") or {}).get("address") or "").strip().lower() != bp_ca:
                continue
            p_liq = _safe_float((p.get("liquidity") or {}).get("usd"), 0.0)
            if p_liq < 500.0:
                continue
            if p_pa:
                seen_pa.add(p_pa)
            agg_pairs.append(p)

    has_any_vol_or_tx = any(
        isinstance(p.get("volume"), dict) or isinstance(p.get("txns"), dict)
        for p in agg_pairs
    )
    if not has_any_vol_or_tx:
        return (True, "")

    vol_m5 = 0.0
    vol_h1 = 0.0
    tx5_b = 0
    tx5_s = 0
    tx1_b = 0
    tx1_s = 0
    for p in agg_pairs:
        vol_d = p.get("volume") if isinstance(p.get("volume"), dict) else {}
        tx_d = p.get("txns") if isinstance(p.get("txns"), dict) else {}
        vol_m5 += _safe_float(vol_d.get("m5"), 0.0)
        vol_h1 += _safe_float(vol_d.get("h1"), 0.0)
        tx5 = tx_d.get("m5") if isinstance(tx_d.get("m5"), dict) else {}
        tx1 = tx_d.get("h1") if isinstance(tx_d.get("h1"), dict) else {}
        tx5_b += _safe_int(tx5.get("buys"), 0)
        tx5_s += _safe_int(tx5.get("sells"), 0)
        tx1_b += _safe_int(tx1.get("buys"), 0)
        tx1_s += _safe_int(tx1.get("sells"), 0)

    liq = _safe_float(liq_usd, 0.0)
    ch_v = str(chain or (best_pair.get("chainId") or "")).strip().lower()
    is_l2_v = ch_v in ("xlayer", "x-layer", "ink")
    is_evm_core_v = ch_v in ("base", "bsc", "ethereum", "eth")
    is_fresh = age_min is not None and float(age_min) < 30.0
    wc = max(int(whale_count or 1), 1)
    if is_l2_v:
        if wc >= 2:
            min_v1 = min(6_000.0, max(2_000.0, liq * 0.08))
            min_v5 = min(2_000.0, max(800.0, liq * 0.04))
            min_tx1, min_tx5 = 4, 2
        else:
            min_v1 = min(8_000.0, max(3_000.0, liq * 0.12))
            min_v5 = min(3_000.0, max(1_000.0, liq * 0.05))
            min_tx1, min_tx5 = 6, 3
    elif is_evm_core_v:
        if wc >= 3:
            min_v1 = min(8_000.0, max(3_500.0, liq * 0.08))
            min_v5 = min(3_000.0, max(1_500.0, liq * 0.05))
            min_tx1, min_tx5 = 5, 3
        elif wc == 2:
            min_v1 = min(10_000.0, max(4_500.0, liq * 0.12))
            min_v5 = min(4_000.0, max(2_000.0, liq * 0.07))
            min_tx1, min_tx5 = 6, 3
        else:
            min_v1 = min(12_000.0, max(6_000.0, liq * 0.15))
            min_v5 = min(4_500.0, max(2_000.0, liq * 0.08))
            min_tx1, min_tx5 = 8, 4
    elif wc >= 3:
        min_v1 = min(8_000.0, max(4_000.0, liq * 0.09))
        min_v5 = min(3_500.0, max(1_500.0, liq * 0.05))
        min_tx1, min_tx5 = 6, 3
    elif wc == 2:
        min_v1 = min(10_000.0, max(5_000.0, liq * 0.12))
        min_v5 = min(4_500.0, max(2_000.0, liq * 0.08))
        min_tx1, min_tx5 = 8, 4
    else:
        min_v1 = max(15_000.0, min(30_000.0, liq * 0.22))
        min_v5 = max(4_000.0, min(8_000.0, liq * 0.10))
        min_tx1, min_tx5 = 18, 6

    tot_5 = tx5_b + tx5_s
    tot_1 = tx1_b + tx1_s
    if is_fresh:
        if vol_m5 < min_v5 and vol_h1 < min_v1:
            return (False, f"Low vol (5m ${vol_m5 / 1000:.0f}K / 1h ${vol_h1 / 1000:.0f}K)")
        if tot_5 < min_tx5 and tot_1 < min_tx1:
            return (False, f"Thin txns (5m {tot_5} / 1h {tot_1})")
    elif vol_m5 >= min_v5 and tot_5 >= min_tx5:
        pass
    else:
        if vol_h1 < min_v1:
            return (False, f"Low 1h vol (${vol_h1 / 1000:.0f}K)")
        if tot_1 < min_tx1:
            return (False, f"Thin 1h txns ({tot_1})")

    if tot_5 >= 8:
        tot_p, b_p = tot_5, tx5_b
    else:
        tot_p, b_p = tot_1, tx1_b
    if tot_p >= 8:
        b_pct = (b_p / tot_p) * 100.0
        if b_pct < min_buys_pct:
            return (False, f"Weak buys {b_pct:.0f}%")
    return (True, "")


def evaluate_jupiter_volume_candidate(tok: dict[str, Any]) -> dict[str, Any] | None:
    """Filters a Jupiter Tokens API v2 item for explosive, buy-dominated organic Solana breakouts."""
    if not isinstance(tok, dict):
        return None
    ca = str(tok.get("id") or "").strip()
    sym = str(tok.get("symbol") or "").strip().lstrip("$")
    if not ca or ca.startswith("0x") or not sym:
        return None
    mc = _safe_float(tok.get("mcap") or tok.get("fdv"), 0.0)
    liq = _safe_float(tok.get("liquidity"), 0.0)
    holders = _safe_int(tok.get("holderCount"), 0)
    org_score = _safe_float(tok.get("organicScore"), 0.0)
    min_r_sol, _ = _min_lp_mc_ratio(mc, is_l2=False)
    if not (45_000.0 <= mc <= 5_000_000.0) or liq < 20_000.0 or (liq / mc) < min_r_sol:
        return None
    if holders < 100 or org_score < 52.0:
        return None
    audit = tok.get("audit") if isinstance(tok.get("audit"), dict) else {}
    if audit.get("mintAuthorityDisabled") is False or audit.get("freezeAuthorityDisabled") is False:
        return None
    if _safe_float(audit.get("devBalancePercentage"), 0.0) > 5.0:
        return None
    if _safe_float(audit.get("topHoldersPercentage"), 0.0) > 38.0:
        return None
    s5 = tok.get("stats5m") if isinstance(tok.get("stats5m"), dict) else {}
    s1 = tok.get("stats1h") if isinstance(tok.get("stats1h"), dict) else {}
    s6 = tok.get("stats6h") if isinstance(tok.get("stats6h"), dict) else {}
    s24 = tok.get("stats24h") if isinstance(tok.get("stats24h"), dict) else {}
    bv5 = _safe_float(s5.get("buyVolume"), 0.0)
    sv5 = _safe_float(s5.get("sellVolume"), 0.0)
    bv1 = _safe_float(s1.get("buyVolume"), 0.0)
    sv1 = _safe_float(s1.get("sellVolume"), 0.0)
    v5 = bv5 + sv5
    v1 = bv1 + sv1
    ob5 = _safe_int(s5.get("numOrganicBuyers"), 0)
    tr5 = _safe_int(s5.get("numTraders"), 0)
    nb5 = _safe_int(s5.get("numBuys"), 0)
    ns5 = _safe_int(s5.get("numSells"), 0)
    if ob5 < 6 and not (tr5 >= 18 and nb5 >= 14):
        return None
    v5_min = max(10_000.0, min(45_000.0, liq * 0.18))
    v1_min = max(45_000.0, min(220_000.0, liq * 0.85))
    if v5 < v5_min or v1 < v1_min:
        return None
    accel = (v5 * 12.0) / max(v1, 1.0)
    b5_pct = (bv5 / v5) * 100.0 if v5 > 0.0 else 0.0
    net_buy_5m = bv5 - sv5
    if b5_pct < 55.0 or net_buy_5m < max(2_000.0, v5 * 0.10):
        return None
    if (nb5 + ns5) >= 10 and (nb5 / (nb5 + ns5) * 100.0) < 52.0:
        return None
    pc5 = _safe_float(s5.get("priceChange"), 0.0)
    pc1 = _safe_float(s1.get("priceChange"), 0.0)
    is_accel_brk = (accel >= 1.50 and 3.5 <= pc5 <= 75.0 and 10.0 <= pc1 <= 260.0)
    is_sustained_brk = (
        v1 >= max(100_000.0, liq * 1.50)
        and v5 >= max(14_000.0, min(55_000.0, liq * 0.24))
        and accel >= 1.15
        and 3.0 <= pc5 <= 75.0
        and 12.0 <= pc1 <= 260.0
    )
    if not (is_accel_brk or is_sustained_brk):
        return None
    v6 = _safe_float(s6.get("buyVolume"), 0.0) + _safe_float(s6.get("sellVolume"), 0.0)
    v24 = _safe_float(s24.get("buyVolume"), 0.0) + _safe_float(s24.get("sellVolume"), 0.0)
    pc24 = _safe_float(s24.get("priceChange"), 0.0)
    if v6 > 0.0 and v1 < (v6 / 6.0) * 0.90 and accel < 2.5:
        return None
    if pc24 >= 500.0 and v24 > 0.0 and v1 < (v24 / 24.0) * 1.10 and accel < 2.5:
        return None
    return {
        "chain": "solana",
        "ca": ca,
        "symbol": sym[:18],
        "mcap": mc,
        "liq": liq,
        "vol_5m": v5,
        "vol_1h": v1,
        "net_buy_5m": round(net_buy_5m, 1),
        "accel": round(accel, 2),
        "buy_pct": round(b5_pct, 1),
        "organic_score": round(org_score, 1),
        "organic_buyers_5m": ob5,
        "holders": holders,
        "pc_5m": pc5,
        "pc_1h": pc1,
    }


def evaluate_evm_volume_candidate(
    chain: str,
    ca: str,
    best_pair: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Filters a DexScreener/GeckoTerminal EVM pair for explosive, buy-dominated organic breakout runners."""
    from formatting_ui import is_sane_mcap_for_liq

    ch_l = str(chain or "").strip().lower()
    if ch_l == "x-layer":
        ch_l = "xlayer"
    ca_l = str(ca or "").strip().lower()
    if ch_l not in ("base", "bsc", "ethereum", "xlayer", "ink") or not ca_l.startswith("0x") or not isinstance(best_pair, dict):
        return None
    is_l2 = ch_l in ("xlayer", "ink")
    mc = _safe_float(best_pair.get("marketCap") or best_pair.get("fdv"), 0.0)
    liq = _safe_float((best_pair.get("liquidity") or {}).get("usd"), 0.0)
    min_r_ev, _ = _min_lp_mc_ratio(mc, is_l2=is_l2)
    if is_l2:
        if not (35_000.0 <= mc <= 8_000_000.0) or liq < 15_000.0 or (liq / mc) < min_r_ev:
            return None
    else:
        if not (45_000.0 <= mc <= 5_000_000.0) or liq < 18_000.0 or (liq / mc) < min_r_ev:
            return None
    if not is_sane_mcap_for_liq(mc, liq):
        return None
    vol_d = best_pair.get("volume") if isinstance(best_pair.get("volume"), dict) else {}
    v5 = _safe_float(vol_d.get("m5"), 0.0)
    v1 = _safe_float(vol_d.get("h1"), 0.0)
    v6 = _safe_float(vol_d.get("h6"), 0.0)
    v24 = _safe_float(vol_d.get("h24"), 0.0)
    if is_l2:
        v5_min = max(1_500.0, min(15_000.0, liq * 0.06))
        v1_min = max(8_000.0, min(60_000.0, liq * 0.30))
    else:
        v5_min = max(8_000.0, min(40_000.0, liq * 0.15))
        v1_min = max(35_000.0, min(200_000.0, liq * 0.70))
    if v5 < v5_min or v1 < v1_min:
        return None
    accel = (v5 * 12.0) / max(v1, 1.0)
    tx_d = best_pair.get("txns") if isinstance(best_pair.get("txns"), dict) else {}
    tx5 = tx_d.get("m5") if isinstance(tx_d.get("m5"), dict) else {}
    tx1 = tx_d.get("h1") if isinstance(tx_d.get("h1"), dict) else {}
    b5 = _safe_int(tx5.get("buys"), 0)
    s5 = _safe_int(tx5.get("sells"), 0)
    b1 = _safe_int(tx1.get("buys"), 0)
    s1 = _safe_int(tx1.get("sells"), 0)
    min_b5 = 4 if is_l2 else (4 if ch_l == "ethereum" else 6)
    if b5 < min_b5 or (b5 + s5) <= 0:
        return None
    if is_l2 and tx5.get("buyers") is not None and _safe_int(tx5.get("buyers"), 0) < 3:
        return None
    b5_pct = (b5 / (b5 + s5)) * 100.0
    if b5_pct < 54.0:
        return None
    if is_l2:
        if (b1 + s1) >= 15 and ((b1 / (b1 + s1) * 100.0) < 52.0 or s1 < 2):
            return None
    else:
        if (b1 + s1) >= 20 and (b1 / (b1 + s1) * 100.0) < 52.0:
            return None
    pc_d = best_pair.get("priceChange") if isinstance(best_pair.get("priceChange"), dict) else {}
    pc5 = _safe_float(pc_d.get("m5"), 0.0)
    pc1 = _safe_float(pc_d.get("h1"), 0.0)
    pc24 = _safe_float(pc_d.get("h24"), 0.0)
    if is_l2:
        is_accel_brk = (accel >= 1.35 and 3.0 <= pc5 <= 75.0 and 6.0 <= pc1 <= 250.0)
        is_sustained_brk = (
            v1 >= max(24_000.0, liq * 0.90)
            and v5 >= max(2_500.0, min(18_000.0, liq * 0.10))
            and accel >= 1.15
            and 2.5 <= pc5 <= 75.0
            and 8.0 <= pc1 <= 250.0
        )
    else:
        is_accel_brk = (accel >= 1.45 and 3.5 <= pc5 <= 75.0 and 10.0 <= pc1 <= 260.0)
        is_sustained_brk = (
            v1 >= max(80_000.0, liq * 1.40)
            and v5 >= max(12_000.0, min(50_000.0, liq * 0.22))
            and accel >= 1.15
            and 3.0 <= pc5 <= 75.0
            and 10.0 <= pc1 <= 260.0
        )
    if not (is_accel_brk or is_sustained_brk):
        return None
    if v6 > 0.0 and v1 < (v6 / 6.0) * 0.90 and accel < 2.5:
        return None
    if pc24 >= 500.0 and v24 > 0.0 and v1 < (v24 / 24.0) * 1.10 and accel < 2.5:
        return None
    sym = str((best_pair.get("baseToken") or {}).get("symbol") or "TOKEN").strip().lstrip("$")
    return {
        "chain": ch_l,
        "ca": ca_l,
        "symbol": sym[:18],
        "mcap": mc,
        "liq": liq,
        "vol_5m": v5,
        "vol_1h": v1,
        "accel": round(accel, 2),
        "buy_pct": round(b5_pct, 1),
        "organic_score": 0.0,
        "organic_buyers_5m": b5,
        "holders": 0,
        "pc_5m": pc5,
        "pc_1h": pc1,
    }


def evaluate_jupiter_dip_reclaim_candidate(tok: dict[str, Any]) -> dict[str, Any] | None:
    """Pre-filters Jupiter v2 survivor tokens ($150K-$3M, Liq>=$35K) bouncing off a dip with >=65% 5m buys."""
    if not isinstance(tok, dict):
        return None
    ca = str(tok.get("id") or "").strip()
    sym = str(tok.get("symbol") or "").strip().lstrip("$")
    if not ca or ca.startswith("0x") or not sym:
        return None
    mc = _safe_float(tok.get("mcap") or tok.get("fdv"), 0.0)
    liq = _safe_float(tok.get("liquidity"), 0.0)
    holders = _safe_int(tok.get("holderCount"), 0)
    org_score = _safe_float(tok.get("organicScore"), 0.0)
    min_r_d, _ = _min_lp_mc_ratio(mc, is_l2=False)
    if not (100_000.0 <= mc <= 5_000_000.0) or liq < 25_000.0 or (liq / mc) < min_r_d:
        return None
    if holders < 100 or org_score < 50.0:
        return None
    audit = tok.get("audit") if isinstance(tok.get("audit"), dict) else {}
    if audit.get("mintAuthorityDisabled") is False or audit.get("freezeAuthorityDisabled") is False:
        return None
    if _safe_float(audit.get("devBalancePercentage"), 0.0) > 5.0:
        return None
    if _safe_float(audit.get("topHoldersPercentage"), 0.0) > 38.0:
        return None
    s5 = tok.get("stats5m") if isinstance(tok.get("stats5m"), dict) else {}
    s1 = tok.get("stats1h") if isinstance(tok.get("stats1h"), dict) else {}
    s6 = tok.get("stats6h") if isinstance(tok.get("stats6h"), dict) else {}
    s24 = tok.get("stats24h") if isinstance(tok.get("stats24h"), dict) else {}
    pc1 = _safe_float(s1.get("priceChange"), 0.0)
    pc6 = _safe_float(s6.get("priceChange"), 0.0)
    pc24 = _safe_float(s24.get("priceChange"), 0.0)
    neg_pcs = [abs(x) for x in (pc1, pc6, pc24) if x <= -18.0]
    if not neg_pcs:
        return None
    dip_est = max(neg_pcs)
    if dip_est >= 65.0:
        return None
    bv5 = _safe_float(s5.get("buyVolume"), 0.0)
    sv5 = _safe_float(s5.get("sellVolume"), 0.0)
    v5 = bv5 + sv5
    nb5 = _safe_int(s5.get("numBuys"), 0)
    ns5 = _safe_int(s5.get("numSells"), 0)
    pc5 = _safe_float(s5.get("priceChange"), 0.0)
    if v5 < max(6_000.0, liq * 0.15) or nb5 < 6:
        return None
    b5_pct = (bv5 / v5) * 100.0 if v5 > 0.0 else 0.0
    tx_b5_pct = (nb5 / max(1, nb5 + ns5)) * 100.0
    if b5_pct < 58.0 or tx_b5_pct < 54.0 or not (1.5 <= pc5 < 40.0):
        return None
    return {
        "chain": "solana",
        "ca": ca,
        "symbol": sym[:18],
        "mcap": mc,
        "liq": liq,
        "vol_5m": v5,
        "buy_pct": round(b5_pct, 1),
        "drawdown_pct": round(dip_est, 1),
        "organic_score": round(org_score, 1),
        "pc_5m": pc5,
        "pc_1h": pc1,
    }


PERMANENT_SHADOW_SETUPS: set[str] = {
    "micro_cap",
    "early2",
    "proven_dev_launch",
}


class SetupCircuitBreaker:
    """
    Auto-pilot setup quality breaker (Block B1):
    - Permanently keeps low-EV setups ('micro_cap', 'early2', 'proven_dev_launch') in shadow-only mode.
    - Trips any (source, setup, chain) into shadow-only if recent <=10 mature signals show:
        (n >= 5 and rugs >= 3 and rug_rate > 0.40) OR (n >= 8 and hold_wr < 0.15).
    - Auto-recovers when the newest 6 shadow_only records achieve rug_rate <= 0.25
      AND (hold_wr >= 0.30 OR wr_2x >= 0.45).
    """

    def __init__(self, permanent_shadow: set[str] | None = None) -> None:
        self.permanent_shadow: set[str] = (
            set(permanent_shadow) if permanent_shadow is not None else set(PERMANENT_SHADOW_SETUPS)
        )

    @staticmethod
    def _is_anomaly(rec: dict[str, Any]) -> bool:
        em = _safe_float(rec.get("entry_mcap"), 0.0)
        peak = _safe_float(rec.get("peak_mcap"), 0.0)
        if em <= 0.0 or peak > 5_000_000_000.0:
            return True
        ref_liq = max(
            _safe_float(rec.get("peak_liq"), 0.0),
            _safe_float(rec.get("entry_liq"), 0.0),
            _safe_float(rec.get("liq_usd"), 0.0),
        )
        if peak > 0.0 and ref_liq > 0.0:
            ratio = peak / ref_liq
            if (ref_liq < 100_000.0 and ratio > 100.0) or ratio > 250.0:
                return True
        return False

    @staticmethod
    def _is_rug_rec(rec: dict[str, Any]) -> bool:
        out = str(rec.get("outcome") or "").strip().lower()
        if out == "rug":
            return True
        em = _safe_float(rec.get("entry_mcap"), 0.0)
        cm = _safe_float(rec.get("cur_mcap"), 0.0)
        return bool(rec.get("dumped_after_peak") and em > 0.0 and cm > 0.0 and cm <= em * 0.35)

    @staticmethod
    def _is_alive_rec(rec: dict[str, Any]) -> bool:
        if SetupCircuitBreaker._is_rug_rec(rec):
            return False
        em = _safe_float(rec.get("entry_mcap"), 0.0)
        cm = _safe_float(rec.get("cur_mcap"), 0.0)
        pm = _safe_float(rec.get("peak_mcap"), em)
        mm = _safe_float(rec.get("max_mult"), 1.0)
        if em <= 0.0 or cm <= 0.0:
            return False
        return bool(cm >= em * 0.85 or (mm >= 2.0 and pm > 0.0 and cm >= pm * 0.50))

    def evaluate_setup(
        self,
        source: str,
        setup: str,
        chain: str,
        ledger: dict[str, Any] | None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        src_l = str(source or "").strip().lower()
        st_l = str(setup or "").strip().lower()
        ch_l = str(chain or "").strip().lower()
        if st_l in self.permanent_shadow:
            return {
                "shadow_only": True,
                "reason": "disabled_low_ev",
                "source": src_l,
                "setup": st_l,
                "chain": ch_l,
                "n": 0,
                "rugs": 0,
                "rug_rate": 0.0,
                "hold_wr": 0.0,
            }
        now = float(now_ts if now_ts is not None else time.time())
        matched: list[dict[str, Any]] = []
        for rec in (ledger or {}).values():
            if not isinstance(rec, dict):
                continue
            if (
                str(rec.get("source") or "").strip().lower() != src_l
                or str(rec.get("setup") or "").strip().lower() != st_l
                or str(rec.get("chain") or "").strip().lower() != ch_l
            ):
                continue
            if self._is_anomaly(rec):
                continue
            out = str(rec.get("outcome") or "").strip().lower()
            ts = _safe_float(rec.get("ts"), 0.0)
            if out == "open" and ts > 0.0 and (now - ts) < 6 * 3600.0:
                continue
            matched.append(rec)

        matched.sort(key=lambda x: _safe_float(x.get("ts"), 0.0), reverse=True)
        # Check auto-recovery first on newest 6 shadow_only records
        recent_shadow = [r for r in matched if r.get("shadow_only")][:6]
        if len(recent_shadow) == 6:
            sh_rugs = sum(1 for r in recent_shadow if self._is_rug_rec(r))
            sh_alive = sum(1 for r in recent_shadow if self._is_alive_rec(r))
            sh_w2 = sum(1 for r in recent_shadow if _safe_float(r.get("max_mult"), 1.0) >= 2.0)
            sh_rr = sh_rugs / 6.0
            sh_hwr = sh_alive / 6.0
            sh_wr2 = sh_w2 / 6.0
            if sh_rr <= 0.25 and (sh_hwr >= 0.30 or sh_wr2 >= 0.45):
                return {
                    "shadow_only": False,
                    "reason": "recovered",
                    "source": src_l,
                    "setup": st_l,
                    "chain": ch_l,
                    "n": 6,
                    "rugs": sh_rugs,
                    "rug_rate": round(sh_rr, 2),
                    "hold_wr": round(sh_hwr, 2),
                }

        window = matched[:10]
        n = len(window)
        if n == 0:
            return {
                "shadow_only": False,
                "reason": "",
                "source": src_l,
                "setup": st_l,
                "chain": ch_l,
                "n": 0,
                "rugs": 0,
                "rug_rate": 0.0,
                "hold_wr": 0.0,
            }
        rugs = sum(1 for r in window if self._is_rug_rec(r))
        alive = sum(1 for r in window if self._is_alive_rec(r))
        rug_rate = rugs / n
        hold_wr = alive / n
        if (n >= 5 and rugs >= 3 and rug_rate > 0.40) or (n >= 8 and hold_wr < 0.15):
            return {
                "shadow_only": True,
                "reason": f"auto_tripped (rug {rug_rate * 100:.0f}%, hold {hold_wr * 100:.0f}%)",
                "source": src_l,
                "setup": st_l,
                "chain": ch_l,
                "n": n,
                "rugs": rugs,
                "rug_rate": round(rug_rate, 2),
                "hold_wr": round(hold_wr, 2),
            }
        return {
            "shadow_only": False,
            "reason": "",
            "source": src_l,
            "setup": st_l,
            "chain": ch_l,
            "n": n,
            "rugs": rugs,
            "rug_rate": round(rug_rate, 2),
            "hold_wr": round(hold_wr, 2),
        }

    def is_shadow_only(
        self,
        source: str,
        setup: str,
        chain: str,
        ledger: dict[str, Any] | None,
        now_ts: float | None = None,
    ) -> bool:
        return bool(self.evaluate_setup(source, setup, chain, ledger, now_ts=now_ts)["shadow_only"])

    def list_tripped_setups(
        self,
        ledger: dict[str, Any] | None,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        seen: set[tuple[str, str, str]] = set()
        out: list[dict[str, Any]] = []
        for rec in (ledger or {}).values():
            if not isinstance(rec, dict):
                continue
            key = (
                str(rec.get("source") or "").strip().lower(),
                str(rec.get("setup") or "").strip().lower(),
                str(rec.get("chain") or "").strip().lower(),
            )
            if not key[1] or key in seen:
                continue
            seen.add(key)
            ev = self.evaluate_setup(key[0], key[1], key[2], ledger, now_ts=now_ts)
            if ev.get("shadow_only"):
                out.append(ev)
        # Ensure permanent shadow setups are always reported if not already present
        present_setups = {x["setup"] for x in out}
        for ps in sorted(self.permanent_shadow):
            if ps not in present_setups:
                out.append(
                    {
                        "shadow_only": True,
                        "reason": "disabled_low_ev",
                        "source": "*",
                        "setup": ps,
                        "chain": "*",
                        "n": 0,
                        "rugs": 0,
                        "rug_rate": 0.0,
                        "hold_wr": 0.0,
                    }
                )
        out.sort(key=lambda x: (-float(x.get("rug_rate") or 0.0), str(x.get("setup") or "")))
        return out


