from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import Any

import httpx

from fomo_tracker import (
    ELYSIUM_RPC_URL,
    SAFE_LAUNCHPAD_IMPLEMENTATIONS,
    SAFE_V4_HOOKS,
    V4_INITIALIZE_TOPIC,
    FomoDirectory,
    _eth_get_code,
    _resolve_proxy_impl,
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
_EXPLORER_LOOP_STATE: dict[int, tuple[asyncio.Semaphore, asyncio.Lock, asyncio.Semaphore]] = {}
_EXPLORER_LAST_REQ_MONO: float = 0.0
_EXPLORER_MIN_INTERVAL: float = 0.16


def _get_explorer_primitives() -> tuple[asyncio.Semaphore, asyncio.Lock, asyncio.Semaphore]:
    loop = asyncio.get_running_loop()
    lid = id(loop)
    pair = _EXPLORER_LOOP_STATE.get(lid)
    if pair is None:
        if len(_EXPLORER_LOOP_STATE) > 4:
            _EXPLORER_LOOP_STATE.clear()
        pair = (asyncio.Semaphore(3), asyncio.Lock(), asyncio.Semaphore(1))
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
    sem, rate_lock, heavy_sem = _get_explorer_primitives()
    use_sem = heavy_sem if str(params.get("action") or "") == "txlistinternal" else sem

    for attempt in range(max_retries + 1):
        async with use_sem:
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


async def _eth_call_total_supply(client: httpx.AsyncClient, token_address: str) -> int:
    """Читает totalSupply() (selector 0x18160ddd) напрямую через RPC как фоллбэк к Explorer API."""
    try:
        r = await client.post(
            ELYSIUM_RPC_URL,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": token_address, "data": "0x18160ddd"}, "latest"],
            },
            headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
            timeout=6.0,
        )
        if r.status_code != 200:
            return 0
        payload = r.json()
        res = payload.get("result") if isinstance(payload, dict) else None
        if isinstance(res, str) and res.startswith("0x") and len(res) > 2:
            return int(res, 16)
    except Exception:
        pass
    return 0


async def _fetch_v4_pool_hook(
    client: httpx.AsyncClient,
    pool_id: str,
) -> tuple[str, int, list[str]]:
    """
    Читает событие PoolManager Initialize(poolId) на Elysium и декодирует нижние 14 бит адреса IHooks
    (по спецификации Uniswap v4 Hooks.sol). Канонические лаунчпад-хуки Elysium (SAFE_V4_HOOKS) считаются чистыми.
    """
    pid = (pool_id or "").strip().lower()
    if not (pid.startswith("0x") and len(pid) == 66):
        return "", 0, []
    logs = await _explorer_get(
        client,
        {
            "module": "logs",
            "action": "getLogs",
            "fromBlock": "0",
            "toBlock": "latest",
            "address": V4_POOL_MANAGER,
            "topic0": V4_INITIALIZE_TOPIC,
            "topic1": pid,
            "topic0_1_opr": "and",
        },
    )
    if not isinstance(logs, list) or not logs:
        return "", 0, []
    lg0 = logs[0] if isinstance(logs[0], dict) else {}
    data_hex = str(lg0.get("data") or "").removeprefix("0x")
    if len(data_hex) < 192:
        return "", 0, []
    hook_addr = "0x" + data_hex[128:192][-40:].lower()
    if hook_addr in SAFE_V4_HOOKS:
        return hook_addr, 0, []
    try:
        flags = int(hook_addr, 16) & 0x3FFF
    except ValueError:
        return "", 0, []
    risks: list[str] = []
    # Bits 2 & 3: AFTER_SWAP_RETURNS_DELTA (0x4) | BEFORE_SWAP_RETURNS_DELTA (0x8) -> скрытый налог / списание на свапе
    if flags & 0x000C:
        risks.append("налог/дельта свапа")
    # Bit 7: BEFORE_SWAP_FLAG (0x80) -> перехват / возможный блок продаж
    if flags & 0x0080:
        risks.append("контроль свапов")
    # Bits 0 & 9: AFTER_REMOVE_LIQUIDITY_RETURNS_DELTA (0x1) | BEFORE_REMOVE_LIQUIDITY (0x200) -> контроль LP
    if flags & 0x0201:
        risks.append("контроль LP")
    return hook_addr, flags, risks


async def fetch_elysium_deep_snapshot(
    client: httpx.AsyncClient,
    token_address: str,
    pair_addresses: set[str] | None = None,
    fomo_dir: FomoDirectory | None = None,
) -> dict[str, Any]:
    """
    Быстрый (1–2 сек) и честный ончейн-снимок сапплая и холдеров на Elysium:
    - единая шкала circulating supply для пулов, дева, контрактов и топ-40 холдеров;
    - fail-closed классификация топ-40 через _batch_is_eoa (с поддержкой EIP-7702);
    - разграничение стандартного лаунчпада и кастомного контракта/owner/proxy/LP-ловушки;
    - реальный статус дева (держит / продал всё / сжёг / не брал) + прямые переводы дева.
    """
    ca = token_address.lower()
    pools_set = {p.lower() for p in (pair_addresses or set()) if p}
    pools_set.add(V4_POOL_MANAGER)
    v4_pool_id = next((p for p in sorted(pools_set) if p.startswith("0x") and len(p) == 66), "")

    # Шаг 1: параллельно забираем создателя, сапплай, топ-50 холдеров, верификацию, owner, v4-ловушку и v4-хук пула
    creation_res, supply_res, holders_res, source_res, owner_addr, has_v4_trap, v4_hook_info = await asyncio.gather(
        _explorer_get(client, {"module": "contract", "action": "getcontractcreation", "contractaddresses": ca}),
        _explorer_get(client, {"module": "stats", "action": "tokensupply", "contractaddress": ca}),
        _explorer_get(client, {"module": "token", "action": "tokenholderlist", "contractaddress": ca, "page": 1, "offset": 50}),
        _explorer_get(client, {"module": "contract", "action": "getsourcecode", "address": ca}),
        _eth_call_owner(client, ca),
        check_elysium_v4_lp_trap(client, ca),
        _fetch_v4_pool_hook(client, v4_pool_id),
    )
    v4_hook_addr, v4_hook_flags, v4_hook_risks = v4_hook_info

    creator_addr = ""
    factory_addr = ""
    if isinstance(creation_res, list) and creation_res:
        c0 = creation_res[0] or {}
        creator_addr = str(c0.get("contractCreator") or "").lower()
        factory_addr = str(c0.get("contractFactory") or "").lower()

    total_supply = _safe_int(supply_res, 0)
    if total_supply <= 0:
        total_supply = await _eth_call_total_supply(client, ca)

    is_verified = False
    is_proxy = False
    contract_name = ""
    if isinstance(source_res, list) and source_res:
        s0 = source_res[0] or {}
        src = str(s0.get("SourceCode") or "").strip()
        is_verified = bool(src) and "not verified" not in str(s0.get("ABI") or "").lower()
        is_proxy = str(s0.get("Proxy") or "0") == "1"
        contract_name = str(s0.get("ContractName") or "").strip()

    is_launchpad = bool(factory_addr and factory_addr in KNOWN_MEME_LAUNCHPAD_FACTORIES)
    if not is_launchpad and not factory_addr:
        # Фоллбэк: если getcontractcreation не вернул фабрику, проверяем EIP-1167 шаблон каноничного лаунчпада
        tok_code = await _eth_get_code(client, ca, timeout=5.0)
        if tok_code and len(tok_code) > 2:
            impl_addr = await _resolve_proxy_impl(client, ca, tok_code)
            if impl_addr and impl_addr.lower() in SAFE_LAUNCHPAD_IMPLEMENTATIONS:
                is_launchpad = True

    is_custom_contract = bool(
        not is_launchpad and (creator_addr or factory_addr or is_verified or is_proxy or owner_addr)
    )
    has_v4_lp_trap = bool(has_v4_trap and not is_launchpad)
    has_active_owner = bool(owner_addr and owner_addr != ZERO_ADDR and not is_launchpad)
    has_upgradable_proxy = bool(is_proxy and not is_launchpad)

    # Единая шкала: считаем сожжённый сапплай (от total_supply) и живой circulating supply для всех долей
    holders_raw = holders_res if isinstance(holders_res, list) else []
    burned_raw = 0
    for h in holders_raw:
        if not isinstance(h, dict):
            continue
        addr_b = str(h.get("TokenHolderAddress") or "").lower()
        if addr_b in BURN_ADDRESSES:
            burned_raw += _safe_int(h.get("TokenHolderQuantity"), 0)
    has_meaningful_burn = bool(total_supply > 0 and 0 < burned_raw < int(total_supply * 0.99))
    circ_supply = (total_supply - burned_raw) if has_meaningful_burn else total_supply
    burn_pct = (burned_raw / total_supply * 100.0) if total_supply > 0 else 0.0

    # Шаг 2: если нашли дева — параллельно берём баланс, txlist и tokentx по этому токену (статус + переводы)
    creator_pct = 0.0
    creator_txs = 0
    creator_deploys = 0
    creator_funder = ""
    creator_funder_eth = 0.0
    dev_status = ""
    dev_direct_recipients: list[str] = []
    if creator_addr:
        dev_bal_res, dev_tx_res, dev_ttx_raw = await asyncio.gather(
            _explorer_get(client, {"module": "account", "action": "tokenbalance", "contractaddress": ca, "address": creator_addr}),
            _explorer_get(client, {"module": "account", "action": "txlist", "address": creator_addr, "page": 1, "offset": 50, "sort": "asc"}),
            _explorer_get_raw(
                client,
                {"module": "account", "action": "tokentx", "address": creator_addr, "contractaddress": ca, "page": 1, "offset": 25, "sort": "asc"},
            ),
        )
        dev_bal = _safe_int(dev_bal_res, 0)
        if circ_supply > 0:
            creator_pct = dev_bal / circ_supply * 100.0

        dev_ttx_list: list[dict[str, Any]] | None = None
        if isinstance(dev_ttx_raw, dict):
            raw_res = dev_ttx_raw.get("result")
            msg_l = str(dev_ttx_raw.get("message") or "").lower()
            if isinstance(raw_res, list) and (dev_ttx_raw.get("status") == "1" or "no transactions" in msg_l):
                dev_ttx_list = [x for x in raw_res if isinstance(x, dict)]

        if dev_ttx_list is not None:
            seen_direct: set[str] = set()
            for ttx in dev_ttx_list:
                fr_t = str(ttx.get("from") or "").lower()
                to_t = str(ttx.get("to") or "").lower()
                if (
                    fr_t == creator_addr
                    and to_t.startswith("0x")
                    and len(to_t) == 42
                    and to_t != creator_addr
                    and to_t not in pools_set
                    and to_t not in BURN_ADDRESSES
                    and to_t not in KNOWN_MEME_LAUNCHPAD_FACTORIES
                    and to_t not in seen_direct
                ):
                    seen_direct.add(to_t)
                    dev_direct_recipients.append(to_t)

        if creator_pct >= 0.05:
            dev_status = "держит"
        elif dev_ttx_list is not None:
            if not dev_ttx_list:
                dev_status = "не брал"
            else:
                out_tos = [
                    str(tx.get("to") or "").lower()
                    for tx in dev_ttx_list
                    if str(tx.get("from") or "").lower() == creator_addr
                ]
                in_from_zero = sum(
                    _safe_int(tx.get("value"), 0)
                    for tx in dev_ttx_list
                    if str(tx.get("from") or "").lower() == ZERO_ADDR
                    and str(tx.get("to") or "").lower() == creator_addr
                )
                if out_tos and len(dev_ttx_list) < 25 and all(t in BURN_ADDRESSES for t in out_tos):
                    dev_status = "сжёг"
                elif (
                    out_tos
                    and len(dev_ttx_list) < 25
                    and total_supply > 0
                    and in_from_zero >= int(total_supply * 0.90)
                    and all(t in pools_set for t in out_tos)
                ):
                    dev_status = "в пул"
                else:
                    dev_status = "продал всё"

        if isinstance(dev_tx_res, list):
            creator_txs = len(dev_tx_res)
            launchpad_targets = set(KNOWN_MEME_LAUNCHPAD_FACTORIES)
            if factory_addr.startswith("0x") and len(factory_addr) == 42 and factory_addr not in NON_LAUNCHPAD_FACTORIES:
                launchpad_targets.add(factory_addr)
            deploy_hashes: set[str] = set()
            deploy_kw = ("create", "deploy", "launch", "new", "mint", "init")
            for tx in dev_tx_res:
                if not isinstance(tx, dict):
                    continue
                to_a = str(tx.get("to") or "").strip().lower()
                fr_a = str(tx.get("from") or "").strip().lower()
                ca_created = str(tx.get("contractAddress") or "").strip()
                fn_low = str(tx.get("functionName") or "").strip().lower()
                tx_h = str(tx.get("hash") or "").strip().lower()
                is_err = str(tx.get("isError") or "0") != "0"
                # Считаем прямые деплои (to == "") и реальные запуски через фабрики (исключая claim/swap с известным fn)
                if not is_err and fr_a == creator_addr:
                    is_direct_deploy = bool(not to_a and ca_created)
                    is_factory_deploy = bool(
                        to_a in launchpad_targets
                        and (not fn_low or any(kw in fn_low for kw in deploy_kw))
                    )
                    if is_direct_deploy or is_factory_deploy:
                        deploy_hashes.add(tx_h or f"{len(deploy_hashes)}")
                if not is_err and not creator_funder:
                    val_wei = _safe_int(tx.get("value"), 0)
                    if to_a == creator_addr and fr_a and fr_a != creator_addr and val_wei > 0:
                        creator_funder = fr_a
                        creator_funder_eth = val_wei / 1e18
            creator_deploys = len(deploy_hashes)

    # Шаг 3: пробиваем все топ-50 по базе FOMO и fail-closed классифицируем топ-40 через _batch_is_eoa
    fomo_holders: list[tuple[str, float]] = []
    fomo_holder_addrs: set[str] = set()
    parsed_holders: list[tuple[str, float]] = []
    for h in holders_raw:
        if not isinstance(h, dict):
            continue
        addr = str(h.get("TokenHolderAddress") or "").lower()
        if not addr:
            continue
        qty = _safe_int(h.get("TokenHolderQuantity"), 0)
        pct_circ = (qty / circ_supply * 100.0) if circ_supply > 0 else 0.0
        parsed_holders.append((addr, pct_circ))

        fomo_match = fomo_dir.lookup_wallet(addr) if fomo_dir is not None else None
        if fomo_match:
            fomo_holders.append((str(fomo_match["handle"]), pct_circ))
            fomo_holder_addrs.add(addr)

    top40 = parsed_holders[:40]
    need_code_check = [
        addr
        for addr, _ in top40
        if addr not in BURN_ADDRESSES and addr not in pools_set and addr not in fomo_holder_addrs
    ]
    eoa_map = await _batch_is_eoa(client, need_code_check)

    pool_pct = 0.0
    contracts_top: list[tuple[str, float]] = []
    people_top: list[tuple[str, float]] = []

    for addr, pct_circ in top40:
        if addr in BURN_ADDRESSES:
            continue
        if addr in pools_set:
            pool_pct += pct_circ
        elif addr in fomo_holder_addrs:
            # FOMO-кошельки (даже с EIP-7702 delegation) всегда считаем людьми
            people_top.append((addr, pct_circ))
        elif eoa_map.get(addr) is True:
            people_top.append((addr, pct_circ))
        else:
            # Fail-closed: контракты и неразрешённые из-за сбоя RPC адреса не загрязняют people_top
            contracts_top.append((addr, pct_circ))

    top1_addr = people_top[0][0] if people_top else ""
    top1_pct = people_top[0][1] if people_top else 0.0
    contracts_total_pct = sum(p for _, p in contracts_top)

    return {
        "ok": bool(holders_raw or creator_addr or total_supply),
        "creator": creator_addr,
        "factory": factory_addr,
        "creator_pct": creator_pct,
        "creator_txs": creator_txs,
        "creator_deploys": creator_deploys,
        "creator_funder": creator_funder,
        "creator_funder_eth": creator_funder_eth,
        "dev_status": dev_status,
        "dev_direct_recipients": dev_direct_recipients[:10],
        "total_supply": total_supply,
        "circ_supply": circ_supply,
        "holders_fetched": len(holders_raw),
        "burn_pct": burn_pct,
        "pool_pct": pool_pct,
        "top1_addr": top1_addr,
        "top1_pct": top1_pct,
        "contracts_top": contracts_top[:5],
        "contracts_total_pct": contracts_total_pct,
        "people_top": people_top[:12],
        "people_top10_pct": sum(p for _, p in people_top[:10]),
        "fomo_holders": fomo_holders[:8],
        "fomo_holder_addrs": sorted(fomo_holder_addrs),
        "is_verified": is_verified,
        "is_proxy": is_proxy,
        "contract_name": contract_name,
        "owner": owner_addr,
        "owner_renounced": (owner_addr == ZERO_ADDR) if owner_addr is not None else None,
        "is_launchpad": is_launchpad,
        "is_custom_contract": is_custom_contract,
        "has_v4_lp_trap": has_v4_lp_trap,
        "has_active_owner": has_active_owner,
        "has_upgradable_proxy": has_upgradable_proxy,
        "v4_hook_addr": v4_hook_addr,
        "v4_hook_flags": v4_hook_flags,
        "v4_hook_risks": v4_hook_risks,
        "has_custom_v4_hook": bool(v4_hook_risks and not is_launchpad),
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
    empty: dict[str, Any] = {
        "pct": 0.0,
        "wallets": 0,
        "reasons": [],
        "clusters": [],
        "fresh_pct": 0.0,
        "fresh_wallets": 0,
        "early_insiders_pct": 0.0,
        "early_insiders_cnt": 0,
    }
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

    # Фаза A: параллельно тянем первые 100 трансферов токена и обычный txlist (value > 0 + tx_count для Fresh %) для топ-10 холдеров
    async def _fetch_funder_txlist(addr: str) -> tuple[str, str, int]:
        res = await _explorer_get(
            client,
            {"module": "account", "action": "txlist", "address": addr, "page": 1, "offset": 10, "sort": "asc"},
        )
        tx_cnt = len(res) if isinstance(res, list) else 0
        if isinstance(res, list) and res:
            for tx in res:
                if not isinstance(tx, dict):
                    continue
                if str(tx.get("isError") or "0") != "0":
                    continue
                fr = str(tx.get("from") or "").lower()
                to = str(tx.get("to") or "").lower()
                val = _safe_int(tx.get("value"), 0)
                if to == addr and fr and fr != addr and val > 0:
                    return addr, fr, tx_cnt
        return addr, "", tx_cnt

    ttx_task = _explorer_get(
        client,
        {"module": "account", "action": "tokentx", "contractaddress": ca, "page": 1, "offset": 100, "sort": "asc"},
    )
    funder_tasks = [_fetch_funder_txlist(a) for a, _ in people_top[:10]]
    results = await asyncio.gather(ttx_task, *funder_tasks)
    ttxs = results[0] if isinstance(results[0], list) else []
    funder_triples: list[tuple[str, str, int]] = list(results[1:])  # type: ignore[arg-type]

    # Свежие одноразовые кошельки в Топ-10 (1..5 tx в истории сети, без FOMO и без EIP-7702 с tx_cnt==0)
    fresh_list = [
        holder_a
        for holder_a, _, tx_cnt in funder_triples
        if holder_a not in fomo_addrs and holder_a != creator and 1 <= tx_cnt <= 5
    ]
    fresh_pct = round(sum(top_pct.get(w, 0.0) for w in fresh_list), 1)
    fresh_wallets = len(fresh_list)

    # Фаза B: последовательный фоллбэк txlistinternal (без пересечения с txlist — защита от rate-limit Blockscout!)
    # Ловит EIP-7702 и Disperse-фандинг для кошельков, у которых в обычном txlist нет входящего native value > 0
    resolved_pairs: list[tuple[str, str]] = []
    internal_checked = 0
    for holder_a, funder_a, _ in funder_triples:
        if not funder_a and internal_checked < 4:
            if internal_checked > 0:
                await asyncio.sleep(0.45)
            internal_checked += 1
            raw_i = await _explorer_get_raw(
                client,
                {"module": "account", "action": "txlistinternal", "address": holder_a, "page": 1, "offset": 10, "sort": "asc"},
                timeout=6.0,
                max_retries=1,
            )
            ires = raw_i.get("result") if (isinstance(raw_i, dict) and (raw_i.get("status") == "1" or raw_i.get("message") == "OK")) else None
            if isinstance(ires, list) and ires:
                for itx in ires:
                    if not isinstance(itx, dict) or str(itx.get("isError") or "0") != "0":
                        continue
                    fr = str(itx.get("from") or "").lower()
                    to = str(itx.get("to") or "").lower()
                    val = _safe_int(itx.get("value"), 0)
                    if to == holder_a and fr and fr != holder_a and val > 0:
                        funder_a = fr
                        break
        resolved_pairs.append((holder_a, funder_a))
    funder_pairs = resolved_pairs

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

    # ── 2. БАНДЛ В ОДНОМ БЛОКЕ НА СТАРТЕ + 3. ПРЯМОЙ EOA-СПЛИТ + РАННИЕ ИНСАЙДЕРЫ (2м) ─
    first_blk_by_holder: dict[str, int] = {}
    first_ts_by_holder: dict[str, int] = {}
    first_trade_ts: int | None = None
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
            ts_tx = _safe_int(tx.get("timeStamp"), 0)
            if blk <= 0:
                continue
            # Якорим min_trade_blk / first_trade_ts на первый не-минтовый перевод реальному покупателю
            if frm != ZERO_ADDR and to not in pools_set and to != creator:
                if min_trade_blk is None or blk < min_trade_blk:
                    min_trade_blk = blk
                if ts_tx > 0 and (first_trade_ts is None or ts_tx < first_trade_ts):
                    first_trade_ts = ts_tx
            # Исключаем минт (frm == ZERO_ADDR) и верифицированных FOMO-китов из обвинений в same-block бандле
            if frm != ZERO_ADDR and to in top_set and to not in first_blk_by_holder:
                first_blk_by_holder[to] = blk
                if ts_tx > 0:
                    first_ts_by_holder[to] = ts_tx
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

    # 3b. Прямой перевод от дева на топ-холдера (ловит сброс сапплая на бёрнер, даже если перевод был позже первых 100 tx!)
    if creator:
        dev_to_top_set = {
            str(w).lower()
            for w in (snap.get("dev_direct_recipients") or [])
            if str(w).lower() in top_set and str(w).lower() != creator
        }
        if ttxs:
            for tx in ttxs:
                if not isinstance(tx, dict):
                    continue
                if str(tx.get("from") or "").lower() == creator:
                    dst_w = str(tx.get("to") or "").lower()
                    if dst_w in top_set and dst_w != creator:
                        dev_to_top_set.add(dst_w)
        dev_to_top = sorted(dev_to_top_set)
        if dev_to_top:
            c_pct = sum(top_pct.get(w, 0.0) for w in dev_to_top)
            if (len(dev_to_top) >= 2 and c_pct >= 3.0) or (len(dev_to_top) == 1 and c_pct >= 5.0):
                bundled_wallets.update(dev_to_top)
                if "от дева" not in reasons:
                    reasons.append("от дева")
                clusters.append({"kind": "dev_transfer", "sender": creator, "wallets": dev_to_top, "pct": round(c_pct, 1)})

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

    early_insiders = (
        [
            w
            for w, ts_w in first_ts_by_holder.items()
            if w not in fomo_addrs and w != creator and ts_w <= first_trade_ts + 120
        ]
        if first_trade_ts is not None
        else []
    )
    early_insiders_pct = round(sum(top_pct.get(w, 0.0) for w in early_insiders), 1)
    early_insiders_cnt = len(early_insiders)

    total_bundle_pct = round(sum(top_pct.get(w, 0.0) for w in bundled_wallets), 1)
    return {
        "pct": total_bundle_pct,
        "wallets": len(bundled_wallets),
        "reasons": reasons[:3],
        "clusters": clusters[:4],
        "fresh_pct": fresh_pct,
        "fresh_wallets": fresh_wallets,
        "early_insiders_pct": early_insiders_pct,
        "early_insiders_cnt": early_insiders_cnt,
    }
