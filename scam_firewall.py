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
}
_HONEYPOT_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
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


def check_pair_pool_health(
    best_pair: dict[str, Any] | None,
    mcap_val: float,
    liq_usd: float,
    *,
    chain: str = "solana",
) -> tuple[bool, str]:
    """
    Shared pool health & wash-volume check for both Solana and EVM:
    - LP/MC >= 12% for MC < $150K, >= 8% for $150K <= MC < $5M.
    - One-sided pool check when DexScreener quote/base + native price allow clean quote USD estimate.
    - Wash volume check on ALL setups (Solana & EVM).
    """
    mc = _safe_float(mcap_val, 0.0)
    liq = _safe_float(liq_usd, 0.0)
    if mc > 0.0 and liq > 0.0:
        ratio = liq / mc
        if mc < 150_000.0 and ratio < 0.12:
            return (False, f"Low LP/MC {ratio * 100.0:.1f}%")
        if 150_000.0 <= mc < 5_000_000.0 and ratio < 0.08:
            return (False, f"Low LP/MC {ratio * 100.0:.1f}%")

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
    GoPlus (strict traps for <$5M & <7d) + Honeypot.is sell sim + Rugger Dev + Top-20 +
    Equal-Slice Farm + Pool Health / Wash Volume + Fresh Cabal RPC batch.
    """
    from fomo_tracker import check_evm_multichain_security

    mc = _safe_float(mcap_val, 0.0)
    liq = _safe_float(liq_usd, 0.0)
    strict_traps = bool(mc < 5_000_000.0 and (age_min is None or float(age_min) < 10080.0))

    gp_sec, hp_sec = await asyncio.gather(
        check_evm_multichain_security(client, chain, ca, strict_traps=strict_traps),
        check_evm_honeypot_is(client, chain, ca),
    )
    merged = dict(gp_sec or {})
    merged["honeypot_is"] = dict(hp_sec or {})
    hp_holders = _safe_int((hp_sec or {}).get("holders"), 0)
    gp_holders = _safe_int(merged.get("holder_count"), 0)
    eff_holders = max(gp_holders, hp_holders)
    merged["effective_holders"] = eff_holders

    # Strict fail-closed API checks
    if not merged.get("ok"):
        return (False, "GoPlus unavailable", merged)
    if not (hp_sec or {}).get("ok") and mc < 2_000_000.0:
        return (False, "Honeypot sim unavailable", merged)

    if merged.get("blocked"):
        return (False, str(merged.get("reason") or "GoPlus blocked"), merged)
    if (hp_sec or {}).get("blocked"):
        return (False, str((hp_sec or {}).get("reason") or "Honeypot sim blocked"), merged)

    creator_addr = str(merged.get("creator_address") or "").strip().lower()
    if alpha_hunter is not None and creator_addr and hasattr(alpha_hunter, "get_rugger_dev"):
        if alpha_hunter.get_rugger_dev(creator_addr, min_rugs=1) is not None:
            return (False, "Serial rugger dev", merged)

    top20_pct = _safe_float(merged.get("top20_pct"), 0.0)
    if mc < 5_000_000.0 and top20_pct >= 38.0:
        return (False, f"Top-20 {top20_pct:.0f}%", merged)
    if mc < 500_000.0 and 0 < eff_holders < 120:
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
    if top20_pct > 36.0:
        return (False, f"Top-20 {top20_pct:.1f}%")
    if ins_net_pct >= 15.0:
        return (False, f"Insider networks {ins_net_pct:.1f}%")
    if mc < 500_000.0 and 0 < tot_holders < 120:
        return (False, f"Low holders ({tot_holders})")
    if creator_tokens_cnt >= 4:
        return (False, f"Serial creator ({creator_tokens_cnt} tokens)")
    if graph_ins >= 8:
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
    if same_slot >= 4:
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
    min_buys_pct: float = 52.0,
) -> tuple[bool, str]:
    """
    Shared entry volume & buy-pressure filter (kept separate from evaluate_*_firewall so legacy
    security-only mocks stay isolated). Rejects illiquid/dead/sell-dominated tokens before alerts.
    """
    _ = mcap_val
    if not isinstance(best_pair, dict):
        return (True, "")
    vol_obj = best_pair.get("volume")
    txns_obj = best_pair.get("txns")
    if not isinstance(vol_obj, dict) and not isinstance(txns_obj, dict):
        return (True, "")
    vol_d = vol_obj if isinstance(vol_obj, dict) else {}
    tx_d = txns_obj if isinstance(txns_obj, dict) else {}
    liq = _safe_float(liq_usd, 0.0)
    vol_m5 = _safe_float(vol_d.get("m5"), 0.0)
    vol_h1 = _safe_float(vol_d.get("h1"), 0.0)
    tx5 = tx_d.get("m5") if isinstance(tx_d.get("m5"), dict) else {}
    tx1 = tx_d.get("h1") if isinstance(tx_d.get("h1"), dict) else {}
    tx5_b = _safe_int(tx5.get("buys"), 0)
    tx5_s = _safe_int(tx5.get("sells"), 0)
    tx1_b = _safe_int(tx1.get("buys"), 0)
    tx1_s = _safe_int(tx1.get("sells"), 0)
    is_fresh = age_min is not None and float(age_min) < 30.0

    min_v1 = max(30_000.0, liq * 0.75)
    min_v5 = max(8_000.0, liq * 0.20)
    if is_fresh:
        if vol_m5 < min_v5 and vol_h1 < min_v1:
            return (False, f"Low vol (5m ${vol_m5 / 1000:.0f}K / 1h ${vol_h1 / 1000:.0f}K)")
        if (tx5_b + tx5_s) < 12 and (tx1_b + tx1_s) < 40:
            return (False, f"Thin txns (5m {tx5_b + tx5_s} / 1h {tx1_b + tx1_s})")
    else:
        if vol_h1 < min_v1:
            return (False, f"Low 1h vol (${vol_h1 / 1000:.0f}K)")
        if (tx1_b + tx1_s) < 40:
            return (False, f"Thin 1h txns ({tx1_b + tx1_s})")

    if (tx5_b + tx5_s) >= 12:
        tot_p, b_p = tx5_b + tx5_s, tx5_b
    else:
        tot_p, b_p = tx1_b + tx1_s, tx1_b
    if tot_p >= 10:
        b_pct = (b_p / tot_p) * 100.0
        if b_pct < min_buys_pct:
            return (False, f"Weak buys {b_pct:.0f}%")
    return (True, "")


def evaluate_jupiter_volume_candidate(tok: dict[str, Any]) -> dict[str, Any] | None:
    """Filters a Jupiter Tokens API v2 item for accelerating organic high-volume Solana runners."""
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
    if not (80_000.0 <= mc <= 2_000_000.0) or liq < 35_000.0 or (liq / mc) < 0.10:
        return None
    if holders < 250 or org_score < 65.0:
        return None
    audit = tok.get("audit") if isinstance(tok.get("audit"), dict) else {}
    if audit.get("mintAuthorityDisabled") is False or audit.get("freezeAuthorityDisabled") is False:
        return None
    if _safe_float(audit.get("devBalancePercentage"), 0.0) > 5.0 or _safe_int(audit.get("devMints"), 0) >= 4:
        return None
    s5 = tok.get("stats5m") if isinstance(tok.get("stats5m"), dict) else {}
    s1 = tok.get("stats1h") if isinstance(tok.get("stats1h"), dict) else {}
    bv5 = _safe_float(s5.get("buyVolume"), 0.0)
    sv5 = _safe_float(s5.get("sellVolume"), 0.0)
    bv1 = _safe_float(s1.get("buyVolume"), 0.0)
    sv1 = _safe_float(s1.get("sellVolume"), 0.0)
    v5 = bv5 + sv5
    v1 = bv1 + sv1
    ob5 = _safe_int(s5.get("numOrganicBuyers"), 0)
    if ob5 < 8 or v5 < max(15_000.0, liq * 0.25) or v1 < max(80_000.0, liq * 1.2):
        return None
    accel = (v5 * 12.0) / max(v1, 1.0)
    if accel < 1.4:
        return None
    b5_pct = (bv5 / v5) * 100.0 if v5 > 0.0 else 0.0
    if b5_pct < 56.0:
        return None
    nb5 = _safe_int(s5.get("numBuys"), 0)
    ns5 = _safe_int(s5.get("numSells"), 0)
    if (nb5 + ns5) >= 8 and (nb5 / (nb5 + ns5) * 100.0) < 55.0:
        return None
    pc5 = _safe_float(s5.get("priceChange"), 0.0)
    pc1 = _safe_float(s1.get("priceChange"), 0.0)
    if not (3.0 <= pc5 <= 65.0) or not (5.0 <= pc1 <= 180.0):
        return None
    return {
        "chain": "solana",
        "ca": ca,
        "symbol": sym[:18],
        "mcap": mc,
        "liq": liq,
        "vol_5m": v5,
        "vol_1h": v1,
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
    """Filters a DexScreener EVM pair for accelerating organic high-volume breakout runners."""
    from formatting_ui import is_sane_mcap_for_liq

    ch_l = str(chain or "").strip().lower()
    ca_l = str(ca or "").strip().lower()
    if ch_l not in ("base", "bsc", "ethereum") or not ca_l.startswith("0x") or not isinstance(best_pair, dict):
        return None
    mc = _safe_float(best_pair.get("marketCap") or best_pair.get("fdv"), 0.0)
    liq = _safe_float((best_pair.get("liquidity") or {}).get("usd"), 0.0)
    if not (80_000.0 <= mc <= 2_000_000.0) or liq < 35_000.0 or (liq / mc) < 0.10:
        return None
    if not is_sane_mcap_for_liq(mc, liq):
        return None
    vol_d = best_pair.get("volume") if isinstance(best_pair.get("volume"), dict) else {}
    v5 = _safe_float(vol_d.get("m5"), 0.0)
    v1 = _safe_float(vol_d.get("h1"), 0.0)
    if v5 < max(12_000.0, liq * 0.20) or v1 < max(75_000.0, liq * 1.2):
        return None
    accel = (v5 * 12.0) / max(v1, 1.0)
    if accel < 1.4:
        return None
    tx_d = best_pair.get("txns") if isinstance(best_pair.get("txns"), dict) else {}
    tx5 = tx_d.get("m5") if isinstance(tx_d.get("m5"), dict) else {}
    tx1 = tx_d.get("h1") if isinstance(tx_d.get("h1"), dict) else {}
    b5 = _safe_int(tx5.get("buys"), 0)
    s5 = _safe_int(tx5.get("sells"), 0)
    b1 = _safe_int(tx1.get("buys"), 0)
    s1 = _safe_int(tx1.get("sells"), 0)
    if b5 < 10 or (b5 + s5) <= 0:
        return None
    b5_pct = (b5 / (b5 + s5)) * 100.0
    if b5_pct < 56.0:
        return None
    if (b1 + s1) >= 20 and (b1 / (b1 + s1) * 100.0) < 53.0:
        return None
    pc_d = best_pair.get("priceChange") if isinstance(best_pair.get("priceChange"), dict) else {}
    pc5 = _safe_float(pc_d.get("m5"), 0.0)
    pc1 = _safe_float(pc_d.get("h1"), 0.0)
    if not (2.0 <= pc5 <= 65.0) or not (5.0 <= pc1 <= 180.0):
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


class NarrativeMetaRadar:
    """
    Detects emerging narrative clusters (>= 3 distinct CAs sharing a distinctive stem in 30m)
    and suppresses younger/thinner copycat clones of an established leader.
    """

    CLUSTER_WINDOW_SEC = 1800.0
    CLONE_WINDOW_SEC = 4 * 3600.0
    ALERT_COOLDOWN_SEC = 6 * 3600.0
    MAX_STEMS = 200

    def __init__(self) -> None:
        # stem -> dict[ca_key, entry]
        self._stems: dict[str, dict[str, dict[str, Any]]] = {}
        self._alerted_cooldown: dict[str, float] = {}

    @staticmethod
    def extract_narrative_stems(symbol: str, name: str = "") -> list[str]:
        raw = f"{str(symbol or '').lstrip('$')} {str(name or '')}".strip()
        if not raw:
            return []
        raw_low = raw.lower()
        stems: list[str] = []
        seen: set[str] = set()
        for m in _LATIN_STEM_RE.findall(raw_low):
            if m in _META_STOPWORDS or m in seen:
                continue
            seen.add(m)
            stems.append(m)
        for m in _CJK_STEM_RE.findall(raw):
            if m in seen:
                continue
            seen.add(m)
            stems.append(m)
        return stems[:4]

    def _prune(self, now: float) -> None:
        cutoff = now - self.CLONE_WINDOW_SEC
        for stem in list(self._stems.keys()):
            bucket = self._stems[stem]
            for ca_k in list(bucket.keys()):
                if _safe_float((bucket[ca_k] or {}).get("last_ts"), 0.0) < cutoff:
                    bucket.pop(ca_k, None)
            if not bucket:
                self._stems.pop(stem, None)
        if len(self._stems) > self.MAX_STEMS:
            ranked = sorted(
                self._stems.items(),
                key=lambda kv: max((_safe_float(v.get("last_ts"), 0.0) for v in kv[1].values()), default=0.0),
                reverse=True,
            )[: self.MAX_STEMS]
            self._stems = dict(ranked)
        for st_k in list(self._alerted_cooldown.keys()):
            if (now - self._alerted_cooldown[st_k]) > self.ALERT_COOLDOWN_SEC:
                self._alerted_cooldown.pop(st_k, None)

    def record_buy(
        self,
        chain: str,
        ca: str,
        symbol: str,
        name: str = "",
        wallet_or_handle: str = "",
        mcap: float = 0.0,
        liq: float = 0.0,
        age_min: float | None = None,
        ts: float | None = None,
    ) -> list[str]:
        now = float(ts if ts is not None else time.time())
        stems = self.extract_narrative_stems(symbol, name)
        if not stems or not ca:
            return []
        self._prune(now)
        ca_k = f"{str(chain or '').lower()}:{str(ca).strip().lower()}"
        who = str(wallet_or_handle or "").strip().lower()
        for stem in stems:
            bucket = self._stems.setdefault(stem, {})
            rec = bucket.get(ca_k)
            if rec is None:
                bucket[ca_k] = {
                    "chain": str(chain or "").strip().lower(),
                    "ca": str(ca).strip(),
                    "symbol": str(symbol or "TOKEN").strip().lstrip("$"),
                    "name": str(name or "").strip(),
                    "mcap": _safe_float(mcap, 0.0),
                    "liq": _safe_float(liq, 0.0),
                    "age_min": float(age_min) if age_min is not None else None,
                    "first_ts": now,
                    "last_ts": now,
                    "buyers": {who} if who else set(),
                }
            else:
                rec["last_ts"] = now
                if _safe_float(mcap, 0.0) > 0.0:
                    rec["mcap"] = _safe_float(mcap, 0.0)
                if _safe_float(liq, 0.0) > 0.0:
                    rec["liq"] = _safe_float(liq, 0.0)
                if age_min is not None:
                    rec["age_min"] = float(age_min)
                if who:
                    rec.setdefault("buyers", set()).add(who)
        return stems

    def is_meta_clone(
        self,
        chain: str,
        ca: str,
        symbol: str,
        name: str = "",
        liq: float = 0.0,
        age_min: float | None = None,
        ts: float | None = None,
    ) -> tuple[bool, dict[str, Any] | None]:
        """
        True when another CA sharing the same stem is already an established leader
        (liq >= $30K and age >= 10m) and this candidate is significantly younger & thinner.
        """
        now = float(ts if ts is not None else time.time())
        stems = self.extract_narrative_stems(symbol, name)
        if not stems or not ca:
            return (False, None)
        ca_k = f"{str(chain or '').lower()}:{str(ca).strip().lower()}"
        cur_liq = _safe_float(liq, 0.0)
        cur_age = float(age_min) if age_min is not None else 0.0
        for stem in stems:
            bucket = self._stems.get(stem) or {}
            for ok, rec in bucket.items():
                if ok == ca_k:
                    continue
                if (now - _safe_float(rec.get("last_ts"), 0.0)) > self.CLONE_WINDOW_SEC:
                    continue
                l_liq = _safe_float(rec.get("liq"), 0.0)
                l_age = float(rec.get("age_min")) if rec.get("age_min") is not None else 0.0
                if l_liq >= 30_000.0 and l_age >= 10.0:
                    if cur_age < l_age * 0.5 and cur_liq < l_liq * 0.5:
                        return (True, dict(rec))
        return (False, None)

    def check_meta_leader(
        self,
        symbol: str,
        name: str = "",
        ts: float | None = None,
    ) -> dict[str, Any] | None:
        """
        When a distinctive stem hits >= 3 distinct CAs within 30m (not on 6h cooldown),
        selects the single oldest non-dead leader (liq >= $25K, mcap >= $50K, tie-break by liq).
        """
        now = float(ts if ts is not None else time.time())
        self._prune(now)
        stems = self.extract_narrative_stems(symbol, name)
        for stem in stems:
            last_cd = self._alerted_cooldown.get(stem)
            if last_cd is not None and (now - last_cd) < self.ALERT_COOLDOWN_SEC:
                continue
            bucket = self._stems.get(stem) or {}
            fresh = [
                rec
                for rec in bucket.values()
                if (now - _safe_float(rec.get("last_ts"), 0.0)) <= self.CLUSTER_WINDOW_SEC
            ]
            if len(fresh) < 3:
                continue
            eligible = [
                rec
                for rec in fresh
                if _safe_float(rec.get("liq"), 0.0) >= 25_000.0
                and _safe_float(rec.get("mcap"), 0.0) >= 50_000.0
            ]
            if not eligible:
                continue
            # Pick oldest (highest age_min, fallback earliest first_ts), tie-break highest liq
            eligible.sort(
                key=lambda r: (
                    -(float(r["age_min"]) if r.get("age_min") is not None else -1.0),
                    _safe_float(r.get("first_ts"), now),
                    -_safe_float(r.get("liq"), 0.0),
                )
            )
            leader = eligible[0]
            self._alerted_cooldown[stem] = now
            return {
                "stem": stem,
                "chain": str(leader.get("chain") or ""),
                "ca": str(leader.get("ca") or ""),
                "symbol": str(leader.get("symbol") or "TOKEN"),
                "cluster_count": len(fresh),
                "mcap": _safe_float(leader.get("mcap"), 0.0),
                "liq": _safe_float(leader.get("liq"), 0.0),
                "age_min": leader.get("age_min"),
            }
        return None
