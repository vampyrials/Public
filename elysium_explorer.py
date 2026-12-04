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
        "people_top": people_top[:10],
        "people_top10_pct": sum(p for _, p in people_top[:10]),
        "fomo_holders": fomo_holders[:8],
        "is_verified": is_verified,
        "is_proxy": is_proxy,
        "contract_name": contract_name,
        "owner": owner_addr,
        "owner_renounced": (owner_addr == ZERO_ADDR) if owner_addr is not None else None,
        "has_v4_lp_trap": has_v4_trap,
    }
