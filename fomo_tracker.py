from __future__ import annotations

import json
import logging
import re
import time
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
        self.mature_tokens: set[str] = set()
        self.ai_sent_at: dict[str, float] = {}
        self.onchain_sent_at: dict[str, float] = {}
        # Smart Exit tracking: token_lower -> metadata of alerted tokens (6h window)
        self.tracked_alerts: dict[str, dict[str, Any]] = {}
        self._recent_exits: dict[tuple[str, str], float] = {}
        self._last_block_range: tuple[int, int] | None = None
        self._decimals_cache: dict[str, int] = {}
        self.load_state()

    def _prune_state(self) -> None:
        now_ts = time.time()
        for ca in list(self.token_buyers.keys()):
            ttl = 24 * 3600.0 if ca in self.mature_tokens else 12 * 3600.0
            if now_ts - float(self.token_updated_at.get(ca) or 0.0) > ttl:
                self.token_buyers.pop(ca, None)
                self.alerted_milestones.pop(ca, None)
                self.token_updated_at.pop(ca, None)
                self.mature_tokens.discard(ca)
        for ca in [k for k, ts in self.ai_sent_at.items() if now_ts - ts > 24 * 3600.0]:
            self.ai_sent_at.pop(ca, None)
        for ca in [k for k, ts in self.onchain_sent_at.items() if now_ts - ts > 24 * 3600.0]:
            self.onchain_sent_at.pop(ca, None)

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
                self.mature_tokens = {str(x).lower() for x in (raw.get("mature_tokens") or [])}
                self.ai_sent_at = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("ai_sent_at") or {}).items()
                }
                self.onchain_sent_at = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("onchain_sent_at") or {}).items()
                }
                self._prune_state()
                logger.info(
                    "Загружен кэш FOMO-радара: %d активных токенов, %d AI-сводок, %d ончейн-проверок",
                    len(self.token_buyers),
                    len(self.ai_sent_at),
                    len(self.onchain_sent_at),
                )
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s", self.state_path, exc)

    def save_state(self) -> None:
        if not self.state_path:
            return
        try:
            self._prune_state()
            tmp = self.state_path.with_suffix(".tmp")
            payload = {
                "token_buyers": self.token_buyers,
                "alerted_milestones": {k: sorted(v) for k, v in self.alerted_milestones.items()},
                "token_updated_at": self.token_updated_at,
                "mature_tokens": sorted(self.mature_tokens),
                "ai_sent_at": self.ai_sent_at,
                "onchain_sent_at": self.onchain_sent_at,
                "saved_at": int(time.time()),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception as exc:
            logger.debug("Ошибка сохранения %s: %s", self.state_path, exc)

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
    ) -> None:
        """Запоминает алертованный токен и кошельки вошедших китов для отслеживания Smart Exit (продаж)."""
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
                "alerted_at": time.monotonic(),
            }
            self.tracked_alerts[t_key] = rec
        else:
            # Обновляем targets, чтобы реплаить на самый свежий алерт (напр. КОМБО)
            if targets:
                rec["targets"] = list(targets)
        if w_key.startswith("0x") and len(w_key) == 42:
            rec["buyers_wallets"][w_key] = handle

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

    async def poll_new_buys(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        """Возвращает список подтверждённых новых покупок FOMO-трейдеров на Elysium."""
        topics_to = self.directory.padded_evm_topics()
        if not topics_to:
            return []

        try:
            head_hex = await self._rpc_call(client, "eth_blockNumber", [])
            head = int(head_hex, 16)
        except Exception as exc:
            logger.debug("ElysiumFomoRadar eth_blockNumber error: %s", exc)
            return []

        if self.last_block is None:
            # При старте сканируем последние ~2 минуты блоков и запоминаем позицию
            self.last_block = max(0, head - 120)

        if head <= self.last_block:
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
        except Exception as exc:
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
            trader = self.directory.lookup_wallet(kol_addr)
            if not trader:
                continue
            handle = str(trader["handle"])
            dedupe_key = (handle.lower(), token_addr)
            if dedupe_key in self._recent_alerts:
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

            # 2. В транзакции не должно быть массовой рассылки этого токена десяткам получателей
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
        for k in [k for k, v in self.tracked_alerts.items() if now - float(v.get("alerted_at") or 0.0) > 6 * 3600.0]:
            self.tracked_alerts.pop(k, None)
        for k in [k for k, ts in self._recent_exits.items() if now - ts > 900.0]:
            self._recent_exits.pop(k, None)

        if not self.tracked_alerts:
            return []

        token_addrs = list(self.tracked_alerts.keys())
        all_wallets: set[str] = set()
        for rec in self.tracked_alerts.values():
            all_wallets.update(rec.get("buyers_wallets", {}).keys())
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
            if seller_addr not in rec.get("buyers_wallets", {}):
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
            handle = str(rec["buyers_wallets"].get(seller_addr) or "")
            if not handle:
                continue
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
            self._recent_exits[dedupe_key] = now

            confirmed_exits.append(
                {
                    "chain_id": "elysium",
                    "token_address": token_addr,
                    "token_amount": token_amount,
                    "tx_hash": tx_hash,
                    "handle": handle,
                    "wallet": seller_addr,
                    "alert_meta": rec,
                }
            )

        return confirmed_exits
