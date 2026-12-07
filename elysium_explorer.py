from __future__ import annotations

import asyncio
import logging
import random
import time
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
    "0x0000000000000000000000000000000000000002",
}

# Системные протокольные деплоеры/мостовые фабрики Elysium (не считать приватными фандерами/мем-фабриками)
PROTOCOL_BRIDGE_DEPLOYERS = {
    "0xea8c30de0ba0c2eaee942afce77530e06c5f233d",  # Kinetiq/Elysium Bridge Relayer
}
NON_LAUNCHPAD_FACTORIES = {
    "0xc1fefd7e93115b280a036484a4988feb3a254160",  # Bridge BeaconProxy Factory
    "0x4e59b44847b379578588920ca78fbf26c0b4956c",  # Nick's CREATE2 Universal Deployer
}
KNOWN_MEME_LAUNCHPAD_FACTORIES = {
    "0x38d3ef3a06d18fa3286fb5deafe611be725fcd15",
    "0xcde2fffa95c9543dec0dceddfe8d1182ecee438f",
    "0x935569ac33b370c39a0100c9f9f60b19340cb27d",
}

# Модульный глобальный троттлинг Explorer API (ленивая привязка к loop для полной совместимости с Python 3.9)
_EXPLORER_LOOP_STATE: dict[int, tuple[asyncio.Semaphore, asyncio.Lock]] = {}
_EXPLORER_LAST_REQ_MONO: float = 0.0
_EXPLORER_MIN_INTERVAL: float = 0.12


def _get_explorer_primitives() -> tuple[asyncio.Semaphore, asyncio.Lock]:
    loop = asyncio.get_running_loop()
    lid = id(loop)
    pair = _EXPLORER_LOOP_STATE.get(lid)
    if pair is None:
        if len(_EXPLORER_LOOP_STATE) > 4:
            _EXPLORER_LOOP_STATE.clear()
        pair = (asyncio.Semaphore(4), asyncio.Lock())
        _EXPLORER_LOOP_STATE[lid] = pair
    return pair


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        if val is None or val == "":
            return default
        return int(val)
    except (TypeError, ValueError):
        return default


async def _explorer_get_raw(
    client: httpx.AsyncClient,
    params: dict[str, Any],
    timeout: float = 10.0,
    max_retries: int = 2,
) -> dict[str, Any] | None:
    """
    Общий троттленный GET к Elysium Explorer API (глобальный семафор + rate-spacing + retry при 429/rate-limit).
    Возвращает сырой JSON dict (или None при сбое).
    """
    global _EXPLORER_LAST_REQ_MONO
    sem, rate_lock = _get_explorer_primitives()

    for attempt in range(max_retries + 1):
        async with sem:
            async with rate_lock:
                now_m = time.monotonic()
                wait_gap = _EXPLORER_MIN_INTERVAL - (now_m - _EXPLORER_LAST_REQ_MONO)
                if wait_gap > 0:
                    await asyncio.sleep(wait_gap)
                _EXPLORER_LAST_REQ_MONO = time.monotonic()
            try:
                r = await client.get(ELYSIUM_EXPLORER_API, params=params, timeout=timeout)
                if r.status_code == 429 or r.status_code >= 500:
                    if attempt < max_retries:
                        await asyncio.sleep((0.8 * (attempt + 1)) + random.uniform(0.05, 0.25))
                        continue
                    logger.warning(
                        "Elysium Explorer HTTP %d (%s) после %d попыток",
                        r.status_code,
                        params.get("action"),
                        attempt + 1,
                    )
                    return None
                if r.status_code != 200:
                    return None
                data = r.json()
                if not isinstance(data, dict):
                    return None
                res_str = str(data.get("result") or "").lower()
                msg_str = str(data.get("message") or "").lower()
                is_rate_limited = data.get("status") == "0" and (
                    "rate limit" in res_str or "rate limit" in msg_str or "too many" in res_str
                )
                if is_rate_limited:
                    if attempt < max_retries:
                        await asyncio.sleep((0.9 * (attempt + 1)) + random.uniform(0.1, 0.35))
                        continue
                    logger.warning("Elysium Explorer rate limit (%s): %s", params.get("action"), data.get("result"))
                    return None
                return data
            except Exception as exc:
                if attempt < max_retries:
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                logger.debug("Elysium Explorer API error (%s): %s", params.get("action"), exc)
                return None
    return None


async def _explorer_get(client: httpx.AsyncClient, params: dict[str, Any]) -> Any:
    data = await _explorer_get_raw(client, params, timeout=10.0, max_retries=2)
    if not isinstance(data, dict):
        return None
    if data.get("status") == "1" or data.get("message") == "OK":
        return data.get("result")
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
            headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
            timeout=6.0,
        )
        if r.status_code != 200:
            return None
        payload = r.json()
        res = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(res, str) and res.startswith("0x") and len(res) == 66:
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
    через открытый Elysium Explorer API + fail-closed batch RPC eth_getCode.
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

    total_supply = _safe_int(supply_res, 0)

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
        dev_bal = _safe_int(dev_bal_res, 0)
        if total_supply > 0:
            creator_pct = dev_bal / total_supply * 100.0
        if isinstance(dev_tx_res, list):
            creator_txs = len(dev_tx_res)
            launchpad_targets = set(KNOWN_MEME_LAUNCHPAD_FACTORIES)
            if factory_addr.startswith("0x") and len(factory_addr) == 42 and factory_addr not in NON_LAUNCHPAD_FACTORIES:
                launchpad_targets.add(factory_addr)
            deploys_cnt = 0
            for tx in dev_tx_res:
                if not isinstance(tx, dict):
                    continue
                to_a = str(tx.get("to") or "").strip().lower()
                fr_a = str(tx.get("from") or "").strip().lower()
                ca_created = str(tx.get("contractAddress") or "").strip()
                is_err = str(tx.get("isError") or "0") != "0"
                # Считаем и прямые деплои (to == ""), и запуски через мем-фабрики Elysium
                if not is_err and fr_a == creator_addr:
                    if (not to_a and ca_created) or (to_a in launchpad_targets):
                        deploys_cnt += 1
                if not creator_funder:
                    val_wei = _safe_int(tx.get("value"), 0)
                    if to_a == creator_addr and fr_a and fr_a != creator_addr and val_wei > 0:
                        creator_funder = fr_a
                        creator_funder_eth = val_wei / 1e18
            creator_deploys = deploys_cnt

    # Шаг 3: классифицируем топ-25 холдеров одним fail-closed batch eth_getCode + пробиваем все топ-50 по базе FOMO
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
                if isinstance(h, dict) and h.get("TokenHolderAddress")
            ]
            if batch:
                r = await client.post(
                    ELYSIUM_RPC_URL,
                    json=batch,
                    headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
                    timeout=10.0,
                )
                if r.status_code == 200:
                    payload = r.json()
                    if isinstance(payload, list):
                        for item in payload:
                            if not isinstance(item, dict):
                                continue
                            # Fail-closed: доверяем только элементам с валидной строкой result (игнорируем error-объекты RPC)
                            res_code = item.get("result")
                            idx = item.get("id")
                            if isinstance(idx, int) and 0 <= idx < len(top25) and isinstance(res_code, str):
                                addr_k = str(top25[idx].get("TokenHolderAddress") or "").lower()
                                code_map[addr_k] = res_code.lower()
        except Exception as exc:
            logger.debug("Batch eth_getCode error: %s", exc)

    # Предподсчёт сожжённого сапплая для честного расчёта circulating % у живых холдеров
    burned_raw = 0
    for h in holders_raw:
        if not isinstance(h, dict):
            continue
        addr_b = str(h.get("TokenHolderAddress") or "").lower()
        if addr_b in BURN_ADDRESSES:
            burned_raw += _safe_int(h.get("TokenHolderQuantity"), 0)
    circ_supply = (total_supply - burned_raw) if (total_supply > 0 and 0 < burned_raw < int(total_supply * 0.99)) else total_supply

    burn_pct = 0.0
    pool_pct = 0.0
    contracts_top: list[tuple[str, float]] = []
    people_top: list[tuple[str, float]] = []
    fomo_holders: list[tuple[str, float]] = []
    fomo_holder_addrs: set[str] = set()

    for i, h in enumerate(holders_raw):
        if not isinstance(h, dict):
            continue
        addr = str(h.get("TokenHolderAddress") or "").lower()
        if not addr:
            continue
        qty = _safe_int(h.get("TokenHolderQuantity"), 0)
        pct_total = (qty / total_supply * 100.0) if total_supply > 0 else 0.0
        pct_circ = (qty / circ_supply * 100.0) if circ_supply > 0 else pct_total

        fomo_match = fomo_dir.lookup_wallet(addr) if fomo_dir is not None else None
        if fomo_match:
            fomo_holders.append((str(fomo_match["handle"]), pct_circ))
            fomo_holder_addrs.add(addr)

        if i < 25:
            if addr in BURN_ADDRESSES:
                burn_pct += pct_total
            elif addr in pools_set:
                pool_pct += pct_total
            elif fomo_match:
                # FOMO-кошельки (даже с EIP-7702 delegation) всегда считаем людьми
                people_top.append((addr, pct_circ))
            elif addr in code_map:
                code = code_map[addr]
                # EIP-7702 delegation bytecode начинается с 0xef0100 — это тоже EOA-кошелёк человека!
                is_eoa = (len(code) <= 2) or code.startswith("0xef0100")
                if is_eoa:
                    people_top.append((addr, pct_circ))
                else:
                    contracts_top.append((addr, pct_total))
            else:
                # Fail-closed: при сбое RPC не записываем неизвестный адрес в people_top (защита от контрактов/пулов)
                contracts_top.append((addr, pct_total))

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
        "fomo_holder_addrs": sorted(fomo_holder_addrs),
        "is_verified": is_verified,
        "is_proxy": is_proxy,
        "contract_name": contract_name,
        "owner": owner_addr,
        "owner_renounced": (owner_addr == ZERO_ADDR) if owner_addr is not None else None,
        "has_v4_lp_trap": has_v4_trap,
    }


async def _batch_is_eoa(client: httpx.AsyncClient, addrs: list[str]) -> dict[str, bool]:
    """Fail-closed batch eth_getCode с ретраем при RPC rate-limit (-32017 / 429): True ТОЛЬКО при валидном result."""
    clean = list(dict.fromkeys(a.lower() for a in addrs if a and a.lower().startswith("0x") and len(a) == 42))
    if not clean:
        return {}
    out: dict[str, bool] = {}
    for start in range(0, len(clean), 20):
        if start > 0:
            await asyncio.sleep(0.2)
        pending = clean[start : start + 20]
        for attempt in range(3):
            if not pending:
                break
            retry_next: list[str] = []
            try:
                batch = [
                    {"jsonrpc": "2.0", "id": i, "method": "eth_getCode", "params": [addr, "latest"]}
                    for i, addr in enumerate(pending)
                ]
                r = await client.post(
                    ELYSIUM_RPC_URL,
                    json=batch,
                    headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
                    timeout=8.0,
                )
                if r.status_code == 429 or r.status_code >= 500:
                    retry_next = list(pending)
                elif r.status_code == 200:
                    payload = r.json()
                    if isinstance(payload, list):
                        seen_ok: set[str] = set()
                        for item in payload:
                            if not isinstance(item, dict):
                                continue
                            idx = item.get("id")
                            res_code = item.get("result")
                            # Fail-closed: при error-ответе RPC или отсутствии result НЕ подставляем '0x'!
                            if isinstance(idx, int) and 0 <= idx < len(pending) and isinstance(res_code, str):
                                addr = pending[idx]
                                code = res_code.lower()
                                out[addr] = (len(code) <= 2) or code.startswith("0xef0100")
                                seen_ok.add(addr)
                        retry_next = [a for a in pending if a not in seen_ok]
                    else:
                        retry_next = list(pending)
            except Exception as exc:
                logger.debug("Batch _batch_is_eoa error: %s", exc)
                retry_next = list(pending)
            pending = retry_next
            if pending and attempt < 2:
                await asyncio.sleep(0.6 * (attempt + 1))
    return out


async def detect_elysium_bundles(
    client: httpx.AsyncClient,
    token_address: str,
    snap: dict[str, Any],
    pair_addresses: set[str] | None = None,
) -> dict[str, Any]:
    """
    Быстрый ($0, ~3–5 сек) ончейн-детектор скрытых бандлов и кластеров на Elysium:
    1) Общий приватный фандер (строго по реальному value>0, отсекая контракты-мосты и CEX/фаусеты).
    2) Лаунч-бандл в первых блоках старта (исключая минты ZERO_ADDR и органических FOMO-китов).
    3) Прямой EOA-сплит токенов (fail-closed проверка EOA, исключая пулы и Uniswap v4 PoolManager).
    4) Ферма одинаковых долей (с защитой от чистых 1–2% max-wallet монет и FOMO-китов).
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
    fomo_addrs = {str(a).lower() for a in (snap.get("fomo_holder_addrs") or []) if a}
    creator = str(snap.get("creator") or "").lower()
    creator_funder = str(snap.get("creator_funder") or "").lower()
    pools_set = {p.lower() for p in (pair_addresses or set()) if p}
    pools_set.add(V4_POOL_MANAGER)
    pools_set.update(BURN_ADDRESSES)

    # Параллельно тянем первые 100 трансферов токена и реального спонсора (value > 0) для топ-10 холдеров
    async def _fetch_first_funder(addr: str) -> tuple[str, str]:
        res = await _explorer_get(
            client,
            {"module": "account", "action": "txlist", "address": addr, "page": 1, "offset": 10, "sort": "asc"},
        )
        if isinstance(res, list) and res:
            for tx in res:
                if not isinstance(tx, dict):
                    continue
                fr = str(tx.get("from") or "").lower()
                to = str(tx.get("to") or "").lower()
                val = _safe_int(tx.get("value"), 0)
                if to == addr and fr and fr != addr and val > 0:
                    return addr, fr
        # НЕ откатываемся на 0-value res[0]['from'], чтобы не связывать чужие кошельки через релееры/аирдропы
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
        if funder_a and funder_a not in pools_set and funder_a not in PROTOCOL_BRIDGE_DEPLOYERS:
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
            if eoa_map.get(f_addr) is not True:
                return False
            txs = await _explorer_get(
                client,
                {"module": "account", "action": "txlist", "address": f_addr, "page": 1, "offset": 110, "sort": "desc"},
            )
            if not isinstance(txs, list) or len(txs) == 0 or len(txs) >= 100:
                return False
            # Отсекаем биржевые/мостовые/фаусетные EOA с рассылкой на 40+ разных получателей
            uniq_out = {
                str(tx.get("to") or "").lower()
                for tx in txs
                if isinstance(tx, dict)
                and str(tx.get("from") or "").lower() == f_addr
                and str(tx.get("to") or "")
            }
            return len(uniq_out) < 40

        priv_flags = await asyncio.gather(*(_is_private_funder(f) for f in suspect_funders))
        for f_addr, is_priv in zip(suspect_funders, priv_flags):
            if not is_priv:
                continue
            ws = by_funder[f_addr]
            c_pct = sum(top_pct.get(w, 0.0) for w in ws)
            # Если совпал с creator_funder — ловим также одиночного крупного инсайдера (>= 5% сапплая)!
            if len(ws) >= 2:
                if c_pct < 3.0:
                    continue
            elif f_addr == creator:
                if c_pct < 3.0:
                    continue
            elif f_addr == creator_funder:
                if c_pct < 5.0:
                    continue
            else:
                continue

            bundled_wallets.update(ws)
            if "1 фандер" not in reasons:
                reasons.append("1 фандер")
            clusters.append({"kind": "same_funder", "funder": f_addr, "wallets": ws, "pct": round(c_pct, 1)})

    # ── 2. БАНДЛ В ОДНОМ БЛОКЕ НА СТАРТЕ + 3. ПРЯМОЙ EOA-СПЛИТ ──────────────
    first_blk_by_holder: dict[str, int] = {}
    if ttxs:
        holders_by_blk: dict[int, list[str]] = {}
        direct_senders: dict[str, set[str]] = {}
        min_trade_blk: int | None = None

        for tx in ttxs:
            if not isinstance(tx, dict):
                continue
            frm = str(tx.get("from") or "").lower()
            to = str(tx.get("to") or "").lower()
            blk = _safe_int(tx.get("blockNumber"), 0)
            if blk <= 0:
                continue
            # Якорим min_trade_blk на первый не-минтовый перевод реальному покупателю (не пулу/деву/бёрну)
            if frm != ZERO_ADDR and to not in pools_set and to != creator:
                if min_trade_blk is None or blk < min_trade_blk:
                    min_trade_blk = blk
            # Исключаем минт (frm == ZERO_ADDR) и верифицированных FOMO-китов из обвинений в same-block бандле
            if frm != ZERO_ADDR and to in top_set and to not in first_blk_by_holder:
                first_blk_by_holder[to] = blk
                if to not in fomo_addrs:
                    holders_by_blk.setdefault(blk, []).append(to)
            if to in top_set and frm and frm != ZERO_ADDR and frm not in pools_set and frm != to:
                direct_senders.setdefault(frm, set()).add(to)

        # 2a. Лаунч-блок бандл: СТРОГО в первые <=3 блока от начала торгов (не срабатывает на органических снайперов позже!)
        if min_trade_blk is not None:
            for blk, ws in holders_by_blk.items():
                if blk > min_trade_blk + 3:
                    continue
                c_pct = sum(top_pct.get(w, 0.0) for w in ws)
                if (len(ws) >= 3 and c_pct >= 7.0) or (len(ws) >= 2 and c_pct >= 8.0):
                    bundled_wallets.update(ws)
                    if "1 блок" not in reasons:
                        reasons.append("1 блок")
                    clusters.append({"kind": "same_block", "block": blk, "wallets": ws, "pct": round(c_pct, 1)})

        # 3a. Прямой EOA-сплит: один живой кошелёк (НЕ роутер/пул!) раскидал токены на 2+ топ-холдеров
        split_candidates = [frm for frm, tos in direct_senders.items() if len(tos) >= 2]
        if split_candidates:
            split_eoa = await _batch_is_eoa(client, split_candidates)
            for frm in split_candidates:
                if split_eoa.get(frm) is not True:
                    continue
                ws = sorted(direct_senders[frm])
                c_pct = sum(top_pct.get(w, 0.0) for w in ws)
                if c_pct >= 4.0:
                    bundled_wallets.update(ws)
                    if "сплит" not in reasons:
                        reasons.append("сплит")
                    clusters.append({"kind": "direct_split", "sender": frm, "wallets": ws, "pct": round(c_pct, 1)})

    # ── 4. ФЕРМА ОДИНАКОВЫХ ДОЛЕЙ (3+ не-FOMO кошелька с разбросом <=4% + защита от max-wallet) ─
    significant = [(a, p) for a, p in people_top if p >= 1.0 and a not in fomo_addrs]
    used_farm: set[str] = set()
    round_caps = (1.0, 2.0, 2.5, 3.0, 4.0, 5.0)
    for i, (a_i, p_i) in enumerate(significant):
        if a_i in used_farm:
            continue
        group = [a_i]
        for a_j, p_j in significant[i + 1 :]:
            if a_j not in used_farm and abs(p_j - p_i) / max(p_i, 0.01) <= 0.04:
                group.append(a_j)
        if len(group) >= 3:
            c_pct = sum(top_pct.get(w, 0.0) for w in group)
            if c_pct < 6.0:
                continue
            # Если доля похожа на стандартный max-wallet кап (ровно 1%/2%/2.5%/3%/5%),
            # требуем подтверждение по времени входа (хотя бы 2 кошелька зашли в окне <= 30 блоков)
            is_round_cap = any(abs(p_i - cap) <= 0.06 for cap in round_caps)
            if is_round_cap:
                grp_blks = sorted(first_blk_by_holder[w] for w in group if w in first_blk_by_holder)
                tight_entry = any(
                    (grp_blks[idx + 1] - grp_blks[idx]) <= 30
                    for idx in range(len(grp_blks) - 1)
                )
                if not tight_entry:
                    continue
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
