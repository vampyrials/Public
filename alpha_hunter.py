from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("dexscreener-bot")

ELYSIUM_EXPLORER_API = "https://elysium.kinetiq.xyz/explorer/api"
ELYSIUM_RPC_URL = "https://rpc.elysium.kinetiq.xyz"
ERC20_TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
ZERO_TOPIC = "0x" + ("0" * 64)

BURN_AND_SYSTEM_ADDRS = {
    "0x0000000000000000000000000000000000000000",
    "0x000000000000000000000000000000000000dead",
    "0x0000000000000000000000000000000000000001",
    "0x0000000000000000000000000000000000000002",
    "0x4200000000000000000000000000000000000006",  # WETH
}


class AlphaHunter:
    """
    Движок опережающей альфы для Elysium ($0, открытый Explorer API + RPC):
    1. SHADOW SMART: анализирует ранних покупателей ракет (2.5x+ или $400K+ MCap),
       находит скрытые EOA-кошельки вне базы FOMO, которые засветились на 2+ ракетах подряд,
       и отслеживает их новые покупки в реальном времени.
    2. WINNER DEV RADAR: запоминает создателей успешных токенов ($400K+ или 4x+) и
       ловит их новые деплои (как прямые, так и через фабрики) в первые минуты запуска.
    """

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.winner_devs: dict[str, dict[str, Any]] = {}
        self.known_factories: set[str] = set()
        self.early_candidates: dict[str, dict[str, Any]] = {}
        self.shadow_wallets: dict[str, dict[str, Any]] = {}
        self.analyzed_winners: dict[str, float] = {}
        self.alerted_dev_deploys: dict[str, float] = {}
        self._last_dev_poll_mono: float = 0.0
        self._dev_poll_cursor: int = 0
        self._analyze_lock = asyncio.Lock()
        self.load()

    def load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.winner_devs = {
                    str(k).lower(): dict(v)
                    for k, v in (raw.get("winner_devs") or {}).items()
                    if isinstance(v, dict)
                }
                self.known_factories = {
                    str(x).lower() for x in (raw.get("known_factories") or []) if str(x).startswith("0x")
                }
                self.early_candidates = {
                    str(k).lower(): dict(v)
                    for k, v in (raw.get("early_candidates") or {}).items()
                    if isinstance(v, dict)
                }
                self.shadow_wallets = {
                    str(k).lower(): dict(v)
                    for k, v in (raw.get("shadow_wallets") or {}).items()
                    if isinstance(v, dict)
                }
                self.analyzed_winners = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("analyzed_winners") or {}).items()
                }
                self.alerted_dev_deploys = {
                    str(k).lower(): float(v)
                    for k, v in (raw.get("alerted_dev_deploys") or {}).items()
                }
                logger.info(
                    "🕵️ Загружен AlphaHunter: %d Shadow-кошельков, %d Winner-девов, %d кандидатов",
                    len(self.shadow_wallets),
                    len(self.winner_devs),
                    len(self.early_candidates),
                )
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s", self.state_path, exc)

    def save(self) -> None:
        try:
            now_ts = time.time()
            # Ограничиваем размеры, чтобы JSON оставался лёгким на GitHub
            if len(self.early_candidates) > 600:
                sorted_c = sorted(
                    self.early_candidates.items(),
                    key=lambda kv: (len(kv[1].get("wins") or []), float(kv[1].get("updated_at") or 0.0)),
                    reverse=True,
                )
                self.early_candidates = dict(sorted_c[:500])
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
            for k in [k for k, ts in self.alerted_dev_deploys.items() if now_ts - ts > 7 * 86400.0]:
                self.alerted_dev_deploys.pop(k, None)

            tmp = self.state_path.with_suffix(".tmp")
            payload = {
                "winner_devs": self.winner_devs,
                "known_factories": sorted(self.known_factories),
                "early_candidates": self.early_candidates,
                "shadow_wallets": self.shadow_wallets,
                "analyzed_winners": self.analyzed_winners,
                "alerted_dev_deploys": self.alerted_dev_deploys,
                "saved_at": int(now_ts),
            }
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_path)
        except Exception as exc:
            logger.debug("Ошибка сохранения %s: %s", self.state_path, exc)

    def shadow_wallet_set(self) -> set[str]:
        return set(self.shadow_wallets.keys())

    def lookup_shadow(self, wallet: str) -> dict[str, Any] | None:
        return self.shadow_wallets.get(wallet.lower())

    async def _explorer_get(self, client: httpx.AsyncClient, params: dict[str, Any]) -> Any:
        try:
            r = await client.get(ELYSIUM_EXPLORER_API, params=params, timeout=12.0)
            if r.status_code != 200:
                return None
            return r.json()
        except Exception:
            return None

    async def _batch_is_eoa(self, client: httpx.AsyncClient, addrs: list[str]) -> dict[str, bool]:
        """Одним RPC-батчем проверяет, какие адреса — живые EOA (включая EIP-7702 0xef0100)."""
        clean = [a.lower() for a in addrs if a.startswith("0x") and len(a) == 42]
        if not clean:
            return {}
        out: dict[str, bool] = {}
        for i in range(0, len(clean), 35):
            chunk = clean[i : i + 35]
            batch = [
                {"jsonrpc": "2.0", "id": idx + 1, "method": "eth_getCode", "params": [a, "latest"]}
                for idx, a in enumerate(chunk)
            ]
            try:
                r = await client.post(
                    ELYSIUM_RPC_URL,
                    json=batch,
                    headers={"Content-Type": "application/json", "User-Agent": "launch-check/0.1"},
                    timeout=12.0,
                )
                if r.status_code == 200 and isinstance(r.json(), list):
                    by_id = {int(item.get("id", 0)): str(item.get("result") or "0x") for item in r.json() if isinstance(item, dict)}
                    for idx, a in enumerate(chunk):
                        code = by_id.get(idx + 1, "0x").lower()
                        out[a] = (len(code) <= 2) or code.startswith("0xef0100")
            except Exception:
                pass
        return out

    async def _is_human_cadence(self, client: httpx.AsyncClient, wallet: str) -> bool:
        """Анти-бот фильтр: проверяет последние 50 tx кошелька — если они уложены в < 6 часов (>200 tx/день), это снайпер-бот."""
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
        txs = res.get("result") if isinstance(res, dict) else None
        if not isinstance(txs, list) or len(txs) < 40:
            return True
        try:
            newest = int(txs[0].get("timeStamp") or 0)
            oldest = int(txs[-1].get("timeStamp") or 0)
            span_s = max(0, newest - oldest)
            # 50 транзакций быстрее чем за 6 часов -> автоматический бот/MEV, отсекаем!
            if newest > 0 and oldest > 0 and span_s < 6 * 3600:
                return False
        except Exception:
            pass
        return True

    async def analyze_winner_token(
        self,
        client: httpx.AsyncClient,
        token_address: str,
        symbol: str,
        peak_mcap: float,
        peak_mult: float,
        fomo_dir: Any = None,
    ) -> dict[str, Any]:
        """
        Разбирает токен-победитель на Elysium:
        - запоминает его дева (если >= $400K или >= 4x);
        - находит ранних EOA-покупателей вне FOMO и повышает повторяющихся в SHADOW SMART.
        """
        ca = token_address.lower()
        if not ca.startswith("0x") or len(ca) != 42:
            return {"skipped": True}
        if ca in self.analyzed_winners:
            return {"skipped": True}
        if peak_mult < 2.5 and peak_mcap < 400_000.0:
            return {"skipped": True}

        async with self._analyze_lock:
            if ca in self.analyzed_winners:
                return {"skipped": True}
            self.analyzed_winners[ca] = time.time()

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

            creator = ""
            factory = ""
            if isinstance(creation_res, dict) and isinstance(creation_res.get("result"), list) and creation_res["result"]:
                c0 = creation_res["result"][0]
                creator = str(c0.get("contractCreator") or "").lower()
                factory = str(c0.get("contractFactory") or "").lower()
                if factory.startswith("0x") and len(factory) == 42:
                    self.known_factories.add(factory)

            top_holders: set[str] = set()
            if isinstance(holders_res, dict) and isinstance(holders_res.get("result"), list):
                for h in holders_res["result"]:
                    ha = str(h.get("TokenHolderAddress") or "").lower()
                    if ha.startswith("0x") and len(ha) == 42:
                        top_holders.add(ha)

            # Собираем ранних получателей токена из первых 150 трансферов (первые ~30 мин жизни)
            early_order: list[str] = []
            seen_early: set[str] = set()
            first_ts: int | None = None
            if isinstance(tx_res, dict) and isinstance(tx_res.get("result"), list):
                for tx in tx_res["result"]:
                    try:
                        ts = int(tx.get("timeStamp") or 0)
                    except Exception:
                        ts = 0
                    if ts > 0 and first_ts is None:
                        first_ts = ts
                    if first_ts and ts > 0 and (ts - first_ts) > 1800:
                        break
                    to_addr = str(tx.get("to") or "").lower()
                    if (
                        not to_addr.startswith("0x")
                        or len(to_addr) != 42
                        or to_addr in BURN_AND_SYSTEM_ADDRS
                        or to_addr in {ca, creator, factory}
                        or to_addr in seen_early
                    ):
                        continue
                    seen_early.add(to_addr)
                    early_order.append(to_addr)

            # Проверяем EOA одним батчем (включая creator)
            to_check = list(early_order[:45])
            if creator.startswith("0x") and len(creator) == 42:
                to_check.append(creator)
            is_eoa_map = await self._batch_is_eoa(client, to_check)

            added_dev = False
            if (
                creator
                and creator not in BURN_AND_SYSTEM_ADDRS
                and is_eoa_map.get(creator, False)
                and (peak_mcap >= 400_000.0 or peak_mult >= 4.0)
            ):
                prev_d = self.winner_devs.get(creator)
                if not prev_d or peak_mcap > float(prev_d.get("peak_mcap") or 0.0):
                    self.winner_devs[creator] = {
                        "symbol": symbol,
                        "token_address": ca,
                        "peak_mcap": round(peak_mcap, 1),
                        "peak_mult": round(peak_mult, 2),
                        "factory": factory,
                        "added_at": int(time.time()),
                    }
                    added_dev = True

            promoted_shadows: list[str] = []
            # Берём максимум 20 ранних EOA (приоритет тем, кто ещё в Топ-50 холдеров)
            early_eoas = [a for a in early_order[:45] if is_eoa_map.get(a, False)]
            early_eoas.sort(key=lambda a: (0 if a in top_holders else 1))
            early_eoas = early_eoas[:20]

            win_entry = {
                "symbol": symbol,
                "token_address": ca,
                "peak_mult": round(peak_mult, 2),
                "peak_mcap": round(peak_mcap, 1),
            }
            now_ts = int(time.time())

            for w in early_eoas:
                # Нам нужны СКРЫТЫЕ кошельки вне базы FOMO
                if fomo_dir is not None and fomo_dir.lookup_wallet(w):
                    continue
                cand = self.early_candidates.setdefault(w, {"wins": [], "updated_at": now_ts})
                wins = cand.setdefault("wins", [])
                if any(str(x.get("token_address") or "").lower() == ca for x in wins):
                    continue
                wins.append(win_entry)
                cand["updated_at"] = now_ts

                if len(wins) >= 3:
                    if w not in self.shadow_wallets:
                        is_human = await self._is_human_cadence(client, w)
                        if not is_human:
                            cand["rejected_bot"] = True
                            continue
                        promoted_shadows.append(w)
                    self.shadow_wallets[w] = {
                        "wins": list(wins[-6:]),
                        "promoted_at": now_ts,
                    }

            self.save()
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
            rcpt = (r.json() or {}).get("result")
            if not isinstance(rcpt, dict):
                return None
            c_addr = str(rcpt.get("contractAddress") or "").lower()
            if c_addr.startswith("0x") and len(c_addr) == 42:
                return c_addr
            for lg in rcpt.get("logs") or []:
                topics = lg.get("topics") or []
                if (
                    len(topics) >= 3
                    and str(topics[0]).lower() == ERC20_TRANSFER_TOPIC
                    and str(topics[1]).lower() == ZERO_TOPIC
                ):
                    addr = str(lg.get("address") or "").lower()
                    if addr.startswith("0x") and len(addr) == 42 and addr not in BURN_AND_SYSTEM_ADDRS:
                        return addr
        except Exception:
            pass
        return None

    async def poll_winner_dev_launches(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        """Раз в 3 мин проверяет до 10 Winner-девов на новые деплои контрактов/токенов."""
        if not self.winner_devs:
            return []
        now_mono = time.monotonic()
        if now_mono - self._last_dev_poll_mono < 180.0:
            return []
        self._last_dev_poll_mono = now_mono

        devs_list = list(self.winner_devs.items())
        batch_size = min(10, len(devs_list))
        start = self._dev_poll_cursor % len(devs_list)
        selected = [devs_list[(start + i) % len(devs_list)] for i in range(batch_size)]
        self._dev_poll_cursor = (start + batch_size) % len(devs_list)

        now_ts = time.time()
        launches: list[dict[str, Any]] = []
        dirty = False

        for dev_addr, meta in selected:
            res = await self._explorer_get(
                client,
                {
                    "module": "account",
                    "action": "txlist",
                    "address": dev_addr,
                    "page": 1,
                    "offset": 5,
                    "sort": "desc",
                },
            )
            txs = res.get("result") if isinstance(res, dict) else None
            if not isinstance(txs, list):
                continue

            prev_token = str(meta.get("token_address") or "").lower()
            dev_factory = str(meta.get("factory") or "").lower()

            for tx in txs:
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

                new_ca: str | None = None
                if not to_addr and direct_ca.startswith("0x") and len(direct_ca) == 42:
                    new_ca = direct_ca
                elif to_addr and (to_addr == dev_factory or to_addr in self.known_factories):
                    new_ca = await self._extract_minted_token_from_tx(client, tx_hash)

                if not new_ca or new_ca == prev_token or new_ca in self.alerted_dev_deploys:
                    continue

                self.alerted_dev_deploys[new_ca] = now_ts
                dirty = True
                launches.append(
                    {
                        "dev_addr": dev_addr,
                        "prev_symbol": str(meta.get("symbol") or "TOKEN"),
                        "prev_mcap": float(meta.get("peak_mcap") or 0.0),
                        "prev_mult": float(meta.get("peak_mult") or 0.0),
                        "new_token_address": new_ca,
                        "tx_hash": tx_hash,
                    }
                )

        if dirty:
            self.save()
        return launches
