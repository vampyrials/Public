from __future__ import annotations

from datetime import datetime
import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Any

import httpx

from fomo_tracker import (
    V4_POOL_MANAGER_ADDR,
    _parse_hex_uint,
    clean_fomo_kols_data,
    is_ignored_token,
)

logger = logging.getLogger("hex-oracle")

ELYSIUM_EXPLORER_API = "https://elysium.kinetiq.xyz/explorer/api"
ELYSIUM_RPC_URL = "https://rpc.elysium.kinetiq.xyz"
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO_TOPIC = "0x" + ("0" * 64)

V4_POOL_MANAGER = V4_POOL_MANAGER_ADDR

IGNORED_PROTOCOL_DEPLOYERS: set[str] = {
    "0xea8c30de0ba0c2eaee942afce77530e06c5f233d",  # Kinetiq / Elysium Bridge Relayer
}

IGNORED_FACTORIES: set[str] = {
    "0xc1fefd7e93115b280a036484a4988feb3a254160",  # Bridge BeaconProxy Factory
    "0x4e59b44847b379578588920ca78fbf26c0b4956c",  # Nick's CREATE2 Universal Deployer
}

BURN_AND_SYSTEM_ADDRS = {
    "0x0000000000000000000000000000000000000000",
    "0x000000000000000000000000000000000000dead",
    "0x0000000000000000000000000000000000000001",
    "0x0000000000000000000000000000000000000002",
    "0x4200000000000000000000000000000000000006",  # WETH
    V4_POOL_MANAGER,
}

_SOL_B58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_SOL_IGNORED_DEV_ADDRS = {
    "11111111111111111111111111111111",
    "1nc1nerator11111111111111111111111111111111",
    "1111111111111111111111111111111111111111111",
    "6ef8rrecthr5dkzon8nwu78hrvfckubj14m5ubewf6p",
    "39azuyfwpz3vhgkcf3vchuwbpurdchrxjwvowf5jujjg",
    "ce6tqqehc9p8ketsn6jsjhk7utzk7nasjjnr7xxxp9f1",
    "pammbay6oceh9fjkbrhgp5d4bd4swpmswmn52fmfxea",
    "5q544fkrfoe6tsebd7s8emxgtjyakttvhaw5q5pge4j1",
    "675kpx9mhtjs2zt1qfr1nyhuzelxfqm9h24wfsut1mp8",
    "cpmmoo8l3f4nbtegbeckvnunggl7h1zpdthkxqb5qkp1c",
    "gpmzbsm2ggvtkhjirzegfmfoaz8ur2x7f4v8vhtvxfbl",
    "lbuzkhrxpf3xupbcjp4yztkglccjhztsdm9yuvapwxo",
    "eo7wjkq67rjjqszxs6z3ykapzy3emj6xy8x5eqvn5uab",
    "whirlbmiicvdio4qvufm5kag6ct8vwpyzgff3uctycc",
}

SOL_WINNER_MIN_PEAK_MCAP = 300_000.0
SOL_WINNER_MIN_PEAK_MULT = 4.0
SOL_WINNER_MIN_LIVE_LIQ = 20_000.0


def _decode_abi_string(hex_res: str) -> str:
    """Декодирует ABI-строку (dynamic string или bytes32) из ответа eth_call symbol()."""
    if not isinstance(hex_res, str) or not hex_res.startswith("0x") or len(hex_res) <= 2:
        return ""
    body = hex_res[2:]
    try:
        raw = bytes.fromhex(body)
    except ValueError:
        return ""
    if len(raw) == 32:
        return raw.rstrip(b"\x00").decode("utf-8", errors="ignore").strip()
    if len(raw) >= 64:
        try:
            offset = int.from_bytes(raw[0:32], "big")
            if offset + 32 <= len(raw):
                ln = int.from_bytes(raw[offset : offset + 32], "big")
                if 0 < ln <= 128 and offset + 32 + ln <= len(raw):
                    return raw[offset + 32 : offset + 32 + ln].decode("utf-8", errors="ignore").strip()
        except Exception:
            pass
    return ""


class AlphaHunter:
    """
    Движок опережающей альфы для Elysium ($0, открытый Explorer API + RPC):
    1. SHADOW SMART: анализирует ранних покупателей ракет (2.5x+ или свежих $400K+ при >=2x),
       находит скрытые EOA-кошельки вне базы FOMO, которые засветились на 3+ ракетах подряд,
       проверяет человеческий ритм (fail-closed) и отслеживает их новые покупки в реальном времени.
    2. WINNER DEV RADAR: запоминает создателей успешных токенов (4x+ или свежих $400K+ при >=2x)
       без протокольных мостов/фабрик и параллельно ловит их новые ERC-20 деплои.
    """

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.winner_devs: dict[str, dict[str, Any]] = {}
        self.sol_winner_devs: dict[str, dict[str, Any]] = {}
        self.evm_winner_devs: dict[str, dict[str, Any]] = {}
        self.rugger_devs: dict[str, dict[str, Any]] = {}
        self.known_factories: set[str] = set()
        self.early_candidates: dict[str, dict[str, Any]] = {}
        self.shadow_wallets: dict[str, dict[str, Any]] = {}
        self.analyzed_winners: dict[str, float] = {}
        self.alerted_dev_deploys: dict[str, float] = {}
        self.sol_early_candidates: dict[str, dict[str, Any]] = {}
        self.sol_shadow_wallets: dict[str, dict[str, Any]] = {}
        self.sol_shadow_stats: dict[str, dict[str, Any]] = {}
        self.sol_analyzed_winners: dict[str, float] = {}
        self.evm_early_candidates: dict[str, dict[str, Any]] = {}
        self.evm_analyzed_winners: dict[str, float] = {}
        self._last_dev_poll_mono: float = 0.0
        self._last_gt_trending_mono: float = -1800.0
        self._last_sol_gt_trending_mono: float = -1800.0
        self._last_evm_gt_trending_mono: float = -1800.0
        self._dev_poll_cursor: int = 0
        self._analyze_lock: asyncio.Lock | None = None
        self._analyze_lock_loop_id: int | None = None
        self._sol_analyze_lock: asyncio.Lock | None = None
        self._sol_analyze_lock_loop_id: int | None = None
        self._evm_analyze_lock: asyncio.Lock | None = None
        self._evm_analyze_lock_loop_id: int | None = None
        self.load()

    def _get_analyze_lock(self) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        if self._analyze_lock is None or self._analyze_lock_loop_id != loop_id:
            self._analyze_lock = asyncio.Lock()
            self._analyze_lock_loop_id = loop_id
        return self._analyze_lock

    def _get_sol_analyze_lock(self) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        if self._sol_analyze_lock is None or self._sol_analyze_lock_loop_id != loop_id:
            self._sol_analyze_lock = asyncio.Lock()
            self._sol_analyze_lock_loop_id = loop_id
        return self._sol_analyze_lock

    def _get_evm_analyze_lock(self) -> asyncio.Lock:
        loop_id = id(asyncio.get_running_loop())
        if self._evm_analyze_lock is None or self._evm_analyze_lock_loop_id != loop_id:
            self._evm_analyze_lock = asyncio.Lock()
            self._evm_analyze_lock_loop_id = loop_id
        return self._evm_analyze_lock

    def load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                loaded_ruggers: dict[str, dict[str, Any]] = {}
                for k, v in (raw.get("rugger_devs") or {}).items():
                    if not isinstance(v, dict):
                        continue
                    k_low = str(k).lower()
                    raw_w = str(v.get("raw_wallet") or k).strip()
                    is_evm_r = (
                        k_low.startswith("0x")
                        and len(k_low) == 42
                        and k_low not in IGNORED_PROTOCOL_DEPLOYERS
                        and k_low not in IGNORED_FACTORIES
                        and k_low not in BURN_AND_SYSTEM_ADDRS
                    )
                    is_sol_r = bool(_SOL_B58_RE.match(raw_w) and k_low not in _SOL_IGNORED_DEV_ADDRS)
                    if is_evm_r or is_sol_r:
                        loaded_ruggers[k_low] = dict(v)
                self.rugger_devs = loaded_ruggers
                raw_winners = raw.get("winner_devs") or {}
                cleaned_winners: dict[str, dict[str, Any]] = {}
                pruned_winners = 0
                for k, v in raw_winners.items():
                    if not isinstance(v, dict):
                        continue
                    k_low = str(k).lower()
                    if (
                        k_low in IGNORED_PROTOCOL_DEPLOYERS
                        or is_ignored_token(str(v.get("token_address") or ""), str(v.get("symbol") or ""))
                        or k_low in self.rugger_devs
                    ):
                        pruned_winners += 1
                        continue
                    pm = float(v.get("peak_mult") or 0.0)
                    if 0.0 < pm < 2.0:
                        pruned_winners += 1
                        continue
                    cleaned_winners[k_low] = dict(v)
                self.winner_devs = cleaned_winners
                cleaned_sol_winners: dict[str, dict[str, Any]] = {}
                for k, v in (raw.get("sol_winner_devs") or {}).items():
                    if not isinstance(v, dict):
                        continue
                    k_low = str(k).lower()
                    raw_w = str(v.get("raw_wallet") or k).strip()
                    if (
                        _SOL_B58_RE.match(raw_w)
                        and k_low not in _SOL_IGNORED_DEV_ADDRS
                        and k_low not in self.rugger_devs
                    ):
                        cleaned_sol_winners[k_low] = dict(v)
                self.sol_winner_devs = cleaned_sol_winners
                cleaned_evm_winners: dict[str, dict[str, Any]] = {}
                for k, v in (raw.get("evm_winner_devs") or {}).items():
                    if not isinstance(v, dict):
                        continue
                    k_low = str(k).lower()
                    if (
                        k_low.startswith("0x")
                        and len(k_low) == 42
                        and k_low not in BURN_AND_SYSTEM_ADDRS
                        and k_low not in IGNORED_PROTOCOL_DEPLOYERS
                        and k_low not in IGNORED_FACTORIES
                        and k_low not in self.rugger_devs
                    ):
                        cleaned_evm_winners[k_low] = dict(v)
                self.evm_winner_devs = cleaned_evm_winners
                self.known_factories = {
                    str(x).lower()
                    for x in (raw.get("known_factories") or [])
                    if str(x).lower().startswith("0x") and str(x).lower() not in IGNORED_FACTORIES
                }
                self.early_candidates = {
                    str(k).lower(): dict(v)
                    for k, v in (raw.get("early_candidates") or {}).items()
                    if isinstance(v, dict) and str(k).lower() not in BURN_AND_SYSTEM_ADDRS
                }
                self.shadow_wallets = {
                    str(k).lower(): dict(v)
                    for k, v in (raw.get("shadow_wallets") or {}).items()
                    if isinstance(v, dict) and str(k).lower() not in BURN_AND_SYSTEM_ADDRS
                }
                self.analyzed_winners = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("analyzed_winners") or {}).items()
                }
                self.alerted_dev_deploys = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("alerted_dev_deploys") or {}).items()
                }
                self.sol_shadow_stats = {
                    str(k).lower(): dict(v)
                    for k, v in (raw.get("sol_shadow_stats") or {}).items()
                    if isinstance(v, dict)
                }
                cleaned_sol_cands: dict[str, dict[str, Any]] = {}
                for k, v in (raw.get("sol_early_candidates") or {}).items():
                    if not isinstance(v, dict):
                        continue
                    addr = str(v.get("raw_wallet") or v.get("raw_address") or v.get("address") or k).strip()
                    if (
                        not addr
                        or (addr == addr.lower() and not addr.startswith("0x"))
                        or not _SOL_B58_RE.match(addr)
                        or addr.lower() in _SOL_IGNORED_DEV_ADDRS
                        or self.is_shadow_pruned(addr)
                    ):
                        continue
                    v_copy = dict(v)
                    v_copy["raw_wallet"] = addr
                    cleaned_sol_cands[addr] = v_copy
                self.sol_early_candidates = cleaned_sol_cands

                cleaned_sol_shadows: dict[str, dict[str, Any]] = {}
                for k, v in (raw.get("sol_shadow_wallets") or {}).items():
                    if not isinstance(v, dict):
                        continue
                    addr = str(v.get("raw_wallet") or v.get("raw_address") or v.get("address") or k).strip()
                    if (
                        not addr
                        or (addr == addr.lower() and not addr.startswith("0x"))
                        or not _SOL_B58_RE.match(addr)
                        or addr.lower() in _SOL_IGNORED_DEV_ADDRS
                        or self.is_shadow_pruned(addr)
                    ):
                        continue
                    v_copy = dict(v)
                    v_copy["raw_wallet"] = addr
                    cleaned_sol_shadows[addr] = v_copy
                self.sol_shadow_wallets = cleaned_sol_shadows
                self.sol_analyzed_winners = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("sol_analyzed_winners") or {}).items()
                }
                self.evm_early_candidates = {
                    str(k).lower(): dict(v)
                    for k, v in (raw.get("evm_early_candidates") or {}).items()
                    if isinstance(v, dict)
                    and str(k).lower().startswith("0x")
                    and len(str(k).lower()) == 42
                    and str(k).lower() not in BURN_AND_SYSTEM_ADDRS
                    and not self.is_shadow_pruned(str(k))
                }
                self.evm_analyzed_winners = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("evm_analyzed_winners") or {}).items()
                }
                logger.info(
                    "🕵️ Загружен AlphaHunter: %d Shadow EVM / %d Shadow SOL, %d Winner-девов, %d кандидатов",
                    len(self.shadow_wallets),
                    len(self.sol_shadow_wallets),
                    len(self.winner_devs),
                    len(self.early_candidates) + len(self.sol_early_candidates),
                )
                if pruned_winners > 0:
                    logger.info("🧹 AlphaHunter самоочистка: удалено %d устаревших/рагер записей из winner_devs", pruned_winners)
                    self.save()
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s", self.state_path, exc)

    def save(self, force: bool = False) -> None:
        now_m = time.monotonic()
        last_m = float(getattr(self, "_last_save_mono", 0.0))
        if not force and last_m > 0.0 and (now_m - last_m) < 4.0:
            self._dirty = True
            return
        try:
            now_ts = time.time()
            # Ограничиваем размеры, чтобы JSON оставался лёгким на GitHub; rejected_bot вытесняем первыми!
            if len(self.early_candidates) > 600:
                non_bots = [
                    (k, v) for k, v in self.early_candidates.items() if not v.get("rejected_bot")
                ]
                bots = [
                    (k, v) for k, v in self.early_candidates.items() if v.get("rejected_bot")
                ]
                non_bots.sort(
                    key=lambda kv: (len(kv[1].get("wins") or []), float(kv[1].get("updated_at") or 0.0)),
                    reverse=True,
                )
                bots.sort(key=lambda kv: float(kv[1].get("updated_at") or 0.0), reverse=True)
                # Оставляем максимум 100 rejected_bot для кэша отказов и до 400 живых кандидатов
                kept_bots = bots[:100]
                kept_non_bots = non_bots[: max(0, 500 - len(kept_bots))]
                self.early_candidates = dict(kept_non_bots + kept_bots)
            if len(self.shadow_wallets) > 100:
                sorted_s = sorted(
                    self.shadow_wallets.items(),
                    key=lambda kv: (len(kv[1].get("wins") or []), float(kv[1].get("promoted_at") or 0.0)),
                    reverse=True,
                )
                self.shadow_wallets = dict(sorted_s[:100])
            if len(self.winner_devs) > 80:
                sorted_d = sorted(
                    self.winner_devs.items(),
                    key=lambda kv: float(kv[1].get("added_at") or 0.0),
                    reverse=True,
                )
                self.winner_devs = dict(sorted_d[:80])
            if len(self.sol_winner_devs) > 80:
                sorted_sd = sorted(
                    self.sol_winner_devs.items(),
                    key=lambda kv: float(kv[1].get("added_at") or 0.0),
                    reverse=True,
                )
                self.sol_winner_devs = dict(sorted_sd[:80])
            if len(self.evm_winner_devs) > 80:
                sorted_ed = sorted(
                    self.evm_winner_devs.items(),
                    key=lambda kv: float(kv[1].get("added_at") or 0.0),
                    reverse=True,
                )
                self.evm_winner_devs = dict(sorted_ed[:80])
            for k in [k for k, ts in self.alerted_dev_deploys.items() if now_ts - ts > 7 * 86400.0]:
                self.alerted_dev_deploys.pop(k, None)
            # Пруним analyzed_winners старше 30 дней и ограничиваем 500 записями
            for k in [k for k, ts in self.analyzed_winners.items() if now_ts - ts > 30 * 86400.0]:
                self.analyzed_winners.pop(k, None)
            if len(self.analyzed_winners) > 500:
                sorted_aw = sorted(self.analyzed_winners.items(), key=lambda kv: kv[1], reverse=True)
                self.analyzed_winners = dict(sorted_aw[:500])

            if len(self.rugger_devs) > 300:
                sorted_r = sorted(
                    self.rugger_devs.items(),
                    key=lambda kv: (int((kv[1] or {}).get("count") or 0), float((kv[1] or {}).get("updated_at") or 0.0)),
                    reverse=True,
                )
                self.rugger_devs = dict(sorted_r[:300])

            if len(self.sol_early_candidates) > 500:
                sol_non_bots = [
                    (k, v) for k, v in self.sol_early_candidates.items() if not v.get("rejected_bot")
                ]
                sol_bots = [
                    (k, v) for k, v in self.sol_early_candidates.items() if v.get("rejected_bot")
                ]
                sol_non_bots.sort(
                    key=lambda kv: (len(kv[1].get("wins") or []), float(kv[1].get("updated_at") or 0.0)),
                    reverse=True,
                )
                sol_bots.sort(key=lambda kv: float(kv[1].get("updated_at") or 0.0), reverse=True)
                kept_sb = sol_bots[:80]
                kept_sn = sol_non_bots[: max(0, 500 - len(kept_sb))]
                self.sol_early_candidates = dict(kept_sn + kept_sb)
            if len(self.sol_shadow_wallets) > 100:
                sorted_ss = sorted(
                    self.sol_shadow_wallets.items(),
                    key=lambda kv: (len(kv[1].get("wins") or []), float(kv[1].get("promoted_at") or 0.0)),
                    reverse=True,
                )
                self.sol_shadow_wallets = dict(sorted_ss[:100])
            if len(self.sol_shadow_stats) > 500:
                sorted_st = sorted(
                    self.sol_shadow_stats.items(),
                    key=lambda kv: (1 if (kv[1] or {}).get("pruned") else 0, float((kv[1] or {}).get("updated_at") or 0.0)),
                    reverse=True,
                )
                self.sol_shadow_stats = dict(sorted_st[:500])
            for k in [k for k, ts in self.sol_analyzed_winners.items() if now_ts - ts > 30 * 86400.0]:
                self.sol_analyzed_winners.pop(k, None)
            if len(self.sol_analyzed_winners) > 400:
                sorted_saw = sorted(self.sol_analyzed_winners.items(), key=lambda kv: kv[1], reverse=True)
                self.sol_analyzed_winners = dict(sorted_saw[:400])
            if len(self.evm_early_candidates) > 800:
                sorted_eec = sorted(
                    self.evm_early_candidates.items(),
                    key=lambda kv: (len(kv[1].get("wins") or []), float(kv[1].get("updated_at") or 0.0)),
                    reverse=True,
                )
                self.evm_early_candidates = dict(sorted_eec[:800])
            for k in [k for k, ts in self.evm_analyzed_winners.items() if now_ts - ts > 30 * 86400.0]:
                self.evm_analyzed_winners.pop(k, None)
            if len(self.evm_analyzed_winners) > 500:
                sorted_eaw = sorted(self.evm_analyzed_winners.items(), key=lambda kv: kv[1], reverse=True)
                self.evm_analyzed_winners = dict(sorted_eaw[:500])

            tmp = self.state_path.with_suffix(".tmp")
            payload = {
                "winner_devs": self.winner_devs,
                "sol_winner_devs": self.sol_winner_devs,
                "evm_winner_devs": self.evm_winner_devs,
                "rugger_devs": self.rugger_devs,
                "known_factories": sorted(f for f in self.known_factories if f not in IGNORED_FACTORIES),
                "early_candidates": self.early_candidates,
                "shadow_wallets": self.shadow_wallets,
                "analyzed_winners": self.analyzed_winners,
                "alerted_dev_deploys": self.alerted_dev_deploys,
                "sol_early_candidates": self.sol_early_candidates,
                "sol_shadow_wallets": self.sol_shadow_wallets,
                "sol_shadow_stats": self.sol_shadow_stats,
                "sol_analyzed_winners": self.sol_analyzed_winners,
                "evm_early_candidates": self.evm_early_candidates,
                "evm_analyzed_winners": self.evm_analyzed_winners,
                "saved_at": int(now_ts),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self.state_path)
            self._last_save_mono = time.monotonic()
            self._dirty = False
        except Exception as exc:
            logger.debug("Ошибка сохранения %s: %s", self.state_path, exc)

    def flush_if_dirty(self) -> None:
        if getattr(self, "_dirty", False):
            self.save(force=True)

    def shadow_wallet_set(self) -> set[str]:
        return set(self.shadow_wallets.keys())

    def lookup_shadow(self, wallet: str) -> dict[str, Any] | None:
        return self.shadow_wallets.get(wallet.lower())

    async def _explorer_get(self, client: httpx.AsyncClient, params: dict[str, Any]) -> Any:
        # Elysium explorer is retired (v10); kept as a no-op stub for backward test compatibility.
        _ = (client, params)
        return None

    async def _batch_is_eoa(self, client: httpx.AsyncClient, addrs: list[str]) -> dict[str, bool]:
        """Fail-closed batch eth_getCode с мягким pacing и ретраем при RPC rate-limit (-32017 / 429)."""
        clean = list(dict.fromkeys(a.lower() for a in addrs if a.startswith("0x") and len(a) == 42))
        if not clean:
            return {}
        out: dict[str, bool] = {}
        chunk_size = 20
        for i in range(0, len(clean), chunk_size):
            if i > 0:
                await asyncio.sleep(0.2)
            pending = clean[i : i + chunk_size]
            for attempt in range(3):
                if not pending:
                    break
                batch = [
                    {"jsonrpc": "2.0", "id": idx + 1, "method": "eth_getCode", "params": [a, "latest"]}
                    for idx, a in enumerate(pending)
                ]
                retry_next: list[str] = []
                try:
                    r = await client.post(
                        ELYSIUM_RPC_URL,
                        json=batch,
                        headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
                        timeout=12.0,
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
                                # Fail-closed: игнорируем error-ответы RPC без строкового result!
                                res_code = item.get("result")
                                rid = item.get("id")
                                if isinstance(rid, int) and 1 <= rid <= len(pending) and isinstance(res_code, str):
                                    addr = pending[rid - 1]
                                    code = res_code.lower()
                                    out[addr] = (len(code) <= 2) or code.startswith("0xef0100")
                                    seen_ok.add(addr)
                            retry_next = [a for a in pending if a not in seen_ok]
                        else:
                            retry_next = list(pending)
                except Exception:
                    retry_next = list(pending)
                pending = retry_next
                if pending and attempt < 2:
                    await asyncio.sleep(0.6 * (attempt + 1))
        return out

    async def _is_human_cadence(self, client: httpx.AsyncClient, wallet: str) -> bool | None:
        """
        Fail-closed анти-бот фильтр: проверяет последние 50 tx кошелька.
        Возвращает None при сбое Explorer API (не банить человека навсегда!),
        False только при подтверждённой бот-частоте (>=40 tx за <6ч или >=25 tx за <2ч).
        """
        res = await self._explorer_get(
            client,
            {
                "module": "account",
                "action": "txlist",
                "address": wallet,
                "page": 1,
                "offset": 50,
                "sort": "desc",
            },
        )
        if not isinstance(res, dict):
            return None
        status = str(res.get("status") or "")
        msg = str(res.get("message") or "").lower()
        txs = res.get("result")
        if status != "1":
            if "no transactions found" in msg:
                return True
            return None
        if not isinstance(txs, list):
            return None
        if len(txs) < 25:
            return True
        try:
            newest = int(txs[0].get("timeStamp") or 0)
            oldest = int(txs[-1].get("timeStamp") or 0)
            if newest <= 0 or oldest <= 0:
                return None
            span_s = max(0, newest - oldest)
            if len(txs) >= 40 and span_s < 6 * 3600:
                return False
            if len(txs) >= 25 and span_s < 2 * 3600:
                return False
            return True
        except Exception:
            return None

    async def analyze_winner_token(
        self,
        client: httpx.AsyncClient,
        token_address: str,
        symbol: str,
        peak_mcap: float,
        peak_mult: float,
        fomo_dir: Any = None,
        on_winner_analyzed: Any = None,
    ) -> dict[str, Any]:
        """
        Разбирает токен-победитель на Elysium:
        - отсекает стейблкоины/мостовые/инфра-токены и зрелые 1x монеты;
        - запоминает его дева (если >= 4x или свежий запуск >= $400K при >= 2x);
        - находит ранних EOA-покупателей вне FOMO и повышает повторяющихся в SHADOW SMART.
        """
        ca = token_address.lower()
        if not ca.startswith("0x") or len(ca) != 42:
            return {"skipped": True}
        if is_ignored_token(ca, symbol):
            return {"skipped": True}
        # Жёсткий порог реального роста: не впускаем зрелые 1x монеты, стейблы и $500M+ мажоры
        if peak_mult < 2.0 or peak_mcap > 500_000_000.0:
            return {"skipped": True}
        if peak_mult < 2.5 and peak_mcap < 400_000.0:
            return {"skipped": True}

        already_dev_recorded = any(
            str(d.get("token_address") or "").lower() == ca for d in self.winner_devs.values()
        )
        dev_only_upgrade = (
            ca in self.analyzed_winners
            and not already_dev_recorded
            and peak_mult >= 4.0
        )
        if ca in self.analyzed_winners and not dev_only_upgrade:
            return {"skipped": True}

        async with self._get_analyze_lock():
            already_dev_recorded = any(
                str(d.get("token_address") or "").lower() == ca for d in self.winner_devs.values()
            )
            dev_only_upgrade = (
                ca in self.analyzed_winners
                and not already_dev_recorded
                and peak_mult >= 4.0
            )
            if ca in self.analyzed_winners and not dev_only_upgrade:
                return {"skipped": True}

            if dev_only_upgrade:
                creation_res = await self._explorer_get(
                    client,
                    {"module": "contract", "action": "getcontractcreation", "contractaddresses": ca},
                )
                tx_res = None
                holders_res = None
            else:
                creation_res, tx_res, holders_res = await asyncio.gather(
                    self._explorer_get(
                        client,
                        {"module": "contract", "action": "getcontractcreation", "contractaddresses": ca},
                    ),
                    self._explorer_get(
                        client,
                        {
                            "module": "account",
                            "action": "tokentx",
                            "contractaddress": ca,
                            "page": 1,
                            "offset": 150,
                            "sort": "asc",
                        },
                    ),
                    self._explorer_get(
                        client,
                        {
                            "module": "token",
                            "action": "tokenholderlist",
                            "contractaddress": ca,
                            "page": 1,
                            "offset": 50,
                        },
                    ),
                    return_exceptions=True,
                )

            got_creation = isinstance(creation_res, dict) and isinstance(creation_res.get("result"), list) and bool(creation_res["result"])
            got_txs = isinstance(tx_res, dict) and isinstance(tx_res.get("result"), list) and bool(tx_res["result"])
            # НЕ помечаем токен проанализированным при полном отказе Explorer API!
            if not got_creation and not got_txs:
                return {"skipped": True, "api_error": True}

            creator = ""
            factory = ""
            creation_ts = 0
            if got_creation:
                c0 = creation_res["result"][0] or {}
                creator = str(c0.get("contractCreator") or "").lower()
                factory = str(c0.get("contractFactory") or "").lower()
                try:
                    creation_ts = int(c0.get("timestamp") or 0)
                except Exception:
                    creation_ts = 0
                if factory.startswith("0x") and len(factory) == 42 and factory not in IGNORED_FACTORIES:
                    self.known_factories.add(factory)

            top_holders: set[str] = set()
            if isinstance(holders_res, dict) and isinstance(holders_res.get("result"), list):
                for h in holders_res["result"]:
                    if not isinstance(h, dict):
                        continue
                    ha = str(h.get("TokenHolderAddress") or "").lower()
                    if ha.startswith("0x") and len(ha) == 42:
                        top_holders.add(ha)

            # Собираем ранних получателей токена из первых 150 ненулевых трансферов (первые ~30 мин жизни)
            early_order: list[str] = []
            seen_early: set[str] = set()
            first_ts: int | None = None
            excluded_early = (
                set(BURN_AND_SYSTEM_ADDRS)
                | IGNORED_PROTOCOL_DEPLOYERS
                | IGNORED_FACTORIES
                | {ca, creator, factory}
            )
            if got_txs:
                for tx in tx_res["result"]:
                    if not isinstance(tx, dict):
                        continue
                    try:
                        ts = int(tx.get("timeStamp") or 0)
                    except Exception:
                        ts = 0
                    if ts > 0 and first_ts is None:
                        first_ts = ts
                    if first_ts and ts > 0 and (ts - first_ts) > 1800:
                        break
                    try:
                        raw_val = int(tx.get("value") or 0)
                    except Exception:
                        raw_val = 0
                    if raw_val <= 0:
                        continue
                    to_addr = str(tx.get("to") or "").lower()
                    if (
                        not to_addr.startswith("0x")
                        or len(to_addr) != 42
                        or to_addr in excluded_early
                        or to_addr in seen_early
                    ):
                        continue
                    seen_early.add(to_addr)
                    early_order.append(to_addr)

            # Проверяем EOA fail-closed одним батчем (включая creator)
            to_check = list(early_order[:45])
            if creator.startswith("0x") and len(creator) == 42:
                to_check.append(creator)
            is_eoa_map = await self._batch_is_eoa(client, to_check)

            now_ts = int(time.time())
            launch_ref_ts = creation_ts or (first_ts or 0)
            is_fresh_launch = bool(launch_ref_ts > 0 and (now_ts - launch_ref_ts) <= 7 * 86400)

            added_dev = False
            qualifies_dev = (peak_mult >= 4.0) or (peak_mcap >= 400_000.0 and peak_mult >= 2.0 and is_fresh_launch)
            if (
                creator
                and creator not in BURN_AND_SYSTEM_ADDRS
                and creator not in IGNORED_PROTOCOL_DEPLOYERS
                and factory not in IGNORED_FACTORIES
                and is_eoa_map.get(creator) is True
                and qualifies_dev
            ):
                prev_d = self.winner_devs.get(creator)
                if not prev_d or peak_mcap > float(prev_d.get("peak_mcap") or 0.0):
                    self.winner_devs[creator] = {
                        "symbol": symbol,
                        "token_address": ca,
                        "peak_mcap": round(peak_mcap, 1),
                        "peak_mult": round(peak_mult, 2),
                        "factory": factory if factory not in IGNORED_FACTORIES else "",
                        "added_at": now_ts,
                    }
                    added_dev = True

            promoted_shadows: list[str] = []
            if not dev_only_upgrade and got_txs:
                # Берём максимум 20 ранних EOA (строго fail-closed is_eoa_map.get(a) is True)
                early_eoas = [a for a in early_order[:45] if is_eoa_map.get(a) is True]
                early_eoas.sort(key=lambda a: (0 if a in top_holders else 1))
                early_eoas = early_eoas[:20]

                win_entry = {
                    "symbol": symbol,
                    "token_address": ca,
                    "peak_mult": round(peak_mult, 2),
                    "peak_mcap": round(peak_mcap, 1),
                }

                for w in early_eoas:
                    # Нам нужны СКРЫТЫЕ кошельки вне базы FOMO
                    if fomo_dir is not None and fomo_dir.lookup_wallet(w):
                        continue
                    cand = self.early_candidates.setdefault(w, {"wins": [], "updated_at": now_ts})
                    # Помним и уважаем rejected_bot: не тратим Explorer-вызовы и не повышаем отклонённых ботов
                    if cand.get("rejected_bot"):
                        continue
                    wins = cand.setdefault("wins", [])
                    if any(str(x.get("token_address") or "").lower() == ca for x in wins):
                        continue
                    wins.append(win_entry)
                    cand["updated_at"] = now_ts

                    if len(wins) >= 2:
                        if w not in self.shadow_wallets:
                            is_human = await self._is_human_cadence(client, w)
                            if is_human is None:
                                continue
                            if not is_human or await self._is_fast_scalper(client, w):
                                cand["rejected_bot"] = True
                                continue
                            promoted_shadows.append(w)
                        self.shadow_wallets[w] = {
                            "wins": list(wins[-6:]),
                            "promoted_at": now_ts,
                        }

            self.analyzed_winners[ca] = time.time()
            self.save()
            if on_winner_analyzed is not None and creator and not dev_only_upgrade and got_txs:
                early_list = [a for a in early_order[:25] if is_eoa_map.get(a) is True]
                try:
                    on_winner_analyzed("elysium", creator, ca, symbol, early_list, peak_mcap, peak_mult)
                except TypeError:
                    try:
                        on_winner_analyzed("elysium", creator, ca, symbol, early_list)
                    except Exception as exc:
                        logger.debug("on_winner_analyzed elysium error: %s", exc)
                except Exception as exc:
                    logger.debug("on_winner_analyzed elysium error: %s", exc)
            if added_dev or promoted_shadows:
                logger.info(
                    "🕵️ AlphaHunter разобрал $%s (%.1fx, $%.0f): dev_added=%s, новых Shadow=%d (всего Shadow=%d, Devs=%d)",
                    symbol,
                    peak_mult,
                    peak_mcap,
                    added_dev,
                    len(promoted_shadows),
                    len(self.shadow_wallets),
                    len(self.winner_devs),
                )
            return {"added_dev": added_dev, "promoted_shadows": promoted_shadows}

    async def _verify_erc20_token(self, client: httpx.AsyncClient, addr: str) -> tuple[bool, str]:
        """Одним batch eth_call (totalSupply + symbol) проверяет, что контракт — живой ERC-20 и не стейбл/инфра."""
        ca = addr.lower()
        if not ca.startswith("0x") or len(ca) != 42 or is_ignored_token(ca):
            return False, ""
        batch = [
            {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": ca, "data": "0x18160ddd"}, "latest"]},
            {"jsonrpc": "2.0", "id": 2, "method": "eth_call", "params": [{"to": ca, "data": "0x95d89b41"}, "latest"]},
        ]
        try:
            r = await client.post(
                ELYSIUM_RPC_URL,
                json=batch,
                headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
                timeout=8.0,
            )
            if r.status_code != 200:
                return False, ""
            payload = r.json()
            if not isinstance(payload, list):
                return False, ""
            by_id = {item.get("id"): item.get("result") for item in payload if isinstance(item, dict)}
            sup_raw = _parse_hex_uint(by_id.get(1))
            sym = _decode_abi_string(str(by_id.get(2) or ""))
            if sup_raw is None or sup_raw <= 0:
                return False, sym
            if is_ignored_token(ca, sym):
                return False, sym
            return True, sym
        except Exception:
            return False, ""

    async def _extract_minted_token_from_tx(self, client: httpx.AsyncClient, tx_hash: str) -> str | None:
        try:
            r = await client.post(
                ELYSIUM_RPC_URL,
                json={"jsonrpc": "2.0", "id": 1, "method": "eth_getTransactionReceipt", "params": [tx_hash]},
                headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
                timeout=10.0,
            )
            if r.status_code != 200:
                return None
            payload = r.json()
            rcpt = payload.get("result") if isinstance(payload, dict) else None
            if not isinstance(rcpt, dict):
                return None
            c_addr = str(rcpt.get("contractAddress") or "").lower()
            if (
                c_addr.startswith("0x")
                and len(c_addr) == 42
                and c_addr not in BURN_AND_SYSTEM_ADDRS
                and not is_ignored_token(c_addr)
            ):
                return c_addr
            for lg in rcpt.get("logs") or []:
                if not isinstance(lg, dict):
                    continue
                topics = lg.get("topics") or []
                # Строго len(topics) == 3 (ERC-20 Transfer(0x0, to, amount)), НЕ 4-topic ERC-721 LP NFT!
                if (
                    len(topics) == 3
                    and str(topics[0]).lower() == ERC20_TRANSFER_TOPIC
                    and str(topics[1]).lower() == ZERO_TOPIC
                ):
                    amt = _parse_hex_uint(lg.get("data"))
                    if amt is None or amt <= 0:
                        continue
                    addr = str(lg.get("address") or "").lower()
                    if (
                        addr.startswith("0x")
                        and len(addr) == 42
                        and addr not in BURN_AND_SYSTEM_ADDRS
                        and not is_ignored_token(addr)
                    ):
                        return addr
        except Exception:
            pass
        return None

    async def _is_fast_scalper(self, client: httpx.AsyncClient, wallet: str) -> bool:
        """Отсекает микро-скальпер ботов, которые массово покупают и льют токены за <15 минут (3+ быстрых флипа)."""
        res = await self._explorer_get(
            client,
            {
                "module": "account",
                "action": "tokentx",
                "address": wallet,
                "page": 1,
                "offset": 20,
                "sort": "desc",
            },
        )
        txs = res.get("result") if isinstance(res, dict) else None
        if not isinstance(txs, list) or not txs:
            return False
        w_low = wallet.lower()
        by_tok: dict[str, list[tuple[int, str]]] = {}
        for tx in txs:
            if not isinstance(tx, dict):
                continue
            ca = str(tx.get("contractAddress") or "").lower()
            try:
                ts = int(tx.get("timeStamp") or 0)
            except Exception:
                ts = 0
            if not ca or ts <= 0:
                continue
            direction = "B" if str(tx.get("to") or "").lower() == w_low else "S"
            by_tok.setdefault(ca, []).append((ts, direction))
        fast_flips = 0
        for evs in by_tok.values():
            buys = [ts for ts, d in evs if d == "B"]
            sells = [ts for ts, d in evs if d == "S"]
            if buys and sells:
                min_b = min(buys)
                if any(0 <= (s - min_b) <= 900 for s in sells):
                    fast_flips += 1
        return fast_flips >= 3

    async def poll_winner_dev_launches(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        """Раз в 60 сек ПАРАЛЛЕЛЬНО проверяет до 16 Winner-девов (offset=15) на новые верифицированные ERC-20 деплои."""
        if not self.winner_devs:
            return []
        now_mono = time.monotonic()
        if now_mono - self._last_dev_poll_mono < 30.0:
            return []
        self._last_dev_poll_mono = now_mono

        devs_list = [
            (d, m)
            for d, m in self.winner_devs.items()
            if d not in IGNORED_PROTOCOL_DEPLOYERS
            and not is_ignored_token(str(m.get("token_address") or ""), str(m.get("symbol") or ""))
        ]
        if not devs_list:
            return []

        batch_size = min(16, len(devs_list))
        start = self._dev_poll_cursor % len(devs_list)
        selected = [devs_list[(start + i) % len(devs_list)] for i in range(batch_size)]
        self._dev_poll_cursor = (start + batch_size) % len(devs_list)

        known_prev_tokens = {
            str(m.get("token_address") or "").lower()
            for m in self.winner_devs.values()
            if m.get("token_address")
        }
        now_ts = time.time()

        async def _scan_one_dev(dev_addr: str, meta: dict[str, Any]) -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            res = await self._explorer_get(
                client,
                {
                    "module": "account",
                    "action": "txlist",
                    "address": dev_addr,
                    "page": 1,
                    "offset": 15,
                    "sort": "desc",
                },
            )
            txs = res.get("result") if isinstance(res, dict) else None
            if not isinstance(txs, list):
                return found

            prev_token = str(meta.get("token_address") or "").lower()
            dev_factory = str(meta.get("factory") or "").lower()
            seen_in_dev: set[str] = set()

            for tx in txs:
                if not isinstance(tx, dict):
                    continue
                if str(tx.get("isError") or "0") != "0":
                    continue
                if str(tx.get("from") or "").lower() != dev_addr:
                    continue
                try:
                    tx_ts = int(tx.get("timeStamp") or 0)
                except Exception:
                    tx_ts = 0
                # Ловим только свежие деплои за последние 2 часа
                if tx_ts <= 0 or (now_ts - tx_ts) > 7200.0:
                    continue

                tx_hash = str(tx.get("hash") or "").lower()
                to_addr = str(tx.get("to") or "").lower()
                direct_ca = str(tx.get("contractAddress") or "").lower()

                if to_addr in IGNORED_FACTORIES:
                    continue

                new_ca: str | None = None
                if not to_addr and direct_ca.startswith("0x") and len(direct_ca) == 42:
                    new_ca = direct_ca
                elif to_addr and (
                    (dev_factory and to_addr == dev_factory and dev_factory not in IGNORED_FACTORIES)
                    or (to_addr in self.known_factories and to_addr not in IGNORED_FACTORIES)
                ):
                    new_ca = await self._extract_minted_token_from_tx(client, tx_hash)

                if (
                    not new_ca
                    or new_ca == prev_token
                    or new_ca in known_prev_tokens
                    or new_ca in self.analyzed_winners
                    or new_ca in self.alerted_dev_deploys
                    or new_ca in seen_in_dev
                    or is_ignored_token(new_ca)
                ):
                    continue

                # Проверяем через RPC, что это реальный ERC-20 с ненулевым totalSupply и не стейбл/инфра
                is_erc20, tok_sym = await self._verify_erc20_token(client, new_ca)
                if not is_erc20:
                    continue

                seen_in_dev.add(new_ca)
                found.append(
                    {
                        "dev_addr": dev_addr,
                        "prev_symbol": str(meta.get("symbol") or "TOKEN"),
                        "prev_mcap": float(meta.get("peak_mcap") or 0.0),
                        "prev_mult": float(meta.get("peak_mult") or 0.0),
                        "new_token_address": new_ca,
                        "new_symbol": tok_sym,
                        "tx_hash": tx_hash,
                    }
                )
            return found

        per_dev_results = await asyncio.gather(
            *(_scan_one_dev(d, m) for d, m in selected),
            return_exceptions=True,
        )

        launches: list[dict[str, Any]] = []
        dirty = False
        for item_list in per_dev_results:
            if not isinstance(item_list, list):
                continue
            for launch in item_list:
                new_ca = str(launch["new_token_address"]).lower()
                if new_ca in self.alerted_dev_deploys:
                    continue
                self.alerted_dev_deploys[new_ca] = now_ts
                dirty = True
                launches.append(launch)

        if dirty:
            self.save()
        return launches

    def record_rugger_dev(
        self,
        creator_wallet: str,
        token_address: str,
        symbol: str,
        reason: str = "rug",
    ) -> int:
        """
        Запоминает дева-рагера в локальный ЧС (дедупликация по CA токена, EVM и Solana).
        Игнорирует фабрики, мосты, AMM и системные адреса. Возвращает число рагов этого дева.
        """
        cw_raw = str(creator_wallet or "").strip()
        ca_raw = str(token_address or "").strip()
        cw = cw_raw.lower()
        ca = ca_raw.lower()
        is_evm = cw.startswith("0x") and len(cw) == 42 and ca.startswith("0x")
        is_sol = bool(_SOL_B58_RE.match(cw_raw) and _SOL_B58_RE.match(ca_raw))
        if not (is_evm or is_sol):
            return 0
        if is_evm and (
            cw in BURN_AND_SYSTEM_ADDRS
            or cw in IGNORED_PROTOCOL_DEPLOYERS
            or cw in IGNORED_FACTORIES
            or cw in self.known_factories
        ):
            return 0
        if is_sol and cw in _SOL_IGNORED_DEV_ADDRS:
            return 0
        now_ts = time.time()
        rec = self.rugger_devs.setdefault(
            cw,
            {
                "rugs": [],
                "count": 0,
                "updated_at": now_ts,
                "raw_wallet": cw_raw,
                "chain": "solana" if is_sol else "elysium",
            },
        )
        if not rec.get("raw_wallet"):
            rec["raw_wallet"] = cw_raw
        if not rec.get("chain"):
            rec["chain"] = "solana" if is_sol else "elysium"
        rugs = [x for x in (rec.get("rugs") or []) if isinstance(x, dict)]
        if any(str(x.get("ca") or "").lower() == ca for x in rugs):
            return int(rec.get("count") or len(rugs))
        rugs.append({"ca": ca, "symbol": str(symbol or "TOKEN")[:16], "reason": str(reason or "rug")[:24], "ts": int(now_ts)})
        rec["rugs"] = rugs[-12:]
        rec["count"] = len(rugs)
        rec["updated_at"] = now_ts
        if rec["count"] >= 2:
            logger.info("🚨 Серийный рагер-дев в ЧС: %s (%d рагов, последний $%s · %s)", cw_raw[:10], rec["count"], symbol, reason)
        self.winner_devs.pop(cw, None)
        if not is_sol:
            self.evm_winner_devs.pop(cw, None)
        else:
            self.sol_winner_devs.pop(cw, None)
        self.save()
        return int(rec["count"])

    def record_winner_dev(
        self,
        chain: str,
        creator_wallet: str,
        token_address: str,
        symbol: str,
        peak_mcap: float,
        peak_mult: float,
        *,
        cur_mcap: float = 0.0,
        liq_usd: float = 0.0,
        is_rug: bool = False,
    ) -> bool:
        """
        Records a genuinely proven winner deployer (Item #5 — blocks microcap/rug self-buy devs):
        Requires peak_mcap >= $500K AND peak_mult >= 3.0x AND not rugged AND survival (cur >= $150K & >= 30% peak).
        """
        ch = str(chain or "").strip().lower()
        cw_raw = str(creator_wallet or "").strip()
        ca_raw = str(token_address or "").strip()
        cw = cw_raw.lower()
        ca = ca_raw.lower()
        if not cw or not ca or cw in self.rugger_devs or is_rug:
            return False
        if is_ignored_token(ca_raw, symbol):
            return False
        now_ts = int(time.time())
        pm = round(float(peak_mult or 0.0), 2)
        pk = round(float(peak_mcap or 0.0), 1)
        cm = float(cur_mcap or 0.0)
        lq = float(liq_usd or 0.0)
        if cm > 0.0 and cm < max(150_000.0, pk * 0.30):
            return False
        if lq > 0.0 and lq < 30_000.0:
            return False
        if ch == "solana":
            if not _SOL_B58_RE.match(cw_raw) or cw in _SOL_IGNORED_DEV_ADDRS:
                return False
            if pk < 500_000.0 or pm < 3.0:
                return False
            prev = self.sol_winner_devs.get(cw)
            if prev and pk <= float(prev.get("peak_mcap") or 0.0) and pm <= float(prev.get("peak_mult") or 0.0):
                return False
            self.sol_winner_devs[cw] = {
                "raw_wallet": cw_raw,
                "symbol": str(symbol or "TOKEN")[:16],
                "token_address": ca_raw,
                "peak_mcap": pk,
                "peak_mult": pm,
                "chain": "solana",
                "added_at": now_ts,
            }
            self.save()
            logger.info("🏆 Новый SOL WINNER DEV: %s ($%s $%.0fK ×%.1f)", cw_raw[:10], symbol, pk / 1000.0, pm)
            return True
        if ch in ("base", "bsc", "ethereum"):
            if (
                not cw.startswith("0x")
                or len(cw) != 42
                or cw in BURN_AND_SYSTEM_ADDRS
                or cw in IGNORED_PROTOCOL_DEPLOYERS
                or cw in IGNORED_FACTORIES
                or cw in self.known_factories
            ):
                return False
            if pk < 500_000.0 or pm < 3.0:
                return False
            prev = self.evm_winner_devs.get(cw)
            if prev and pk <= float(prev.get("peak_mcap") or 0.0) and pm <= float(prev.get("peak_mult") or 0.0):
                return False
            self.evm_winner_devs[cw] = {
                "chain": ch,
                "symbol": str(symbol or "TOKEN")[:16],
                "token_address": ca,
                "peak_mcap": pk,
                "peak_mult": pm,
                "added_at": now_ts,
            }
            self.save()
            logger.info("🏆 Новый EVM WINNER DEV (%s): %s ($%s ×%.1f)", ch.upper(), cw[:10], symbol, pm)
            return True
        if ch == "elysium":
            if (
                not cw.startswith("0x")
                or len(cw) != 42
                or cw in BURN_AND_SYSTEM_ADDRS
                or cw in IGNORED_PROTOCOL_DEPLOYERS
                or cw in IGNORED_FACTORIES
                or cw in self.known_factories
            ):
                return False
            if pm < 2.0 and pk < 400_000.0:
                return False
            prev = self.winner_devs.get(cw)
            if prev and pk <= float(prev.get("peak_mcap") or 0.0) and pm <= float(prev.get("peak_mult") or 0.0):
                return False
            self.winner_devs[cw] = {
                "symbol": str(symbol or "TOKEN")[:16],
                "token_address": ca,
                "peak_mcap": pk,
                "peak_mult": pm,
                "factory": "",
                "added_at": now_ts,
            }
            self.save()
            logger.info("🏆 Новый ELYSIUM WINNER DEV: %s ($%s ×%.1f)", cw[:10], symbol, pm)
            return True
        return False

    def get_winner_dev(self, creator_wallet: str, chain: str = "", exclude_token: str = "") -> dict[str, Any] | None:
        """Возвращает запись проверенного дева-победителя (никогда не возвращает рагера из ЧС или тот же самый токен)."""
        cw = str(creator_wallet or "").strip().lower()
        if not cw or cw in self.rugger_devs:
            return None
        ex_tok = str(exclude_token or "").strip().lower()
        ch = str(chain or "").strip().lower()
        rec: dict[str, Any] | None = None
        if ch == "solana":
            r = self.sol_winner_devs.get(cw)
            rec = r if isinstance(r, dict) else None
        elif ch in ("base", "bsc", "ethereum"):
            r = self.evm_winner_devs.get(cw)
            rec = r if isinstance(r, dict) else None
        elif ch == "elysium":
            r = self.winner_devs.get(cw)
            rec = r if isinstance(r, dict) else None
        else:
            for mp in (self.winner_devs, self.evm_winner_devs, self.sol_winner_devs):
                r = mp.get(cw)
                if isinstance(r, dict):
                    rec = r
                    break
        if rec is not None and ex_tok and str(rec.get("token_address") or "").strip().lower() == ex_tok:
            return None
        return rec

    def sol_winner_dev_wallets(self) -> dict[str, dict[str, Any]]:
        """Возвращает проверенных Solana winner-девов для Helius WS мониторинга."""
        return dict(self.sol_winner_devs)

    async def get_elysium_first_funder(self, client: httpx.AsyncClient, wallet_addr: str) -> str:
        """Находит первого EOA-спонсора кошелька на Elysium через txlist (sort=asc&offset=5)."""
        w_clean = str(wallet_addr or "").strip().lower()
        if not w_clean.startswith("0x") or len(w_clean) != 42:
            return ""
        try:
            res = await self._explorer_get(
                client,
                {
                    "module": "account",
                    "action": "txlist",
                    "address": w_clean,
                    "startblock": "0",
                    "endblock": "99999999",
                    "page": "1",
                    "offset": "5",
                    "sort": "asc",
                },
            )
            rows = res.get("result") if isinstance(res, dict) else (res if isinstance(res, list) else None)
            if not isinstance(rows, list):
                return ""
            for tx in rows:
                if not isinstance(tx, dict):
                    continue
                to_a = str(tx.get("to") or "").strip().lower()
                from_a = str(tx.get("from") or "").strip().lower()
                if to_a != w_clean or not from_a or from_a == w_clean:
                    continue
                if (
                    from_a == "0x0000000000000000000000000000000000000000"
                    or from_a in IGNORED_PROTOCOL_DEPLOYERS
                    or from_a in IGNORED_FACTORIES
                    or from_a in self.known_factories
                ):
                    continue
                try:
                    val_wei = int(str(tx.get("value") or "0"), 10)
                except Exception:
                    val_wei = 0
                if val_wei > 0:
                    return from_a
        except Exception as exc:
            logger.debug("get_elysium_first_funder error: %s", exc)
        return ""

    def promote_private_shadow_wallet(
        self,
        chain: str,
        raw_wallet: str,
        wins: list[dict[str, Any]],
        label: str = "",
    ) -> bool:
        """
        Автоматически добавляет подтверждённого приватным охотником монстра в shadow_wallets /
        sol_shadow_wallets (без раскрытия приватной атрибуции альта в публичных лейблах).
        """
        ch = str(chain or "").strip().lower()
        rw = str(raw_wallet or "").strip()
        if not rw:
            return False
        w_key = rw.lower()
        now_ts = int(time.time())
        clean_wins = [w for w in (wins or []) if isinstance(w, dict)][-10:]
        if ch == "solana":
            if not _SOL_B58_RE.match(rw) or w_key in _SOL_IGNORED_DEV_ADDRS or rw == w_key:
                return False
            if rw in self.sol_shadow_wallets or any(str(sk).lower() == w_key for sk in self.sol_shadow_wallets):
                return False
            self.sol_shadow_wallets[rw] = {
                "raw_wallet": rw,
                "chain": "solana",
                "wins": clean_wins,
                "label": str(label or "")[:24],
                "promoted_at": now_ts,
            }
            self.save()
            return True
        if ch == "elysium":
            if not w_key.startswith("0x") or len(w_key) != 42:
                return False
            if w_key in self.shadow_wallets:
                return False
            self.shadow_wallets[w_key] = {
                "raw_wallet": rw,
                "chain": "elysium",
                "wins": clean_wins,
                "label": str(label or "")[:24],
                "promoted_at": now_ts,
            }
            self.save()
            return True
        return False

    def get_rugger_dev(self, creator_wallet: str, min_rugs: int = 2) -> dict[str, Any] | None:
        """Возвращает запись ЧС, если дев засветился минимум в min_rugs подтверждённых рагах."""
        cw = str(creator_wallet or "").strip().lower()
        if not cw:
            return None
        rec = self.rugger_devs.get(cw)
        if isinstance(rec, dict) and int(rec.get("count") or 0) >= min_rugs:
            return rec
        return None

    def is_shadow_pruned(self, wallet: str) -> bool:
        w_low = str(wallet or "").strip().lower()
        if not w_low:
            return False
        st = self.sol_shadow_stats.get(w_low)
        return bool(isinstance(st, dict) and st.get("pruned"))

    def record_shadow_signal_outcome(
        self,
        wallet: str,
        *,
        peak_mult: float = 0.0,
        cur_mult: float = 0.0,
        is_rug: bool = False,
        fast_exit: bool = False,
        revoke_alive_win: bool = False,
        count_call: bool = True,
        count_win_2x: bool = True,
    ) -> bool:
        """Tracks real live outcomes per shadow wallet and auto-prunes toxic wallets."""
        w_low = str(wallet or "").strip().lower()
        if not w_low:
            return False
        now_ts = int(time.time())
        st = self.sol_shadow_stats.setdefault(
            w_low,
            {
                "calls": 0,
                "wins_2x": 0,
                "alive_wins": 0,
                "rugs": 0,
                "fast_exits": 0,
                "pruned": False,
                "updated_at": now_ts,
            },
        )
        if revoke_alive_win:
            st["alive_wins"] = max(0, int(st.get("alive_wins") or 0) - 1)
            if int(st.get("strong_wins") or 0) > 0:
                st["strong_wins"] = max(0, int(st.get("strong_wins") or 0) - 1)
            if count_call and int(st.get("calls") or 0) == 0:
                st["calls"] = 1
        elif count_call and (is_rug or peak_mult > 0.0 or cur_mult > 0.0):
            st["calls"] = int(st.get("calls") or 0) + 1
        if not revoke_alive_win and peak_mult >= 2.0:
            if count_win_2x:
                st["wins_2x"] = int(st.get("wins_2x") or 0) + 1
            if cur_mult >= 0.85 and not is_rug:
                st["alive_wins"] = int(st.get("alive_wins") or 0) + 1
                if peak_mult >= 2.5:
                    st["strong_wins"] = int(st.get("strong_wins") or 0) + 1
        if is_rug:
            st["rugs"] = int(st.get("rugs") or 0) + 1
        if fast_exit:
            st["fast_exits"] = int(st.get("fast_exits") or 0) + 1
        st["updated_at"] = now_ts

        was_pruned = bool(st.get("pruned"))
        should_prune = (
            int(st.get("rugs") or 0) >= 2
            or int(st.get("fast_exits") or 0) >= 2
            or (int(st.get("calls") or 0) >= 3 and int(st.get("alive_wins") or 0) == 0)
        )
        if should_prune and not was_pruned:
            st["pruned"] = True
            for sk in [k for k in self.sol_shadow_wallets if str(k).lower() == w_low]:
                self.sol_shadow_wallets.pop(sk, None)
            for sk in [k for k in self.sol_early_candidates if str(k).lower() == w_low]:
                self.sol_early_candidates.pop(sk, None)
            self.shadow_wallets.pop(w_low, None)
            self.evm_early_candidates.pop(w_low, None)
            self.save()
            logger.info(
                "🚫 Auto-pruned toxic shadow wallet: %s (calls=%d, alive=%d, rugs=%d, fast_exits=%d)",
                w_low[:10],
                int(st.get("calls") or 0),
                int(st.get("alive_wins") or 0),
                int(st.get("rugs") or 0),
                int(st.get("fast_exits") or 0),
            )
            return True
        if (
            not st.get("pruned")
            and not revoke_alive_win
            and not is_rug
            and int(st.get("alive_wins") or 0) >= 2
            and int(st.get("rugs") or 0) == 0
            and int(st.get("fast_exits") or 0) == 0
            and peak_mult >= 2.5
        ):
            cand_k = next((k for k in self.sol_early_candidates if str(k).lower() == w_low), None)
            in_sol_shadow = any(str(k).lower() == w_low for k in self.sol_shadow_wallets)
            if cand_k is not None and not in_sol_shadow:
                cand = self.sol_early_candidates[cand_k]
                raw_w = str(cand.get("raw_wallet") or cand_k).strip()
                if raw_w and _SOL_B58_RE.match(raw_w) and not (raw_w == raw_w.lower() and not raw_w.startswith("0x")):
                    self.sol_shadow_wallets[raw_w] = {
                        "raw_wallet": raw_w,
                        "chain": str(cand.get("chain") or "solana"),
                        "wins": [x for x in (cand.get("wins") or []) if isinstance(x, dict)][-10:],
                        "promoted_at": now_ts,
                        "source": "shadow_proof",
                    }
                    logger.info("🕵️ Shadow-proof promoted SOL wallet: %s (alive=%d)", raw_w[:10], int(st.get("alive_wins") or 0))
            elif w_low in self.evm_early_candidates and w_low not in self.shadow_wallets:
                cand = self.evm_early_candidates[w_low]
                self.shadow_wallets[w_low] = {
                    "raw_wallet": str(cand.get("raw_wallet") or w_low),
                    "chain": str(cand.get("chain") or "base"),
                    "wins": [x for x in (cand.get("wins") or []) if isinstance(x, dict)][-10:],
                    "promoted_at": now_ts,
                    "source": "shadow_proof",
                }
                logger.info("🕵️ Shadow-proof promoted EVM wallet: %s (alive=%d)", w_low[:10], int(st.get("alive_wins") or 0))
        self.save()
        return False

    def format_shadow_track_record(self, wallet: str) -> str:
        w_low = str(wallet or "").strip().lower()
        st = self.sol_shadow_stats.get(w_low)
        if not isinstance(st, dict):
            return ""
        calls = int(st.get("calls") or 0)
        if calls < 1:
            return ""
        alive = int(st.get("alive_wins") or 0)
        rugs = int(st.get("rugs") or 0)
        out = f"{alive}/{calls} alive"
        if rugs > 0:
            out += f", {rugs} rug"
        return out

    async def discover_from_geckoterminal_trending(
        self,
        client: httpx.AsyncClient,
        fomo_dir: Any = None,
        min_interval_sec: float = 1800.0,
        on_winner_analyzed: Any = None,
    ) -> int:
        """
        Бесплатная ($0) подпитка AlphaHunter из живого GeckoTerminal trending_pools Elysium:
        находит свежие (<7д) ракеты от $150K FDV (даже если FOMO их пропустил) и учит новых Shadow-инсайдеров и Winner-девов.
        """
        now_m = time.monotonic()
        if (now_m - self._last_gt_trending_mono) < min_interval_sec:
            return 0
        self._last_gt_trending_mono = now_m

        try:
            r = await client.get(
                "https://api.geckoterminal.com/api/v2/networks/elysium/trending_pools",
                params={"page": 1},
                headers={"Accept": "application/json", "User-Agent": "hex-oracle/12.0"},
                timeout=10.0,
            )
            if r.status_code != 200:
                return 0
            pools = (r.json() or {}).get("data") or []
        except Exception as exc:
            logger.debug("GeckoTerminal trending_pools error: %s", exc)
            return 0

        now_ts = time.time()
        scanned = 0
        for p in pools:
            if scanned >= 2:
                break
            if not isinstance(p, dict):
                continue
            attrs = p.get("attributes") or {}
            rel = (p.get("relationships") or {}).get("base_token") or {}
            bt_id = str(((rel.get("data") or {}).get("id")) or "").strip().lower()
            if not bt_id.startswith("elysium_0x"):
                continue
            ca = bt_id[len("elysium_"):]
            if len(ca) != 42 or ca in self.analyzed_winners:
                continue
            raw_name = str(attrs.get("name") or "")
            sym = raw_name.split("/")[0].strip() if "/" in raw_name else raw_name.strip()
            if not sym or is_ignored_token(ca, sym):
                continue
            try:
                fdv = float(attrs.get("market_cap_usd") or attrs.get("fdv_usd") or 0.0)
                liq = float(attrs.get("reserve_in_usd") or 0.0)
            except Exception:
                continue
            if fdv < 150_000.0 or (liq > 0.0 and liq < 15_000.0):
                continue
            pc_obj = attrs.get("price_change_percentage") or {}
            try:
                chg_h24 = float(pc_obj.get("h24") or 0.0)
                chg_h6 = float(pc_obj.get("h6") or 0.0)
            except (TypeError, ValueError):
                chg_h24, chg_h6 = 0.0, 0.0
            best_chg = max(chg_h24, chg_h6)
            if best_chg < 80.0:
                continue
            est_mult = round(max(2.0, 1.0 + best_chg / 100.0), 1)
            created_str = str(attrs.get("pool_created_at") or "").strip()
            if created_str:
                try:
                    dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                    if (now_ts - dt.timestamp()) > 7 * 86400.0:
                        continue
                except Exception:
                    pass
            eff_fomo_dir = None if isinstance(fomo_dir, set) else fomo_dir
            res = await self.analyze_winner_token(
                client=client,
                token_address=ca,
                symbol=sym,
                peak_mcap=fdv,
                peak_mult=est_mult,
                fomo_dir=eff_fomo_dir,
                on_winner_analyzed=on_winner_analyzed,
            )
            if not res.get("skipped"):
                scanned += 1
                logger.info(
                    "🔥 GeckoTerminal AlphaHunter: проанализирована ракета $%s (FDV $%.0fK) → dev=%s, new_shadow=%d",
                    sym,
                    fdv / 1000.0,
                    res.get("added_dev"),
                    len(res.get("promoted_shadows") or []),
                )
        return scanned

    async def analyze_solana_winner_token(
        self,
        client: httpx.AsyncClient,
        mint: str,
        symbol: str,
        peak_mcap: float,
        peak_mult: float,
        helius_api_key: str,
        fomo_dir: Any = None,
        creator_wallet: str = "",
        on_winner_analyzed: Any = None,
        *,
        is_rug: bool = False,
        cur_mcap: float = 0.0,
        cur_liq: float = 0.0,
    ) -> int:
        """
        Analyzes a confirmed surviving Solana runner (>= $250K peak, >= 4x, not rugged/dumped)
        via Helius, captures creator_wallet for winner_devs, promotes repeat non-FOMO early buyers
        (2+ wins, never pruned) to SHADOW SOL, and invokes on_winner_analyzed.
        """
        clean_mint = str(mint or "").strip()
        m_key = clean_mint.lower()
        pk_f = float(peak_mcap or 0.0)
        pm_f = float(peak_mult or 0.0)
        cm_f = float(cur_mcap or 0.0)
        cl_f = float(cur_liq or 0.0)
        if (
            is_rug
            or pk_f < SOL_WINNER_MIN_PEAK_MCAP
            or pm_f < SOL_WINNER_MIN_PEAK_MULT
            or (cl_f > 0.0 and cl_f < SOL_WINNER_MIN_LIVE_LIQ)
            or (cm_f > 0.0 and cm_f < max(100_000.0, pk_f * 0.35))
        ):
            return 0
        if (
            not _SOL_B58_RE.match(clean_mint)
            or not helius_api_key
            or m_key in self.sol_analyzed_winners
            or is_ignored_token(clean_mint, symbol)
        ):
            return 0

        from solana_explorer import extract_solana_early_winner_details, has_helius_budget

        promoted_cnt = 0
        async with self._get_sol_analyze_lock():
            if m_key in self.sol_analyzed_winners:
                return 0
            if not has_helius_budget(26):
                return 0
            now_ts = time.time()
            fomo_sol_set = set(fomo_dir.by_solana.keys()) if (fomo_dir is not None and getattr(fomo_dir, "by_solana", None)) else set()
            early_owners, detected_creator, rpc_ok = await extract_solana_early_winner_details(client, clean_mint, helius_api_key, fomo_sol_set)
            if not rpc_ok:
                return 0
            eff_creator = creator_wallet or detected_creator
            if eff_creator:
                self.record_winner_dev("solana", eff_creator, clean_mint, symbol, peak_mcap, peak_mult)
            self.sol_analyzed_winners[m_key] = now_ts
            for owner_pk in early_owners:
                w_low = owner_pk.lower()
                if (
                    w_low in _SOL_IGNORED_DEV_ADDRS
                    or self.is_shadow_pruned(owner_pk)
                    or (owner_pk == w_low and not owner_pk.startswith("0x"))
                    or not _SOL_B58_RE.match(owner_pk)
                ):
                    continue
                cand = self.sol_early_candidates.get(owner_pk)
                if cand is None:
                    legacy_cand = self.sol_early_candidates.pop(w_low, None)
                    cand = (
                        dict(legacy_cand)
                        if isinstance(legacy_cand, dict)
                        else {"raw_wallet": owner_pk, "chain": "solana", "wins": [], "updated_at": now_ts}
                    )
                    self.sol_early_candidates[owner_pk] = cand
                cand["raw_wallet"] = owner_pk
                cand["updated_at"] = now_ts
                wins = [x for x in (cand.get("wins") or []) if isinstance(x, dict)]
                if not any(str(x.get("ca") or "").lower() == m_key for x in wins):
                    wins.append(
                        {
                            "ca": clean_mint,
                            "symbol": str(symbol or "TOKEN")[:16],
                            "peak_mcap": round(float(peak_mcap or 0.0), 1),
                            "mult": round(float(peak_mult or 0.0), 2),
                            "ts": int(now_ts),
                        }
                    )
                cand["wins"] = wins[-12:]
                already_shadow = owner_pk in self.sol_shadow_wallets or any(
                    str(sk).lower() == w_low for sk in self.sol_shadow_wallets
                )
                if len(cand["wins"]) >= 2 and not already_shadow:
                    self.sol_shadow_wallets[owner_pk] = {
                        "raw_wallet": owner_pk,
                        "chain": "solana",
                        "wins": cand["wins"][-10:],
                        "promoted_at": int(now_ts),
                    }
                    promoted_cnt += 1
                    logger.info("🕵️ NEW SHADOW SOL INSIDER: %s (2+ runners, latest $%s)", owner_pk[:10], symbol)
            self.save()
            if on_winner_analyzed is not None and eff_creator and early_owners:
                try:
                    on_winner_analyzed("solana", eff_creator, clean_mint, symbol, early_owners, peak_mcap, peak_mult)
                except TypeError:
                    try:
                        on_winner_analyzed("solana", eff_creator, clean_mint, symbol, early_owners)
                    except Exception as exc:
                        logger.debug("on_winner_analyzed solana error: %s", exc)
                except Exception as exc:
                    logger.debug("on_winner_analyzed solana error: %s", exc)
        return promoted_cnt

    async def discover_solana_from_geckoterminal_trending(
        self,
        client: httpx.AsyncClient,
        helius_api_key: str,
        fomo_dir: Any = None,
        min_interval_sec: float = 1800.0,
        on_winner_analyzed: Any = None,
    ) -> int:
        """
        Every 30m ($0) pulls fresh (<7d) Solana runners from GeckoTerminal trending_pools
        (FDV >= $250K, Liq >= $25K, up to 5 tokens/pass) to feed SHADOW SOL & Dev-Insider graph.
        """
        if not helius_api_key:
            return 0
        now_m = time.monotonic()
        if (now_m - self._last_sol_gt_trending_mono) < min_interval_sec:
            return 0
        self._last_sol_gt_trending_mono = now_m

        from solana_explorer import has_helius_budget

        try:
            r = await client.get(
                "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools",
                params={"page": 1},
                headers={"Accept": "application/json", "User-Agent": "hex-oracle/12.0"},
                timeout=10.0,
            )
            if r.status_code != 200:
                return 0
            pools = (r.json() or {}).get("data") or []
        except Exception as exc:
            logger.debug("GeckoTerminal Solana trending_pools error: %s", exc)
            return 0

        now_ts = time.time()
        scanned = 0
        for p in pools:
            if scanned >= 5:
                break
            if not isinstance(p, dict):
                continue
            attrs = p.get("attributes") or {}
            rel = (p.get("relationships") or {}).get("base_token") or {}
            raw_bt_id = str(((rel.get("data") or {}).get("id")) or "").strip()
            if not raw_bt_id.startswith("solana_"):
                continue
            mint = raw_bt_id[len("solana_") :]
            if not _SOL_B58_RE.match(mint) or mint.lower() in self.sol_analyzed_winners:
                continue
            raw_name = str(attrs.get("name") or "")
            sym = raw_name.split("/")[0].strip() if "/" in raw_name else raw_name.strip()
            if not sym or is_ignored_token(mint, sym):
                continue
            try:
                fdv = float(attrs.get("market_cap_usd") or attrs.get("fdv_usd") or 0.0)
                liq = float(attrs.get("reserve_in_usd") or 0.0)
            except Exception:
                continue
            if fdv < max(350_000.0, SOL_WINNER_MIN_PEAK_MCAP) or (liq > 0.0 and liq < 30_000.0):
                continue
            pc_obj = attrs.get("price_change_percentage") or {}
            try:
                chg_h24 = float(pc_obj.get("h24") or 0.0)
                chg_h6 = float(pc_obj.get("h6") or 0.0)
            except (TypeError, ValueError):
                chg_h24, chg_h6 = 0.0, 0.0
            best_chg = max(chg_h24, chg_h6)
            est_mult = round(1.0 + best_chg / 100.0, 2)
            if est_mult < SOL_WINNER_MIN_PEAK_MULT:
                continue
            created_str = str(attrs.get("pool_created_at") or "").strip()
            if created_str:
                try:
                    dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                    pool_age_s = now_ts - dt.timestamp()
                    # Survivor Age Gate: learn repeat buyers ONLY from survived runners (3h..7d old)
                    if pool_age_s < 3 * 3600.0 or pool_age_s > 7 * 86400.0:
                        continue
                except Exception:
                    pass
            if not has_helius_budget(40):
                break
            promoted = await self.analyze_solana_winner_token(
                client=client,
                mint=mint,
                symbol=sym,
                peak_mcap=fdv,
                peak_mult=est_mult,
                helius_api_key=helius_api_key,
                fomo_dir=fomo_dir,
                on_winner_analyzed=on_winner_analyzed,
                cur_mcap=fdv,
                cur_liq=liq,
            )
            if mint.lower() in self.sol_analyzed_winners:
                scanned += 1
                logger.info("🔥 GeckoTerminal SOL AlphaHunter: $%s (FDV $%.0fK) → +%d Shadow SOL", sym, fdv / 1000.0, promoted)
        return scanned

    async def _batch_is_eoa_rpc(self, client: httpx.AsyncClient, rpc_url: str, addrs: list[str]) -> dict[str, bool]:
        """Fail-closed batch eth_getCode against an explicit EVM HTTP RPC; keeps only empty/0x EOAs."""
        clean = list(dict.fromkeys(a.lower() for a in addrs if a.startswith("0x") and len(a) == 42))
        if not clean or not rpc_url:
            return {}
        out: dict[str, bool] = {}
        chunk_size = 20
        for i in range(0, len(clean), chunk_size):
            pending = clean[i : i + chunk_size]
            batch = [
                {"jsonrpc": "2.0", "id": idx + 1, "method": "eth_getCode", "params": [a, "latest"]}
                for idx, a in enumerate(pending)
            ]
            try:
                r = await client.post(
                    rpc_url,
                    json=batch,
                    headers={"Content-Type": "application/json", "User-Agent": "hex-oracle/12.0"},
                    timeout=8.0,
                )
                if r.status_code != 200:
                    continue
                payload = r.json()
                if not isinstance(payload, list):
                    continue
                for item in payload:
                    if not isinstance(item, dict):
                        continue
                    rid = item.get("id")
                    res_code = item.get("result")
                    if isinstance(rid, int) and 1 <= rid <= len(pending) and isinstance(res_code, str):
                        code = res_code.strip().lower()
                        out[pending[rid - 1]] = code in ("", "0x")
            except Exception as exc:
                logger.debug("_batch_is_eoa_rpc error (%s): %s", rpc_url, exc)
        return out

    async def analyze_evm_winner_token(
        self,
        client: httpx.AsyncClient,
        chain: str,
        token_address: str,
        symbol: str,
        peak_mcap: float,
        peak_mult: float,
        pool_address: str = "",
        fomo_dir: Any = None,
        creator_wallet: str = "",
        on_winner_analyzed: Any = None,
        *,
        is_rug: bool = False,
        cur_mcap: float = 0.0,
        cur_liq: float = 0.0,
    ) -> int:
        """
        Analyzes a confirmed surviving EVM runner on base/bsc (>= $250K peak, >= 4x, not rugged/dumped)
        via free GeckoTerminal trades + PublicNode eth_getCode EOA filter; promotes repeat non-FOMO
        early buyers (2+ wins, never pruned) into self.shadow_wallets.
        """
        ch = str(chain or "").strip().lower()
        if ch not in ("base", "bsc"):
            return 0
        ca_low = str(token_address or "").strip().lower()
        ca_key = f"{ch}:{ca_low}"
        pk_f = float(peak_mcap or 0.0)
        pm_f = float(peak_mult or 0.0)
        cm_f = float(cur_mcap or 0.0)
        cl_f = float(cur_liq or 0.0)
        if (
            is_rug
            or pk_f < 250_000.0
            or pm_f < 4.0
            or (cl_f > 0.0 and cl_f < 20_000.0)
            or (cm_f > 0.0 and cm_f < max(100_000.0, pk_f * 0.35))
        ):
            return 0
        if (
            not ca_low.startswith("0x")
            or len(ca_low) != 42
            or ca_key in self.evm_analyzed_winners
            or is_ignored_token(ca_low, symbol)
        ):
            return 0

        from evm_wss_radar import EVM_WSS_CHAINS

        rpc_url = str((EVM_WSS_CHAINS.get(ch) or {}).get("http_url") or "")
        if not rpc_url:
            return 0

        promoted_cnt = 0
        async with self._get_evm_analyze_lock():
            if ca_key in self.evm_analyzed_winners:
                return 0
            pool_addr = str(pool_address or "").strip().lower()
            if not (pool_addr.startswith("0x") and len(pool_addr) == 42):
                try:
                    ds_r = await client.get(
                        f"https://api.dexscreener.com/latest/dex/tokens/{ca_low}",
                        headers={"Accept": "application/json", "User-Agent": "hex-oracle/12.0"},
                        timeout=8.0,
                    )
                    if ds_r.status_code != 200:
                        return 0
                    pairs = (ds_r.json() or {}).get("pairs") or []
                    best_liq = -1.0
                    for pair in pairs:
                        if not isinstance(pair, dict):
                            continue
                        if str(pair.get("chainId") or "").strip().lower() != ch:
                            continue
                        pa = str(pair.get("pairAddress") or "").strip().lower()
                        if not (pa.startswith("0x") and len(pa) == 42):
                            continue
                        p_liq = float(((pair.get("liquidity") or {}).get("usd")) or 0.0)
                        if p_liq > best_liq:
                            best_liq = p_liq
                            pool_addr = pa
                except Exception as exc:
                    logger.debug("DexScreener pool lookup error (%s %s): %s", ch, ca_low[:10], exc)
                    return 0
            if not (pool_addr.startswith("0x") and len(pool_addr) == 42):
                return 0

            try:
                tr_r = await client.get(
                    f"https://api.geckoterminal.com/api/v2/networks/{ch}/pools/{pool_addr}/trades",
                    params={"trade_volume_in_usd_greater_than": 250},
                    headers={"Accept": "application/json", "User-Agent": "hex-oracle/12.0"},
                    timeout=8.0,
                )
                if tr_r.status_code != 200:
                    return 0
                raw_trades = (tr_r.json() or {}).get("data") or []
            except Exception as exc:
                logger.debug("GeckoTerminal trades error (%s %s): %s", ch, pool_addr[:10], exc)
                return 0

            buys: list[tuple[str, str]] = []
            for item in raw_trades:
                if not isinstance(item, dict):
                    continue
                attrs = item.get("attributes") or {}
                if str(attrs.get("kind") or "").strip().lower() != "buy":
                    continue
                w = str(attrs.get("tx_from_address") or "").strip().lower()
                if (
                    not (w.startswith("0x") and len(w) == 42)
                    or w in BURN_AND_SYSTEM_ADDRS
                    or w in IGNORED_PROTOCOL_DEPLOYERS
                    or w in IGNORED_FACTORIES
                    or w in self.known_factories
                ):
                    continue
                buys.append((str(attrs.get("block_timestamp") or ""), w))
            buys.sort(key=lambda x: x[0])

            fomo_evm_set = (
                {str(k).lower() for k in (getattr(fomo_dir, "by_evm", None) or {}).keys()}
                if fomo_dir is not None
                else set()
            )
            candidates: list[str] = []
            seen_c: set[str] = set()
            for _, w in buys:
                if w in seen_c or w in fomo_evm_set or self.is_shadow_pruned(w):
                    continue
                seen_c.add(w)
                candidates.append(w)
                if len(candidates) >= 25:
                    break

            early_buyers: list[str] = []
            if candidates:
                eoa_map = await self._batch_is_eoa_rpc(client, rpc_url, candidates)
                if not eoa_map:
                    return 0
                early_buyers = [w for w in candidates if eoa_map.get(w) is True]

            now_ts = time.time()
            self.evm_analyzed_winners[ca_key] = now_ts
            for w_low in early_buyers:
                if self.is_shadow_pruned(w_low):
                    continue
                cand = self.evm_early_candidates.setdefault(
                    w_low,
                    {"raw_wallet": w_low, "chain": ch, "wins": [], "updated_at": now_ts},
                )
                if not cand.get("raw_wallet"):
                    cand["raw_wallet"] = w_low
                cand["updated_at"] = now_ts
                wins = [x for x in (cand.get("wins") or []) if isinstance(x, dict)]
                if not any(
                    f"{str(x.get('chain') or ch).lower()}:{str(x.get('ca') or '').lower()}" == ca_key
                    for x in wins
                ):
                    wins.append(
                        {
                            "ca": ca_low,
                            "chain": ch,
                            "symbol": str(symbol or "TOKEN")[:16],
                            "peak_mcap": round(pk_f, 1),
                            "mult": round(pm_f, 2),
                            "ts": int(now_ts),
                        }
                    )
                cand["wins"] = wins[-12:]
                if len(cand["wins"]) >= 2 and w_low not in self.shadow_wallets:
                    self.shadow_wallets[w_low] = {
                        "raw_wallet": w_low,
                        "chain": ch,
                        "wins": cand["wins"][-10:],
                        "promoted_at": int(now_ts),
                    }
                    promoted_cnt += 1
                    logger.info(
                        "🕵️ NEW SHADOW EVM INSIDER (%s): %s (2+ runners, latest $%s)",
                        ch.upper(),
                        w_low[:10],
                        symbol,
                    )
            if creator_wallet:
                self.record_winner_dev(ch, creator_wallet, ca_low, symbol, pk_f, pm_f)
            self.save()
            if on_winner_analyzed is not None and early_buyers:
                try:
                    on_winner_analyzed(ch, creator_wallet or "", ca_low, symbol, early_buyers, pk_f, pm_f)
                except TypeError:
                    try:
                        on_winner_analyzed(ch, creator_wallet or "", ca_low, symbol, early_buyers)
                    except Exception as exc:
                        logger.debug("on_winner_analyzed evm error: %s", exc)
                except Exception as exc:
                    logger.debug("on_winner_analyzed evm error: %s", exc)
        return promoted_cnt

    async def discover_evm_from_geckoterminal_trending(
        self,
        client: httpx.AsyncClient,
        chains: tuple[str, ...] = ("base", "bsc"),
        fomo_dir: Any = None,
        min_interval_sec: float = 1800.0,
        on_winner_analyzed: Any = None,
    ) -> int:
        """
        Every 30m ($0) pulls fresh (<7d) base/bsc runners from GeckoTerminal trending_pools
        (FDV >= $250K, Liq >= $25K, up to 2 pools/chain/pass) to feed SHADOW EVM insiders.
        """
        now_m = time.monotonic()
        if (now_m - self._last_evm_gt_trending_mono) < min_interval_sec:
            return 0
        self._last_evm_gt_trending_mono = now_m

        now_ts = time.time()
        total_scanned = 0
        for raw_ch in chains:
            ch = str(raw_ch or "").strip().lower()
            if ch not in ("base", "bsc"):
                continue
            try:
                r = await client.get(
                    f"https://api.geckoterminal.com/api/v2/networks/{ch}/trending_pools",
                    params={"page": 1},
                    headers={"Accept": "application/json", "User-Agent": "hex-oracle/12.0"},
                    timeout=10.0,
                )
                if r.status_code == 429:
                    logger.debug("GeckoTerminal %s trending_pools 429 rate-limited", ch)
                    break
                if r.status_code != 200:
                    continue
                pools = (r.json() or {}).get("data") or []
            except Exception as exc:
                logger.debug("GeckoTerminal %s trending_pools error: %s", ch, exc)
                continue

            prefix = f"{ch}_"
            ch_scanned = 0
            ch_attempts = 0
            for p in pools:
                if ch_scanned >= 2 or ch_attempts >= 3:
                    break
                if not isinstance(p, dict):
                    continue
                attrs = p.get("attributes") or {}
                rel = (p.get("relationships") or {}).get("base_token") or {}
                raw_bt_id = str(((rel.get("data") or {}).get("id")) or "").strip().lower()
                if not raw_bt_id.startswith(prefix):
                    continue
                ca = raw_bt_id[len(prefix) :]
                ca_key = f"{ch}:{ca}"
                if not (ca.startswith("0x") and len(ca) == 42) or ca_key in self.evm_analyzed_winners:
                    continue
                raw_name = str(attrs.get("name") or "")
                sym = raw_name.split("/")[0].strip() if "/" in raw_name else raw_name.strip()
                if not sym or is_ignored_token(ca, sym):
                    continue
                try:
                    fdv = float(attrs.get("market_cap_usd") or attrs.get("fdv_usd") or 0.0)
                    liq = float(attrs.get("reserve_in_usd") or 0.0)
                except Exception:
                    continue
                if fdv < 350_000.0 or (liq > 0.0 and liq < 30_000.0):
                    continue
                pc_obj = attrs.get("price_change_percentage") or {}
                try:
                    chg_h24 = float(pc_obj.get("h24") or 0.0)
                    chg_h6 = float(pc_obj.get("h6") or 0.0)
                except (TypeError, ValueError):
                    chg_h24, chg_h6 = 0.0, 0.0
                best_chg = max(chg_h24, chg_h6)
                if best_chg < 200.0 and fdv < 500_000.0:
                    continue
                est_mult = round(
                    max(4.0 if (best_chg >= 300.0 or fdv >= 500_000.0) else (1.0 + best_chg / 100.0), 1.0 + best_chg / 100.0),
                    1,
                )
                if est_mult < 4.0:
                    continue
                created_str = str(attrs.get("pool_created_at") or "").strip()
                if created_str:
                    try:
                        dt = datetime.fromisoformat(created_str.replace("Z", "+00:00"))
                        pool_age_s = now_ts - dt.timestamp()
                        # Survivor Age Gate: learn repeat buyers ONLY from survived runners (3h..7d old)
                        if pool_age_s < 3 * 3600.0 or pool_age_s > 7 * 86400.0:
                            continue
                    except Exception:
                        pass
                pool_addr = str(attrs.get("address") or "").strip().lower()
                if not (pool_addr.startswith("0x") and len(pool_addr) == 42):
                    raw_pid = str(p.get("id") or "").strip().lower()
                    if raw_pid.startswith(prefix):
                        pool_addr = raw_pid[len(prefix) :]
                ch_attempts += 1
                promoted = await self.analyze_evm_winner_token(
                    client=client,
                    chain=ch,
                    token_address=ca,
                    symbol=sym,
                    peak_mcap=fdv,
                    peak_mult=est_mult,
                    pool_address=pool_addr,
                    fomo_dir=fomo_dir,
                    on_winner_analyzed=on_winner_analyzed,
                    cur_mcap=fdv,
                    cur_liq=liq,
                )
                if ca_key in self.evm_analyzed_winners:
                    ch_scanned += 1
                    total_scanned += 1
                    logger.info(
                        "🔥 GeckoTerminal %s AlphaHunter: $%s (FDV $%.0fK) → +%d Shadow EVM",
                        ch.upper(),
                        sym,
                        fdv / 1000.0,
                        promoted,
                    )
        return total_scanned


async def clean_json_databases(
    fomo_kols_path: Path | None = None,
    alpha_wallets_path: Path | None = None,
    client: httpx.AsyncClient | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """
    Утилита очистки живых JSON-баз перед деплоем (вызывается вручную после git pull):
    - fomo_kols.json: убирает дубли EVM (оставляя верифицированный FOMO-профиль), чистит фейковые userId.
    - alpha_wallets.json: удаляет стейблы/KNTQ/мостовых деплоеров/фабрики, системные адреса, и (при наличии RPC)
      вычищает все смарт-контракты (включая Uniswap v4 PoolManager) из early_candidates и shadow_wallets.
    """
    report: dict[str, Any] = {}

    if fomo_kols_path and fomo_kols_path.exists():
        raw_kols = json.loads(fomo_kols_path.read_text(encoding="utf-8"))
        if isinstance(raw_kols, list):
            cleaned_kols, stats_kols = clean_fomo_kols_data(raw_kols)
            report["fomo_kols"] = stats_kols
            if not dry_run:
                tmp = fomo_kols_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(cleaned_kols, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(fomo_kols_path)

    if alpha_wallets_path and alpha_wallets_path.exists():
        raw_aw = json.loads(alpha_wallets_path.read_text(encoding="utf-8"))
        if isinstance(raw_aw, dict):
            removed_devs: list[str] = []
            clean_devs: dict[str, Any] = {}
            for dev, meta in (raw_aw.get("winner_devs") or {}).items():
                dl = str(dev).lower()
                if not isinstance(meta, dict):
                    continue
                t_addr = str(meta.get("token_address") or "").lower()
                t_sym = str(meta.get("symbol") or "")
                t_fac = str(meta.get("factory") or "").lower()
                if dl in IGNORED_PROTOCOL_DEPLOYERS or is_ignored_token(t_addr, t_sym):
                    removed_devs.append(f"{dl}:{t_sym}")
                    continue
                m_copy = dict(meta)
                if t_fac in IGNORED_FACTORIES:
                    m_copy["factory"] = ""
                clean_devs[dl] = m_copy

            orig_facs = [str(x).lower() for x in (raw_aw.get("known_factories") or [])]
            clean_facs = sorted(f for f in set(orig_facs) if f.startswith("0x") and f not in IGNORED_FACTORIES)
            removed_facs = sorted(f for f in set(orig_facs) if f in IGNORED_FACTORIES)

            # Чистим игнорируемые токены и системные адреса из early_candidates и shadow_wallets
            clean_cands: dict[str, Any] = {}
            clean_shadows: dict[str, Any] = {}
            removed_system_cands = 0
            for w, rec in (raw_aw.get("early_candidates") or {}).items():
                wl = str(w).lower()
                if wl in BURN_AND_SYSTEM_ADDRS or wl in IGNORED_PROTOCOL_DEPLOYERS or not isinstance(rec, dict):
                    removed_system_cands += 1
                    continue
                wins = [
                    x for x in (rec.get("wins") or [])
                    if isinstance(x, dict)
                    and not is_ignored_token(str(x.get("token_address") or ""), str(x.get("symbol") or ""))
                ]
                if not wins:
                    removed_system_cands += 1
                    continue
                r_copy = dict(rec)
                r_copy["wins"] = wins
                clean_cands[wl] = r_copy

            for w, rec in (raw_aw.get("shadow_wallets") or {}).items():
                wl = str(w).lower()
                if wl in BURN_AND_SYSTEM_ADDRS or wl in IGNORED_PROTOCOL_DEPLOYERS or not isinstance(rec, dict):
                    continue
                wins = [
                    x for x in (rec.get("wins") or [])
                    if isinstance(x, dict)
                    and not is_ignored_token(str(x.get("token_address") or ""), str(x.get("symbol") or ""))
                ]
                if len(wins) >= 2:
                    r_copy = dict(rec)
                    r_copy["wins"] = wins
                    clean_shadows[wl] = r_copy

            # Если передан httpx-клиент (или создаём временный), чистим смарт-контракты через batch eth_getCode
            removed_contracts = 0
            own_client = client is None
            rpc_client = client or httpx.AsyncClient(timeout=15.0)
            try:
                helper = AlphaHunter(alpha_wallets_path.with_suffix(".noop"))
                all_addrs = list(dict.fromkeys(list(clean_cands.keys()) + list(clean_shadows.keys())))
                eoa_map = await helper._batch_is_eoa(rpc_client, all_addrs)
                for a, is_eoa in eoa_map.items():
                    if is_eoa is False:
                        if clean_cands.pop(a, None) is not None:
                            removed_contracts += 1
                        clean_shadows.pop(a, None)
            finally:
                if own_client:
                    await rpc_client.aclose()

            clean_analyzed = {
                str(k).lower(): float(v)
                for k, v in (raw_aw.get("analyzed_winners") or {}).items()
                if not is_ignored_token(str(k))
            }
            out_aw = {
                **raw_aw,
                "winner_devs": clean_devs,
                "sol_winner_devs": raw_aw.get("sol_winner_devs") or {},
                "evm_winner_devs": raw_aw.get("evm_winner_devs") or {},
                "rugger_devs": raw_aw.get("rugger_devs") or {},
                "known_factories": clean_facs,
                "early_candidates": clean_cands,
                "shadow_wallets": clean_shadows,
                "analyzed_winners": clean_analyzed,
                "alerted_dev_deploys": raw_aw.get("alerted_dev_deploys") or {},
                "sol_early_candidates": raw_aw.get("sol_early_candidates") or {},
                "sol_shadow_wallets": raw_aw.get("sol_shadow_wallets") or {},
                "sol_shadow_stats": raw_aw.get("sol_shadow_stats") or {},
                "sol_analyzed_winners": raw_aw.get("sol_analyzed_winners") or {},
                "evm_early_candidates": raw_aw.get("evm_early_candidates") or {},
                "evm_analyzed_winners": raw_aw.get("evm_analyzed_winners") or {},
                "saved_at": int(time.time()),
            }
            report["alpha_wallets"] = {
                "removed_devs": removed_devs,
                "removed_factories": removed_facs,
                "removed_system_or_ignored_cands": removed_system_cands,
                "removed_contract_cands": removed_contracts,
                "remaining_devs": len(clean_devs),
                "remaining_cands": len(clean_cands),
                "remaining_shadows": len(clean_shadows),
            }
            if not dry_run:
                tmp = alpha_wallets_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(out_aw, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(alpha_wallets_path)

    return report
