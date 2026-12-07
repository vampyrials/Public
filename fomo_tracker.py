from __future__ import annotations

import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("dexscreener-bot")

ELYSIUM_RPC_URL = "https://rpc.elysium.kinetiq.xyz"
ELYSIUM_V4_POOL_MANAGER_HEX = "e2e105d3f7209a9da11f83ccf3e7398a753823f1"
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"


async def check_elysium_v4_lp_trap(client: httpx.AsyncClient, token_addr: str) -> bool:
    """
    Мгновенная (0.2 сек) проверка шаблона рага KALOS / Bound / AKA на Elysium:
    если внутри байткода самого токена зашит адрес Uniswap v4 PoolManager, значит сам контракт
    токена владеет LP-позицией и дев может выдернуть 100% ликвидности в $0 одной транзакцией.
    """
    if not token_addr or not token_addr.lower().startswith("0x"):
        return False
    try:
        resp = await client.post(
            ELYSIUM_RPC_URL,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_getCode",
                "params": [token_addr, "latest"],
            },
            headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
            timeout=6.0,
        )
        if resp.status_code != 200:
            return False
        code = str((resp.json() or {}).get("result") or "").lower()
        return ELYSIUM_V4_POOL_MANAGER_HEX in code
    except Exception:
        return False

# Сигнатуры реальных DEX Swap событий (Uniswap v2, v3, v4, PancakeSwap v3),
# чтобы на 100% отсекать скамерские рассылки фейк-аирдропов на кошельки топов
DEX_SWAP_TOPICS = {
    "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822",  # Uniswap v2 Swap
    "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67",  # Uniswap v3 Swap
    "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83",  # Pancake v3 Swap
    "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f",  # Uniswap v4 Swap
}

# Базовые/газовые токены Elysium, которые не нужно присылать как покупку мемкоина
IGNORED_ELYSIUM_TOKENS = {
    "0xe45a355d9e9cad2ad85f2d03e3ee3102a036acf0",  # KNTQ
    "0xba876237b0f021a6c6d852d6c26e107997cc5e81",  # WHYPE
}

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


class FomoDirectory:
    """База верифицированных кошельков топ-трейдеров fomo.family (EVM + Solana)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.by_handle: dict[str, dict[str, Any]] = {}
        self.by_evm: dict[str, dict[str, Any]] = {}
        self.by_solana: dict[str, dict[str, Any]] = {}
        self._token_holders_cache: dict[str, tuple[float, dict[str, Any]]] = {}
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
        self.by_handle[h_key] = item
        evm = str(item.get("evm") or "").strip().lower()
        if evm.startswith("0x") and len(evm) == 42:
            item["evm"] = evm
            self.by_evm[evm] = item
        sol = str(item.get("solana") or "").strip()
        if len(sol) >= 32:
            item["solana"] = sol
            self.by_solana[sol] = item

    def save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            rows = sorted(
                self.by_handle.values(),
                key=lambda x: int(x.get("followers") or 0),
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
    ) -> tuple[bool, str]:
        """Разрешает ник или ссылку fomo.family/profile/... в Solana+EVM кошельки и сохраняет в базу."""
        clean = raw_input.strip()
        m = re.search(r"fomo\.family/profile/([A-Za-z0-9_.-]+)", clean, re.IGNORECASE)
        handle = m.group(1) if m else clean.lstrip("@").split("?")[0].strip()
        if not handle:
            return False, "Не удалось распознать ник FOMO."

        existing = self.by_handle.get(handle.lower())
        if existing and existing.get("solana") and existing.get("evm"):
            return (
                True,
                f"Уже в базе: <b>@{existing['handle']}</b>\n"
                f"• EVM: <code>{existing['evm']}</code>\n"
                f"• SOL: <code>{existing['solana']}</code>",
            )

        if not fomo_api_key:
            return False, "Не задан FOMO_API_KEY для онлайн-поиска новых профилей."

        headers = {"Authorization": f"Bearer {fomo_api_key}"}
        # Сначала пробуем быстрый store-эндпоинт /v2/wallets/{handle}, затем live /v2/users/{handle}
        for url in (
            f"https://api.fomoapi.io/v2/wallets/{handle}",
            f"https://api.fomoapi.io/v2/users/{handle}",
        ):
            try:
                resp = await client.get(url, headers=headers, timeout=35.0)
                if resp.status_code != 200:
                    continue
                data = resp.json()
                wallets = data.get("wallets") or {}
                sol = wallets.get("solana")
                evm = (wallets.get("evm") or "").lower() or None
                if not sol and not evm:
                    continue

                resolved_handle = data.get("userHandle") or data.get("handle") or handle
                pnl = data.get("pnl") or {}
                item = {
                    "handle": resolved_handle,
                    "displayName": data.get("displayName") or resolved_handle,
                    "userId": data.get("userId"),
                    "solana": sol,
                    "evm": evm,
                    "followers": data.get("followers") or (existing or {}).get("followers") or 0,
                    "pnl_24h": pnl.get("24h"),
                    "pnl_7d": pnl.get("7d"),
                    "pnl_30d": pnl.get("30d"),
                    "pnl_all": data.get("pnlUsd") or pnl.get("all"),
                    "windows": ["manual"],
                }
                self._index_item(item)
                self.save()
                return (
                    True,
                    f"✅ Добавлен в радар: <b>@{resolved_handle}</b>\n"
                    f"• EVM: <code>{evm or 'нет'}</code>\n"
                    f"• SOL: <code>{sol or 'нет'}</code>",
                )
            except Exception as exc:
                logger.warning("Ошибка запроса FOMO API (%s): %s", url, exc)

        return False, f"Не удалось найти кошельки для <code>@{handle}</code> через FOMO API."

    async def refresh_leaderboard_from_fomo_api(
        self,
        client: httpx.AsyncClient,
        api_key: str,
        min_pnl_usd: float = 5000.0,
    ) -> tuple[int, int]:
        """Раз в 2 дня тихо подтягивает новых плюсовых EVM-топов (24h + 7d) из FOMO API (500 кредитов)."""
        if not api_key:
            return 0, 0
        headers = {"Authorization": f"Bearer {api_key}", "Accept": "application/json"}
        added_cnt = 0
        updated_cnt = 0
        for win in ("24h", "7d"):
            try:
                r = await client.get(
                    f"https://api.fomoapi.io/v2/leaderboard/{win}?limit=150",
                    headers=headers,
                    timeout=18.0,
                )
                if r.status_code != 200:
                    continue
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
                    wallets = row.get("wallets") or {}
                    evm = str(wallets.get("evm") or row.get("evm") or "").strip().lower()
                    sol = str(wallets.get("solana") or row.get("solana") or "").strip()
                    pnl_raw = row.get("pnlUsd") or row.get("pnl")
                    if isinstance(pnl_raw, dict):
                        pnl_val = float(pnl_raw.get(win) or pnl_raw.get("all") or 0.0)
                    else:
                        try:
                            pnl_val = float(pnl_raw or 0.0)
                        except Exception:
                            pnl_val = 0.0
                    followers = int(row.get("followers") or 0)
                    uid = row.get("userId") or row.get("id")

                    existing = self.by_handle.get(handle.lower()) or (
                        self.by_evm.get(evm) if evm.startswith("0x") else None
                    )
                    if existing is not None:
                        if uid and not existing.get("userId"):
                            existing["userId"] = uid
                        if evm.startswith("0x") and len(evm) == 42 and not existing.get("evm"):
                            existing["evm"] = evm
                        if sol and not existing.get("solana"):
                            existing["solana"] = sol
                        if followers > int(existing.get("followers") or 0):
                            existing["followers"] = followers
                        if pnl_val:
                            existing[f"pnl_{win}"] = round(pnl_val, 1)
                        self._index_item(existing)
                        updated_cnt += 1
                    else:
                        if not (evm.startswith("0x") and len(evm) == 42) or pnl_val < min_pnl_usd:
                            continue
                        new_item = {
                            "handle": handle,
                            "displayName": row.get("displayName") or handle,
                            "userId": uid or f"fomo_{handle.lower()}",
                            "solana": sol or None,
                            "evm": evm,
                            "followers": followers,
                            "pnl_24h": round(pnl_val, 1) if win == "24h" else None,
                            "pnl_7d": round(pnl_val, 1) if win == "7d" else None,
                            "pnl_30d": None,
                            "pnl_all": None,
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
        Бонус: автоматически добирает новые верифицированные EVM-кошельки в fomo_kols.json (25 кред/кошелёк!).
        При исчерпании кредитов (402) или дневном авто-лимите тихо возвращает None.
        """
        ca = token_address.strip().lower()
        if not api_key or not ca.startswith("0x"):
            return None

        cached = self._token_holders_cache.get(ca)
        if cached and (time.monotonic() - cached[0] < 600.0):
            return cached[1]

        if radar is not None and not radar.can_spend_fomo_holders(is_auto=is_auto):
            return None

        try:
            r = await client.get(
                f"https://api.fomoapi.io/token/{ca}/holders",
                params={"limit": max(1, min(20, int(limit)))},
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                timeout=10.0,
            )
            if r.status_code == 402:
                if radar is not None:
                    radar.mark_fomo_credits_exhausted(hours=6.0)
                logger.info("FOMO API кредиты временно исчерпаны (402) — переходим на бесплатный ончейн-фоллбэк")
                return None
            if r.status_code != 200:
                return None
            data = r.json()
            if not isinstance(data, dict):
                return None
        except Exception as exc:
            logger.debug("Ошибка запроса FOMO /token/%s/holders: %s", ca[:10], exc)
            return None

        if radar is not None:
            radar.record_fomo_holders_call(is_auto=is_auto)

        raw_holders = data.get("holders") or []
        parsed_holders: list[dict[str, Any]] = []
        harvested_new = 0
        updated_existing = False

        for row in raw_holders:
            if not isinstance(row, dict):
                continue
            handle = str(row.get("handle") or "").strip().lstrip("@")
            if not handle:
                continue
            wallet_obj = row.get("wallet") if isinstance(row.get("wallet"), dict) else {}
            evm = str(wallet_obj.get("evm") or "").strip().lower()
            sol = str(wallet_obj.get("solana") or "").strip()
            verified = bool(wallet_obj.get("verified"))
            followers = int(row.get("followers") or 0)
            val_usd = float(row.get("valueUsd") or 0.0)
            cost_usd = float(row.get("costBasisUsd") or 0.0)
            pnl_usd = float(row.get("unrealizedPnlUsd") if row.get("unrealizedPnlUsd") is not None else (row.get("pnlUsd") or 0.0))
            thesis = str(row.get("thesis") or "").strip()
            is_dev = bool(row.get("isDev"))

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

            # Автодобор верифицированного EVM-кошелька в нашу локальную базу радара (бесплатный бонус!)
            if evm.startswith("0x") and len(evm) == 42 and (verified or val_usd >= 200.0):
                existing = self.by_handle.get(handle.lower()) or self.by_evm.get(evm)
                if existing is None:
                    new_item = {
                        "handle": handle,
                        "displayName": str(row.get("displayName") or handle),
                        "userId": str(row.get("userId") or f"fomo_{handle.lower()}"),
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
                    if followers > int(existing.get("followers") or 0):
                        existing["followers"] = followers
                        updated_existing = True

        if harvested_new > 0 or updated_existing:
            self.save()
            if harvested_new > 0:
                logger.info(
                    "🧲 Автодобор из FOMO holders (%s): +%d новых EVM-кошельков (всего %d)",
                    ca[:10],
                    harvested_new,
                    len(self.by_handle),
                )

        result = {
            "total_holders": int(data.get("totalHolders") or len(parsed_holders)),
            "holders": parsed_holders,
            "harvested_new": harvested_new,
        }
        self._token_holders_cache[ca] = (time.monotonic(), result)
        if len(self._token_holders_cache) > 200:
            for old_k in list(self._token_holders_cache.keys())[:60]:
                self._token_holders_cache.pop(old_k, None)
        return result


class ElysiumFomoRadar:
    """
    Ончейн-радар покупок всех 400+ FOMO-китов на Elysium в реальном времени (за $0, без расхода API-кредитов).
    Отслеживает кто и какой токен купил на DEX, отсекая рассылки аирдропов и мелкую пыль.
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
        # (handle_lower, token_lower) -> monotonic timestamp (анти-спам на докупки одного и того же чела)
        self._recent_alerts: dict[tuple[str, str], float] = {}
        # token_lower -> dict[handle, usd_bought] (история входов FOMO-челов в токен для КОМБО, сохраняется между сменами)
        self.token_buyers: dict[str, dict[str, float]] = {}
        # token_lower -> set of combo milestones already sent (e.g. {1, 2, 5, 10})
        self.alerted_milestones: dict[str, set[int]] = {}
        # Персистентные метки времени (wall-clock unix seconds), чтобы не спамить после 5.5ч ротации
        self.token_updated_at: dict[str, float] = {}
        self.token_first_buy_ts: dict[str, float] = {}
        self.mature_tokens: set[str] = set()
        self.ai_sent_at: dict[str, float] = {}
        self.onchain_sent_at: dict[str, float] = {}
        # Smart Exit + X-Milestone tracking: token_lower -> metadata of alerted tokens (12h persisted)
        self.tracked_alerts: dict[str, dict[str, Any]] = {}
        self.muted_tokens: dict[str, float] = {}
        self.x_milestones_sent: dict[str, set[int]] = {}
        self.alert_html_cache: dict[str, str] = {}
        self.alert_markup_cache: dict[str, dict[str, Any]] = {}
        self.alert_is_photo: dict[str, bool] = {}
        self.last_fomo_refresh_ts: float = 0.0
        self.last_digest_snapshot: dict[str, Any] = {}
        self.fomo_holders_day: str = ""
        self.fomo_holders_auto_calls: int = 0
        self.fomo_credits_exhausted_until: float = 0.0
        self.seen_ws_events: dict[str, float] = {}
        self._recent_dca: dict[tuple[str, str], float] = {}
        self._recent_exits: dict[tuple[str, str], float] = {}
        self._last_block_range: tuple[int, int] | None = None
        self._decimals_cache: dict[str, int] = {}
        self.last_rpc_ok_mono: float = time.monotonic()
        self.rpc_consecutive_errors: int = 0
        self.rpc_alert_sent: bool = False
        self.load_state()

    def _prune_state(self) -> None:
        now_ts = time.time()
        for ca in list(self.token_buyers.keys()):
            ttl = 24 * 3600.0 if ca in self.mature_tokens else 12 * 3600.0
            if now_ts - float(self.token_updated_at.get(ca) or 0.0) > ttl:
                self.token_buyers.pop(ca, None)
                self.alerted_milestones.pop(ca, None)
                self.token_updated_at.pop(ca, None)
                self.token_first_buy_ts.pop(ca, None)
                self.mature_tokens.discard(ca)
        for ca in [k for k, ts in self.ai_sent_at.items() if now_ts - ts > 24 * 3600.0]:
            self.ai_sent_at.pop(ca, None)
        for ca in [k for k, ts in self.onchain_sent_at.items() if now_ts - ts > 24 * 3600.0]:
            self.onchain_sent_at.pop(ca, None)
        for ca in [k for k, ts in self.muted_tokens.items() if now_ts - ts > 24 * 3600.0]:
            self.muted_tokens.pop(ca, None)
        for ca in [
            k
            for k, rec in self.tracked_alerts.items()
            if now_ts - float(rec.get("alerted_at_ts") or 0.0) > 12 * 3600.0
        ]:
            self.tracked_alerts.pop(ca, None)
            self.x_milestones_sent.pop(ca, None)
        for ca in [k for k in list(self.x_milestones_sent.keys()) if k not in self.tracked_alerts]:
            if now_ts - float(self.token_updated_at.get(ca) or 0.0) > 24 * 3600.0:
                self.x_milestones_sent.pop(ca, None)
        for ev_id in [k for k, ts in self.seen_ws_events.items() if now_ts - ts > 24 * 3600.0]:
            self.seen_ws_events.pop(ev_id, None)
        if len(self.seen_ws_events) > 500:
            for old_k in list(self.seen_ws_events.keys())[:-500]:
                self.seen_ws_events.pop(old_k, None)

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
                        "targets": targets_clean,
                        "buyers_wallets": {
                            str(w).lower(): str(h)
                            for w, h in (rec.get("buyers_wallets") or {}).items()
                        },
                        "exited_handles": {str(h).lower() for h in (rec.get("exited_handles") or [])},
                        "exited_usd": {str(h): float(u) for h, u in (rec.get("exited_usd") or {}).items()},
                        "alerted_at_ts": float(rec.get("alerted_at_ts") or time.time()),
                        "sec_text": str(rec.get("sec_text") or ""),
                        "pool_address": str(rec.get("pool_address") or ""),
                        "creator_wallet": str(rec.get("creator_wallet") or "").lower(),
                        "total_supply_raw": int(rec.get("total_supply_raw") or 0),
                        "exit_events_ts": list(rec.get("exit_events_ts") or [])[-20:],
                        "mass_exit_alerted_at": float(rec.get("mass_exit_alerted_at") or 0.0),
                        "dev_dump_alerted_txs": list(rec.get("dev_dump_alerted_txs") or [])[-20:],
                        "auto_refreshed_marks": {int(m) for m in (rec.get("auto_refreshed_marks") or [])},
                    }
                self.tracked_alerts = loaded_tracked
                if raw.get("last_block"):
                    try:
                        self.last_block = int(raw["last_block"])
                    except Exception:
                        self.last_block = None
                loaded_html = raw.get("alert_html_cache")
                if isinstance(loaded_html, dict):
                    self.alert_html_cache = {
                        str(k): str(v) for k, v in list(loaded_html.items())[-60:]
                    }
                loaded_mk = raw.get("alert_markup_cache")
                if isinstance(loaded_mk, dict):
                    self.alert_markup_cache = {
                        str(k): v for k, v in list(loaded_mk.items())[-60:] if isinstance(v, dict)
                    }
                loaded_ph = raw.get("alert_is_photo")
                if isinstance(loaded_ph, dict):
                    self.alert_is_photo = {
                        str(k): bool(v) for k, v in list(loaded_ph.items())[-60:]
                    }
                self.last_fomo_refresh_ts = float(raw.get("last_fomo_refresh_ts") or 0.0)
                if isinstance(raw.get("last_digest_snapshot"), dict):
                    self.last_digest_snapshot = dict(raw["last_digest_snapshot"])
                self.fomo_holders_day = str(raw.get("fomo_holders_day") or "")
                self.fomo_holders_auto_calls = int(raw.get("fomo_holders_auto_calls") or 0)
                self.fomo_credits_exhausted_until = float(raw.get("fomo_credits_exhausted_until") or 0.0)
                loaded_ws = raw.get("seen_ws_events")
                if isinstance(loaded_ws, dict):
                    self.seen_ws_events = {str(k): float(v) for k, v in list(loaded_ws.items())[-500:]}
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

    def save_state(self) -> None:
        if not self.state_path:
            return
        try:
            self._prune_state()
            tmp = self.state_path.with_suffix(".tmp")
            serialized_tracked: dict[str, dict[str, Any]] = {}
            for k, rec in self.tracked_alerts.items():
                serialized_tracked[k] = {
                    "symbol": str(rec.get("symbol") or "TOKEN"),
                    "entry_mcap": float(rec.get("entry_mcap") or 0.0),
                    "targets": [list(t) for t in (rec.get("targets") or [])],
                    "buyers_wallets": dict(rec.get("buyers_wallets") or {}),
                    "exited_handles": sorted(rec.get("exited_handles") or set()),
                    "exited_usd": dict(rec.get("exited_usd") or {}),
                    "alerted_at_ts": float(rec.get("alerted_at_ts") or time.time()),
                    "sec_text": str(rec.get("sec_text") or ""),
                    "pool_address": str(rec.get("pool_address") or ""),
                    "creator_wallet": str(rec.get("creator_wallet") or "").lower(),
                    "total_supply_raw": int(rec.get("total_supply_raw") or 0),
                    "exit_events_ts": list(rec.get("exit_events_ts") or [])[-20:],
                    "mass_exit_alerted_at": float(rec.get("mass_exit_alerted_at") or 0.0),
                    "dev_dump_alerted_txs": list(rec.get("dev_dump_alerted_txs") or [])[-20:],
                    "auto_refreshed_marks": sorted(rec.get("auto_refreshed_marks") or set()),
                }
            payload = {
                "token_buyers": self.token_buyers,
                "alerted_milestones": {k: sorted(v) for k, v in self.alerted_milestones.items()},
                "token_updated_at": self.token_updated_at,
                "token_first_buy_ts": self.token_first_buy_ts,
                "mature_tokens": sorted(self.mature_tokens),
                "ai_sent_at": self.ai_sent_at,
                "onchain_sent_at": self.onchain_sent_at,
                "muted_tokens": self.muted_tokens,
                "x_milestones_sent": {k: sorted(v) for k, v in self.x_milestones_sent.items()},
                "tracked_alerts": serialized_tracked,
                "last_block": self.last_block,
                "alert_html_cache": dict(list(self.alert_html_cache.items())[-60:]),
                "alert_markup_cache": dict(list(self.alert_markup_cache.items())[-60:]),
                "alert_is_photo": dict(list(self.alert_is_photo.items())[-60:]),
                "last_fomo_refresh_ts": self.last_fomo_refresh_ts,
                "last_digest_snapshot": self.last_digest_snapshot,
                "fomo_holders_day": self.fomo_holders_day,
                "fomo_holders_auto_calls": self.fomo_holders_auto_calls,
                "fomo_credits_exhausted_until": self.fomo_credits_exhausted_until,
                "seen_ws_events": dict(list(self.seen_ws_events.items())[-500:]),
                "saved_at": int(time.time()),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception as exc:
            logger.debug("Ошибка сохранения %s: %s", self.state_path, exc)

    def can_spend_fomo_holders(self, is_auto: bool = False, max_daily_auto: int = 20) -> bool:
        """Дневной предохранитель FOMO-кредитов: max 20 авто-вызовов/сутки + пауза при 402."""
        now_ts = time.time()
        if self.fomo_credits_exhausted_until > now_ts:
            return False
        if not is_auto:
            return True
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.fomo_holders_day != today:
            self.fomo_holders_day = today
            self.fomo_holders_auto_calls = 0
        return self.fomo_holders_auto_calls < max_daily_auto

    def record_fomo_holders_call(self, is_auto: bool = False) -> None:
        if not is_auto:
            return
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        if self.fomo_holders_day != today:
            self.fomo_holders_day = today
            self.fomo_holders_auto_calls = 0
        self.fomo_holders_auto_calls += 1
        self.save_state()

    def mark_fomo_credits_exhausted(self, hours: float = 6.0) -> None:
        self.fomo_credits_exhausted_until = time.time() + hours * 3600.0
        self.save_state()

    def mark_ws_event_seen(self, event_id: str) -> bool:
        """Возвращает True, если WS-событие новое (и запоминает его); False — если дубль."""
        if not event_id:
            return False
        if event_id in self.seen_ws_events:
            return False
        self.seen_ws_events[event_id] = time.time()
        return True

    def cache_alert_html(
        self,
        chat_id: str,
        message_id: int,
        html_text: str,
        reply_markup: dict[str, Any] | None = None,
        is_photo: bool | None = None,
    ) -> None:
        key = f"{chat_id}:{int(message_id)}"
        self.alert_html_cache.pop(key, None)
        self.alert_html_cache[key] = html_text
        if len(self.alert_html_cache) > 60:
            for old_k in list(self.alert_html_cache.keys())[:-60]:
                self.alert_html_cache.pop(old_k, None)
        if isinstance(reply_markup, dict):
            self.alert_markup_cache.pop(key, None)
            self.alert_markup_cache[key] = reply_markup
            if len(self.alert_markup_cache) > 60:
                for old_k in list(self.alert_markup_cache.keys())[:-60]:
                    self.alert_markup_cache.pop(old_k, None)
        if is_photo is not None:
            self.alert_is_photo[key] = bool(is_photo)
            if len(self.alert_is_photo) > 60:
                for old_k in list(self.alert_is_photo.keys())[:-60]:
                    self.alert_is_photo.pop(old_k, None)

    def get_cached_alert_html(self, chat_id: str, message_id: int) -> str | None:
        return self.alert_html_cache.get(f"{chat_id}:{int(message_id)}")

    def get_cached_alert_markup(self, chat_id: str, message_id: int) -> dict[str, Any] | None:
        return self.alert_markup_cache.get(f"{chat_id}:{int(message_id)}")

    def is_cached_alert_photo(self, chat_id: str, message_id: int) -> bool:
        return bool(self.alert_is_photo.get(f"{chat_id}:{int(message_id)}", False))

    def set_token_sec_text(self, token_address: str, sec_text: str) -> None:
        rec = self.tracked_alerts.get(token_address.lower())
        if rec is not None and sec_text:
            rec["sec_text"] = sec_text

    def set_token_dev_meta(self, token_address: str, creator_wallet: str, total_supply_raw: int = 0) -> None:
        """Запоминает адрес дева и totalSupply токена для 5-сек живого DEV DUMP радара ($0)."""
        rec = self.tracked_alerts.get(token_address.lower())
        if rec is None:
            return
        cw = (creator_wallet or "").strip().lower()
        changed = False
        if cw.startswith("0x") and len(cw) == 42 and rec.get("creator_wallet") != cw:
            rec["creator_wallet"] = cw
            changed = True
        if total_supply_raw > 0 and int(rec.get("total_supply_raw") or 0) != int(total_supply_raw):
            rec["total_supply_raw"] = int(total_supply_raw)
            changed = True
        if changed:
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
    ) -> None:
        """Запоминает алертованный токен и кошельки вошедших китов для Smart Exit, DCA, Потока и 2x/3x/5x/10x."""
        t_key = token_address.lower()
        w_key = buyer_wallet.lower()
        rec = self.tracked_alerts.get(t_key)
        if rec is None:
            rec = {
                "symbol": symbol,
                "entry_mcap": entry_mcap,
                "targets": list(targets),
                "buyers_wallets": {},
                "exited_handles": set(),
                "exited_usd": {},
                "alerted_at_ts": time.time(),
                "sec_text": "",
                "pool_address": pool_address.lower(),
                "creator_wallet": "",
                "total_supply_raw": 0,
                "exit_events_ts": [],
                "mass_exit_alerted_at": 0.0,
                "dev_dump_alerted_txs": [],
                "auto_refreshed_marks": set(),
            }
            self.tracked_alerts[t_key] = rec
        else:
            if targets:
                rec["targets"] = list(targets)
            if not rec.get("entry_mcap") and entry_mcap > 0:
                rec["entry_mcap"] = entry_mcap
            if pool_address and not rec.get("pool_address"):
                rec["pool_address"] = pool_address.lower()
        if w_key.startswith("0x") and len(w_key) == 42:
            rec["buyers_wallets"][w_key] = handle
        self.save_state()

    def add_buyer_to_tracked(self, token_address: str, buyer_wallet: str, handle: str) -> None:
        rec = self.tracked_alerts.get(token_address.lower())
        w_key = buyer_wallet.lower()
        if rec is not None and w_key.startswith("0x") and len(w_key) == 42:
            rec["buyers_wallets"][w_key] = handle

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
            dec = int(res, 16) if res and res != "0x" else 18
            if dec < 0 or dec > 36:
                dec = 18
        except Exception:
            dec = 18
        self._decimals_cache[token_addr] = dec
        return dec

    async def _get_token_balance_raw(self, client: httpx.AsyncClient, token_addr: str, holder_addr: str) -> int:
        """Читает balanceOf(holder) напрямую через RPC (для показа остатка у дева после DEV DUMP)."""
        h_clean = holder_addr.lower().removeprefix("0x")
        if len(h_clean) != 40:
            return 0
        try:
            res = await self._rpc_call(
                client,
                "eth_call",
                [{"to": token_addr, "data": "0x70a08231" + ("0" * 24) + h_clean}, "latest"],
            )
            return int(res, 16) if res and res != "0x" else 0
        except Exception:
            return 0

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

        from_block = max(self.last_block + 1, head - 2500)
        self.last_block = head
        self._last_block_range = (from_block, head)

        try:
            logs = await self._rpc_call(
                client,
                "eth_getLogs",
                [
                    {
                        "fromBlock": hex(from_block),
                        "toBlock": hex(head),
                        "topics": [ERC20_TRANSFER_TOPIC, None, topics_to],
                    }
                ],
            )
            self.last_rpc_ok_mono = time.monotonic()
            self.rpc_consecutive_errors = 0
            self.rpc_alert_sent = False
        except Exception as exc:
            self.rpc_consecutive_errors += 1
            logger.warning("ElysiumFomoRadar eth_getLogs error: %s", exc)
            return []

        if not isinstance(logs, list) or not logs:
            return []

        # Очистка старых кулдаунов (>60 мин)
        now = time.monotonic()
        for k in [k for k, ts in self._recent_alerts.items() if now - ts > 3600.0]:
            self._recent_alerts.pop(k, None)

        # Группируем входящие трансферы по (txHash, token_addr, kol_addr)
        grouped: dict[tuple[str, str, str], int] = {}
        for lg in logs:
            token_addr = str(lg.get("address") or "").lower()
            if not token_addr or token_addr in IGNORED_ELYSIUM_TOKENS:
                continue
            topics = lg.get("topics") or []
            if len(topics) < 3:
                continue
            kol_addr = "0x" + str(topics[2])[26:].lower()
            tx_hash = str(lg.get("transactionHash") or "").lower()
            raw_amt = int(str(lg.get("data") or "0x0"), 16)
            if raw_amt > 0 and tx_hash:
                grouped[(tx_hash, token_addr, kol_addr)] = (
                    grouped.get((tx_hash, token_addr, kol_addr), 0) + raw_amt
                )

        if not grouped:
            return []

        receipt_cache: dict[str, dict[str, Any] | None] = {}
        confirmed_events: list[dict[str, Any]] = []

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

            if tx_hash not in receipt_cache:
                try:
                    receipt_cache[tx_hash] = await self._rpc_call(
                        client, "eth_getTransactionReceipt", [tx_hash]
                    )
                except Exception:
                    receipt_cache[tx_hash] = None

            rcpt = receipt_cache.get(tx_hash)
            if not isinstance(rcpt, dict):
                continue

            rcpt_logs = rcpt.get("logs") or []
            # 1. Анти-аирдроп проверка: в транзакции обязан быть реальный Swap на DEX
            has_dex_swap = any(
                (rl.get("topics") or [""])[0].lower() in DEX_SWAP_TOPICS
                for rl in rcpt_logs
            )
            if not has_dex_swap:
                continue

            # 2. Анти-арбитраж / MEV: если в ЭТОЙ ЖЕ транзакции кошелёк сразу отправил этот же токен наружу — это арб/сэндвич-бот, скипаем!
            has_same_tx_sell = any(
                str(rl.get("address") or "").lower() == token_addr
                and len(rl.get("topics") or []) >= 3
                and str((rl.get("topics") or [""])[0]).lower() == ERC20_TRANSFER_TOPIC
                and ("0x" + str((rl.get("topics") or ["", "", ""])[1])[26:].lower()) == kol_addr
                for rl in rcpt_logs
            )
            if has_same_tx_sell:
                continue

            # 3. В транзакции не должно быть массовой рассылки этого токена десяткам получателей
            unique_recipients = {
                "0x" + str((rl.get("topics") or ["", "", ""])[2])[26:].lower()
                for rl in rcpt_logs
                if str(rl.get("address") or "").lower() == token_addr
                and len(rl.get("topics") or []) >= 3
            }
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
        Отслеживает продажи (Smart Exit) FOMO-китов, которые ранее заходили в алертованные токены.
        Делает 1 лёгкий eth_getLogs только по активным алертованным токенам и их покупателям ($0).
        """
        if not self._last_block_range or not self.tracked_alerts:
            return []

        now = time.monotonic()
        now_ts = time.time()
        self._prune_state()
        for k in [k for k, ts in self._recent_exits.items() if now - ts > 900.0]:
            self._recent_exits.pop(k, None)

        # Для Smart Exit берём активные не-замученные токены не старше 6ч
        active_exit_tokens = {
            k: v
            for k, v in self.tracked_alerts.items()
            if not self.is_token_muted(k)
            and (now_ts - float(v.get("alerted_at_ts") or 0.0)) <= 6 * 3600.0
        }
        if not active_exit_tokens:
            return []

        token_addrs = list(active_exit_tokens.keys())
        all_wallets: set[str] = set()
        for rec in active_exit_tokens.values():
            all_wallets.update(rec.get("buyers_wallets", {}).keys())
            cw = str(rec.get("creator_wallet") or "").lower()
            if cw.startswith("0x") and len(cw) == 42:
                all_wallets.add(cw)
        if not all_wallets:
            return []

        topics_from = ["0x" + ("0" * 24) + w[2:] for w in all_wallets if w.startswith("0x") and len(w) == 42]
        from_block, head = self._last_block_range

        try:
            logs = await self._rpc_call(
                client,
                "eth_getLogs",
                [
                    {
                        "fromBlock": hex(from_block),
                        "toBlock": hex(head),
                        "address": token_addrs,
                        "topics": [ERC20_TRANSFER_TOPIC, topics_from, None],
                    }
                ],
            )
        except Exception as exc:
            logger.debug("ElysiumFomoRadar poll_new_exits eth_getLogs error: %s", exc)
            return []

        if not isinstance(logs, list) or not logs:
            return []

        grouped: dict[tuple[str, str, str], int] = {}
        for lg in logs:
            token_addr = str(lg.get("address") or "").lower()
            rec = self.tracked_alerts.get(token_addr)
            if not rec:
                continue
            topics = lg.get("topics") or []
            if len(topics) < 3:
                continue
            seller_addr = "0x" + str(topics[1])[26:].lower()
            is_known_buyer = seller_addr in rec.get("buyers_wallets", {})
            is_creator = bool(rec.get("creator_wallet")) and (seller_addr == str(rec.get("creator_wallet")).lower())
            if not (is_known_buyer or is_creator):
                continue
            tx_hash = str(lg.get("transactionHash") or "").lower()
            raw_amt = int(str(lg.get("data") or "0x0"), 16)
            if raw_amt > 0 and tx_hash:
                grouped[(tx_hash, token_addr, seller_addr)] = (
                    grouped.get((tx_hash, token_addr, seller_addr), 0) + raw_amt
                )

        if not grouped:
            return []

        receipt_cache: dict[str, dict[str, Any] | None] = {}
        confirmed_exits: list[dict[str, Any]] = []

        for (tx_hash, token_addr, seller_addr), raw_amt in grouped.items():
            rec = self.tracked_alerts.get(token_addr)
            if not rec:
                continue
            creator_w = str(rec.get("creator_wallet") or "").lower()
            is_dev_seller = bool(creator_w) and (seller_addr == creator_w)
            handle = "DEV" if is_dev_seller else str(rec["buyers_wallets"].get(seller_addr) or "")
            if not handle:
                continue

            if is_dev_seller:
                if tx_hash in (rec.get("dev_dump_alerted_txs") or []):
                    continue
            else:
                # Один SMART EXIT на уникального кита в рамках 6ч окна токена (без дублей при дробных продажах)
                if handle.lower() in rec.get("exited_handles", set()):
                    continue
                dedupe_key = (handle.lower(), token_addr)
                if dedupe_key in self._recent_exits:
                    continue

            if tx_hash not in receipt_cache:
                try:
                    receipt_cache[tx_hash] = await self._rpc_call(
                        client, "eth_getTransactionReceipt", [tx_hash]
                    )
                except Exception:
                    receipt_cache[tx_hash] = None

            rcpt = receipt_cache.get(tx_hash)
            if not isinstance(rcpt, dict):
                continue

            has_dex_swap = any(
                (rl.get("topics") or [""])[0].lower() in DEX_SWAP_TOPICS
                for rl in (rcpt.get("logs") or [])
            )
            if not has_dex_swap:
                continue

            decimals = await self._get_decimals(client, token_addr)
            token_amount = raw_amt / (10 ** decimals)

            if is_dev_seller:
                supply_raw = int(rec.get("total_supply_raw") or 0)
                dumped_pct = (raw_amt / supply_raw * 100.0) if supply_raw > 0 else 0.0
                rem_raw = await self._get_token_balance_raw(client, token_addr, creator_w)
                rem_pct = (rem_raw / supply_raw * 100.0) if supply_raw > 0 else 0.0
                rec.setdefault("dev_dump_alerted_txs", []).append(tx_hash)
                confirmed_exits.append(
                    {
                        "chain_id": "elysium",
                        "token_address": token_addr,
                        "token_amount": token_amount,
                        "tx_hash": tx_hash,
                        "handle": "DEV",
                        "wallet": seller_addr,
                        "alert_meta": rec,
                        "is_dev_dump": True,
                        "dumped_pct": round(dumped_pct, 2),
                        "dev_remaining_pct": round(rem_pct, 2),
                    }
                )
            else:
                self._recent_exits[(handle.lower(), token_addr)] = now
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
                    }
                )

        return confirmed_exits
