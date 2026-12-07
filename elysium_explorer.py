from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx

from fomo_tracker import (
    ELYSIUM_RPC_URL,
    FomoDirectory,
    check_elysium_v4_lp_trap,
)

logger = logging.getLogger("dexscreener-bot")

ELYSIUM_EXPLORER_API = "https://elysium.kinetiq.xyz/explorer/api"
V4_POOL_MANAGER = "0xe2e105d3f7209a9da11f83ccf3e7398a753823f1"
ZERO_ADDR = "0x0000000000000000000000000000000000000000"
BURN_ADDRESSES = {
    ZERO_ADDR,
    "0x000000000000000000000000000000000000dead",
    "0x0000000000000000000000000000000000000001",
}


async def _explorer_get(client: httpx.AsyncClient, params: dict[str, Any]) -> Any:
    try:
        r = await client.get(ELYSIUM_EXPLORER_API, params=params, timeout=10.0)
        if r.status_code != 200:
            return None
        data = r.json()
        if isinstance(data, dict) and data.get("status") == "1":
            return data.get("result")
        if isinstance(data, dict) and data.get("message") == "OK":
            return data.get("result")
    except Exception as exc:
        logger.debug("Elysium Explorer API error (%s): %s", params.get("action"), exc)
    return None


async def _eth_call_owner(client: httpx.AsyncClient, token_address: str) -> str | None:
    """Читает owner() (selector 0x8da5cb5b) напрямую через RPC за 0.2 сек."""
    try:
        r = await client.post(
            ELYSIUM_RPC_URL,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": token_address, "data": "0x8da5cb5b"}, "latest"],
            },
            timeout=6.0,
        )
        res = (r.json() or {}).get("result")
        if isinstance(res, str) and res.startswith("0x") and len(res) >= 66:
            addr = "0x" + res[-40:].lower()
            return addr
    except Exception:
        pass
    return None


async def fetch_elysium_deep_snapshot(
    client: httpx.AsyncClient,
    token_address: str,
    pair_addresses: set[str] | None = None,
    fomo_dir: FomoDirectory | None = None,
) -> dict[str, Any]:
    """
    Быстрый (1–2 сек) и полный ончейн-снимок любого токена на Elysium (даже 24+ дней и $100M+ капы)
    через открытый Elysium Explorer API + batch RPC eth_getCode.
    """
    ca = token_address.lower()
    pools_set = {p.lower() for p in (pair_addresses or set()) if p}
    pools_set.add(V4_POOL_MANAGER)

    # Шаг 1: параллельно забираем создателя, сапплай, топ-50 холдеров, верификацию, owner и v4-ловушку
    creation_res, supply_res, holders_res, source_res, owner_addr, has_v4_trap = await asyncio.gather(
        _explorer_get(client, {"module": "contract", "action": "getcontractcreation", "contractaddresses": ca}),
        _explorer_get(client, {"module": "stats", "action": "tokensupply", "contractaddress": ca}),
        _explorer_get(client, {"module": "token", "action": "tokenholderlist", "contractaddress": ca, "page": 1, "offset": 50}),
        _explorer_get(client, {"module": "contract", "action": "getsourcecode", "address": ca}),
        _eth_call_owner(client, ca),
        check_elysium_v4_lp_trap(client, ca),
    )

    creator_addr = ""
    factory_addr = ""
    if isinstance(creation_res, list) and creation_res:
        c0 = creation_res[0] or {}
        creator_addr = str(c0.get("contractCreator") or "").lower()
        factory_addr = str(c0.get("contractFactory") or "").lower()

    try:
        total_supply = int(supply_res or 0)
    except Exception:
        total_supply = 0

    is_verified = False
    is_proxy = False
    contract_name = ""
    if isinstance(source_res, list) and source_res:
        s0 = source_res[0] or {}
        src = str(s0.get("SourceCode") or "").strip()
        is_verified = bool(src) and "not verified" not in str(s0.get("ABI") or "").lower()
        is_proxy = str(s0.get("Proxy") or "0") == "1"
        contract_name = str(s0.get("ContractName") or "").strip()

    # Шаг 2: если нашли дева — параллельно берём его баланс токена и историю транзакций (с самого начала для поиска спонсора)
    creator_pct = 0.0
    creator_txs = 0
    creator_deploys = 0
    creator_funder = ""
    creator_funder_eth = 0.0
    if creator_addr:
        dev_bal_res, dev_tx_res = await asyncio.gather(
            _explorer_get(client, {"module": "account", "action": "tokenbalance", "contractaddress": ca, "address": creator_addr}),
            _explorer_get(client, {"module": "account", "action": "txlist", "address": creator_addr, "page": 1, "offset": 50, "sort": "asc"}),
        )
        try:
            dev_bal = int(dev_bal_res or 0)
            if total_supply > 0:
                creator_pct = dev_bal / total_supply * 100.0
        except Exception:
            pass
        if isinstance(dev_tx_res, list):
            creator_txs = len(dev_tx_res)
            creator_deploys = sum(
                1 for tx in dev_tx_res
                if not str(tx.get("to") or "").strip() and str(tx.get("contractAddress") or "").strip()
            )
            for tx in dev_tx_res:
                to_a = str(tx.get("to") or "").lower()
                fr_a = str(tx.get("from") or "").lower()
                val_wei = int(tx.get("value") or 0)
                if to_a == creator_addr and fr_a and fr_a != creator_addr and val_wei > 0:
                    creator_funder = fr_a
                    creator_funder_eth = val_wei / 1e18
                    break

    # Шаг 3: классифицируем топ-25 холдеров одним batch eth_getCode + пробиваем все топ-50 по базе FOMO
    holders_raw = holders_res if isinstance(holders_res, list) else []
    top25 = holders_raw[:25]
    code_map: dict[str, str] = {}
    if top25:
        try:
            batch = [
                {
                    "jsonrpc": "2.0",
                    "id": i,
                    "method": "eth_getCode",
                    "params": [str(h.get("TokenHolderAddress") or ""), "latest"],
                }
                for i, h in enumerate(top25)
                if h.get("TokenHolderAddress")
            ]
            r = await client.post(ELYSIUM_RPC_URL, json=batch, timeout=10.0)
            if r.status_code == 200 and isinstance(r.json(), list):
                for item in r.json():
                    idx = item.get("id")
                    if isinstance(idx, int) and 0 <= idx < len(top25):
                        addr_k = str(top25[idx].get("TokenHolderAddress") or "").lower()
                        code_map[addr_k] = str(item.get("result") or "0x")
        except Exception as exc:
            logger.debug("Batch eth_getCode error: %s", exc)

    burn_pct = 0.0
    pool_pct = 0.0
    contracts_top: list[tuple[str, float]] = []
    people_top: list[tuple[str, float]] = []
    fomo_holders: list[tuple[str, float]] = []

    for i, h in enumerate(holders_raw):
        addr = str(h.get("TokenHolderAddress") or "").lower()
        if not addr:
            continue
        try:
            qty = int(h.get("TokenHolderQuantity") or 0)
        except Exception:
            qty = 0
        pct = (qty / total_supply * 100.0) if total_supply > 0 else 0.0

        fomo_match = fomo_dir.lookup_wallet(addr) if fomo_dir is not None else None
        if fomo_match:
            fomo_holders.append((str(fomo_match["handle"]), pct))

        if i < 25:
            if addr in BURN_ADDRESSES:
                burn_pct += pct
            elif addr in pools_set:
                pool_pct += pct
            elif fomo_match:
                # FOMO-кошельки (даже с EIP-7702 delegation) всегда считаем людьми
                people_top.append((addr, pct))
            else:
                code = code_map.get(addr, "0x")
                # EIP-7702 delegation bytecode начинается с 0xef0100 — это тоже EOA-кошелёк человека!
                is_eoa = (len(code) <= 2) or code.lower().startswith("0xef0100")
                if is_eoa:
                    people_top.append((addr, pct))
                else:
                    contracts_top.append((addr, pct))

    return {
        "ok": bool(holders_raw or creator_addr or total_supply),
        "creator": creator_addr,
        "factory": factory_addr,
        "creator_pct": creator_pct,
        "creator_txs": creator_txs,
        "creator_deploys": creator_deploys,
        "creator_funder": creator_funder,
        "creator_funder_eth": creator_funder_eth,
        "total_supply": total_supply,
        "holders_fetched": len(holders_raw),
        "burn_pct": burn_pct,
        "pool_pct": pool_pct,
        "contracts_top": contracts_top[:5],
        "people_top": people_top[:12],
        "people_top10_pct": sum(p for _, p in people_top[:10]),
        "fomo_holders": fomo_holders[:8],
        "is_verified": is_verified,
        "is_proxy": is_proxy,
        "contract_name": contract_name,
        "owner": owner_addr,
        "owner_renounced": (owner_addr == ZERO_ADDR) if owner_addr is not None else None,
        "has_v4_lp_trap": has_v4_trap,
    }


async def _batch_is_eoa(client: httpx.AsyncClient, addrs: list[str]) -> dict[str, bool]:
    """Проверяет одним batch eth_getCode, какие адреса — живые люди/EOA (включая EIP-7702 0xef0100)."""
    clean = [a.lower() for a in addrs if a and a.lower().startswith("0x") and len(a) == 42]
    if not clean:
        return {}
    out: dict[str, bool] = {}
    try:
        batch = [
            {"jsonrpc": "2.0", "id": i, "method": "eth_getCode", "params": [addr, "latest"]}
            for i, addr in enumerate(clean)
        ]
        r = await client.post(ELYSIUM_RPC_URL, json=batch, timeout=8.0)
        if r.status_code == 200 and isinstance(r.json(), list):
            for item in r.json():
                idx = item.get("id")
                if isinstance(idx, int) and 0 <= idx < len(clean):
                    code = str(item.get("result") or "0x").lower()
                    out[clean[idx]] = (len(code) <= 2) or code.startswith("0xef0100")
    except Exception as exc:
        logger.debug("Batch _batch_is_eoa error: %s", exc)
    return out


async def detect_elysium_bundles(
    client: httpx.AsyncClient,
    token_address: str,
    snap: dict[str, Any],
    pair_addresses: set[str] | None = None,
) -> dict[str, Any]:
    """
    Быстрый ($0, ~3–5 сек) ончейн-детектор скрытых бандлов и кластеров на Elysium:
    1) Общий приватный фандер (отсекая контракты-мосты и CEX/фаусеты с >=100 tx).
    2) Лаунч-бандл в одном блоке (первые блоки старта).
    3) Прямой EOA-сплит токенов (исключая пулы и Uniswap v4 PoolManager 0xe2e105d3).
    4) Ферма одинаковых долей (3+ топ-кошелька с разбросом <=4%).
    """
    empty: dict[str, Any] = {"pct": 0.0, "wallets": 0, "reasons": [], "clusters": []}
    if not snap or not snap.get("ok"):
        return empty

    ca = token_address.lower()
    people_top: list[tuple[str, float]] = [(str(a).lower(), float(p)) for a, p in (snap.get("people_top") or [])[:12]]
    if len(people_top) < 2:
        return empty

    top_pct = {a: p for a, p in people_top}
    top_set = set(top_pct.keys())
    creator = str(snap.get("creator") or "").lower()
    creator_funder = str(snap.get("creator_funder") or "").lower()
    pools_set = {p.lower() for p in (pair_addresses or set()) if p}
    pools_set.add(V4_POOL_MANAGER)
    pools_set.update(BURN_ADDRESSES)

    # Параллельно тянем первые 100 трансферов токена и первые 5 входящих tx для топ-10 холдеров
    sem = asyncio.Semaphore(4)

    async def _fetch_first_funder(addr: str) -> tuple[str, str]:
        async with sem:
            res = await _explorer_get(
                client,
                {"module": "account", "action": "txlist", "address": addr, "page": 1, "offset": 5, "sort": "asc"},
            )
            if isinstance(res, list) and res:
                for tx in res:
                    fr = str(tx.get("from") or "").lower()
                    to = str(tx.get("to") or "").lower()
                    try:
                        val = int(tx.get("value") or 0)
                    except Exception:
                        val = 0
                    if to == addr and fr and fr != addr and val > 0:
                        return addr, fr
                fr0 = str(res[0].get("from") or "").lower()
                if fr0 and fr0 != addr:
                    return addr, fr0
            return addr, ""

    ttx_task = _explorer_get(
        client,
        {"module": "account", "action": "tokentx", "contractaddress": ca, "page": 1, "offset": 100, "sort": "asc"},
    )
    funder_tasks = [_fetch_first_funder(a) for a, _ in people_top[:10]]
    results = await asyncio.gather(ttx_task, *funder_tasks)
    ttxs = results[0] if isinstance(results[0], list) else []
    funder_pairs: list[tuple[str, str]] = results[1:]  # type: ignore[assignment]

    bundled_wallets: set[str] = set()
    reasons: list[str] = []
    clusters: list[dict[str, Any]] = []

    # ── 1. ОБЩИЙ ПРИВАТНЫЙ ФАНДЕР (Same-Funder Cluster) ──────────────────────
    by_funder: dict[str, list[str]] = {}
    for holder_a, funder_a in funder_pairs:
        if funder_a and funder_a not in pools_set:
            by_funder.setdefault(funder_a, []).append(holder_a)

    # Кандидаты-фандеры: финансировали 2+ топ-холдеров ИЛИ совпадают с девом/фандером дева
    suspect_funders = [
        f
        for f, ws in by_funder.items()
        if len(ws) >= 2 or (f and f in (creator, creator_funder) and len(ws) >= 1)
    ]
    if suspect_funders:
        eoa_map = await _batch_is_eoa(client, suspect_funders)

        async def _is_private_funder(f_addr: str) -> bool:
            if not eoa_map.get(f_addr, False):
                return False
            async with sem:
                txs = await _explorer_get(
                    client,
                    {"module": "account", "action": "txlist", "address": f_addr, "page": 1, "offset": 110, "sort": "desc"},
                )
            # Приватный фандер (<100 tx), не биржа и не массовый мост/релеер
            return isinstance(txs, list) and len(txs) < 100

        priv_flags = await asyncio.gather(*(_is_private_funder(f) for f in suspect_funders))
        for f_addr, is_priv in zip(suspect_funders, priv_flags):
            if not is_priv:
                continue
            ws = by_funder[f_addr]
            # Если совпал с creator_funder, учитываем связку с девом только если 2+ кошелька или дев сам держит
            if len(ws) < 2 and f_addr != creator:
                continue
            c_pct = sum(top_pct.get(w, 0.0) for w in ws)
            if c_pct >= 3.0:
                bundled_wallets.update(ws)
                if "1 фандер" not in reasons:
                    reasons.append("1 фандер")
                clusters.append({"kind": "same_funder", "funder": f_addr, "wallets": ws, "pct": round(c_pct, 1)})

    # ── 2. БАНДЛ В ОДНОМ БЛОКЕ НА СТАРТЕ + 3. ПРЯМОЙ EOA-СПЛИТ ──────────────
    if ttxs:
        first_blk_by_holder: dict[str, int] = {}
        holders_by_blk: dict[int, list[str]] = {}
        direct_senders: dict[str, set[str]] = {}
        min_trade_blk: int | None = None

        for tx in ttxs:
            frm = str(tx.get("from") or "").lower()
            to = str(tx.get("to") or "").lower()
            try:
                blk = int(tx.get("blockNumber") or 0)
            except Exception:
                blk = 0
            if blk > 0 and frm != ZERO_ADDR:
                if min_trade_blk is None or blk < min_trade_blk:
                    min_trade_blk = blk
            if to in top_set and to not in first_blk_by_holder and blk > 0:
                first_blk_by_holder[to] = blk
                holders_by_blk.setdefault(blk, []).append(to)
            if to in top_set and frm and frm not in pools_set and frm != to:
                direct_senders.setdefault(frm, set()).add(to)

        # 2a. Лаунч-блок бандл: 3+ топ-холдеров в одном блоке (или 2+ в первые 2 блока от запуска, >= 8%)
        for blk, ws in holders_by_blk.items():
            c_pct = sum(top_pct.get(w, 0.0) for w in ws)
            is_launch_blk = min_trade_blk is not None and (blk <= min_trade_blk + 2)
            if (len(ws) >= 3 and c_pct >= 7.0) or (is_launch_blk and len(ws) >= 2 and c_pct >= 8.0):
                bundled_wallets.update(ws)
                if "1 блок" not in reasons:
                    reasons.append("1 блок")
                clusters.append({"kind": "same_block", "block": blk, "wallets": ws, "pct": round(c_pct, 1)})

        # 3a. Прямой EOA-сплит: один живой кошелёк (НЕ роутер/пул!) раскидал токены на 2+ топ-холдеров
        split_candidates = [frm for frm, tos in direct_senders.items() if len(tos) >= 2]
        if split_candidates:
            split_eoa = await _batch_is_eoa(client, split_candidates)
            for frm in split_candidates:
                if not split_eoa.get(frm, False):
                    continue
                ws = sorted(direct_senders[frm])
                c_pct = sum(top_pct.get(w, 0.0) for w in ws)
                if c_pct >= 4.0:
                    bundled_wallets.update(ws)
                    if "сплит" not in reasons:
                        reasons.append("сплит")
                    clusters.append({"kind": "direct_split", "sender": frm, "wallets": ws, "pct": round(c_pct, 1)})

    # ── 4. ФЕРМА ОДИНАКОВЫХ ДОЛЕЙ (3+ топ-кошелька с разбросом <=4%) ─────────
    significant = [(a, p) for a, p in people_top if p >= 1.0]
    used_farm: set[str] = set()
    for i, (a_i, p_i) in enumerate(significant):
        if a_i in used_farm:
            continue
        group = [a_i]
        for a_j, p_j in significant[i + 1 :]:
            if a_j not in used_farm and abs(p_j - p_i) / max(p_i, 0.01) <= 0.04:
                group.append(a_j)
        if len(group) >= 3:
            c_pct = sum(top_pct.get(w, 0.0) for w in group)
            if c_pct >= 6.0:
                used_farm.update(group)
                bundled_wallets.update(group)
                if "ферма" not in reasons:
                    reasons.append("ферма")
                clusters.append({"kind": "equal_farm", "wallets": group, "pct": round(c_pct, 1)})

    total_bundle_pct = round(sum(top_pct.get(w, 0.0) for w in bundled_wallets), 1)
    return {
        "pct": total_bundle_pct,
        "wallets": len(bundled_wallets),
        "reasons": reasons[:3],
        "clusters": clusters[:4],
    }
