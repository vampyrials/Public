from __future__ import annotations

import base64
from datetime import datetime, timezone
import json
import logging
import os
import time
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("dexscreener-bot")

DEX_TOKENS_BATCH_URL = "https://api.dexscreener.com/latest/dex/tokens/{addresses}"
FINALIZE_AFTER_SECONDS = 6 * 3600.0  # 6 часов отслеживаем пик, затем фиксируем результат в рейтинг
EVAL_INTERVAL_SECONDS = 300.0        # Раз в 5 минут обновляем пики активных сделок


class TraderStatsEngine:
    """
    Самообучающийся движок авто-винрейтов FOMO-трейдеров:
    - записывает каждую покупку FOMO-кошелька (entry_mcap, buy_usd);
    - каждые 5 минут обновляет пик капы по самому ликвидному пулу на DexScreener;
    - через 6 часов (или при раге ликвидности) фиксирует итог в статистику трейдера;
    - динамически присваивает статус ⭐️ VIP (WR >= 30%) или 🔇 MUTE (WR <= 18% на 12+ сделках).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.traders: dict[str, dict[str, Any]] = {}
        self.active_trades: dict[str, dict[str, Any]] = {}
        self.recent_closed: list[dict[str, Any]] = []
        self.last_digest_day: str = ""
        self._last_eval_monotonic: float = 0.0
        self.load()

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.traders = raw.get("traders") or {}
                self.active_trades = raw.get("active_trades") or {}
                self.recent_closed = raw.get("recent_closed") or []
                self.last_digest_day = str(raw.get("last_digest_day") or "")
                logger.info(
                    "Загружена статистика винрейтов: %d трейдеров, %d активных токенов на трекинге",
                    len(self.traders),
                    len(self.active_trades),
                )
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s", self.path, exc)

    def save(self) -> None:
        try:
            tmp = self.path.with_suffix(".tmp")
            payload = {
                "traders": self.traders,
                "active_trades": self.active_trades,
                "recent_closed": self.recent_closed[-300:],
                "last_digest_day": self.last_digest_day,
                "updated_at": int(time.time()),
            }
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            tmp.replace(self.path)
        except Exception as exc:
            logger.error("Ошибка сохранения %s: %s", self.path, exc)

    def record_entry(
        self,
        chain_id: str,
        token_address: str,
        symbol: str,
        handle: str,
        entry_mcap: float,
        buy_usd: float,
        entry_liq: float = 0.0,
    ) -> None:
        """Записывает вход FOMO-трейдера для последующего автоматического расчёта статистики."""
        if entry_mcap <= 0 or not handle:
            return
        t_key = f"{chain_id.lower()}:{token_address.lower()}"
        h_key = handle.lower()
        now_ts = time.time()

        trade = self.active_trades.setdefault(
            t_key,
            {
                "chain_id": chain_id.lower(),
                "token_address": token_address.lower(),
                "symbol": symbol,
                "peak_mcap": entry_mcap,
                "last_mcap": entry_mcap,
                "last_liq": max(0.0, float(entry_liq)),
                "last_checked_ts": now_ts,
                "checked_once": False,
                "alerted": False,
                "alert_mcap": 0.0,
                "alert_ts": 0.0,
                "entries": {},
            },
        )
        trade["peak_mcap"] = max(float(trade.get("peak_mcap") or 0.0), entry_mcap)
        if entry_liq > 0 and float(trade.get("last_liq") or 0.0) <= 0:
            trade["last_liq"] = float(entry_liq)

        # Фиксируем только первый вход этого трейдера в этот токен в рамках окна
        if h_key not in trade["entries"]:
            trade["entries"][h_key] = {
                "handle": handle,
                "entry_mcap": entry_mcap,
                "buy_usd": buy_usd,
                "entry_ts": now_ts,
                "finalized": False,
            }
            self.save()

    def mark_alerted(
        self,
        chain_id: str,
        token_address: str,
        symbol: str,
        alert_mcap: float,
        alert_liq: float = 0.0,
    ) -> None:
        """Помечает токен как реально вышедший алертом в группу (только такие идут в дайджест)."""
        if alert_mcap <= 0:
            return
        t_key = f"{chain_id.lower()}:{token_address.lower()}"
        now_ts = time.time()
        trade = self.active_trades.get(t_key)
        if trade is None:
            trade = {
                "chain_id": chain_id.lower(),
                "token_address": token_address.lower(),
                "symbol": symbol,
                "peak_mcap": alert_mcap,
                "last_mcap": alert_mcap,
                "last_liq": max(0.0, float(alert_liq)),
                "last_checked_ts": now_ts,
                "checked_once": False,
                "alerted": True,
                "alert_mcap": alert_mcap,
                "alert_ts": now_ts,
                "entries": {},
            }
            self.active_trades[t_key] = trade
        else:
            trade["alerted"] = True
            if not float(trade.get("alert_mcap") or 0.0):
                trade["alert_mcap"] = alert_mcap
                trade["alert_ts"] = now_ts
            trade["peak_mcap"] = max(float(trade.get("peak_mcap") or 0.0), alert_mcap)
            if alert_liq > 0 and float(trade.get("last_liq") or 0.0) <= 0:
                trade["last_liq"] = float(alert_liq)
        self.save()

    @staticmethod
    def _is_rug_or_dump(
        entry_mcap: float,
        peak_mcap: float,
        last_mcap: float,
        last_liq: float,
        checked: bool = True,
    ) -> bool:
        """Честное определение рага/слива: мёртвый пул (Liq < $1.5K) либо просадка -65%+ от входа без икса."""
        if not checked and last_liq <= 0.0:
            return False
        peak_mult = (peak_mcap / entry_mcap) if entry_mcap > 0 else 0.0
        if last_liq < 1500.0 and peak_mult < 1.5:
            return True
        if entry_mcap > 0 and last_mcap > 0 and (last_mcap / entry_mcap) <= 0.35 and peak_mult < 1.5:
            return True
        return False

    def _finalize_entry(
        self,
        entry: dict[str, Any],
        peak_mcap: float,
        last_mcap: float,
        now_liq: float,
    ) -> None:
        if entry.get("finalized"):
            return
        entry["finalized"] = True

        handle = str(entry.get("handle") or "")
        h_key = handle.lower()
        entry_mcap = float(entry.get("entry_mcap") or 0.0)
        if not h_key or entry_mcap <= 0:
            return

        mult = max(0.0, peak_mcap / entry_mcap)
        rec = self.traders.setdefault(
            h_key,
            {
                "handle": handle,
                "total_calls": 0,
                "wins_2x": 0,
                "wins_3x": 0,
                "rugs": 0,
                "sum_peak_mult": 0.0,
                "sum_buy_usd": 0.0,
            },
        )
        rec["handle"] = handle
        rec["total_calls"] = int(rec.get("total_calls", 0)) + 1
        if mult >= 2.0:
            rec["wins_2x"] = int(rec.get("wins_2x", 0)) + 1
        if mult >= 3.0:
            rec["wins_3x"] = int(rec.get("wins_3x", 0)) + 1
        if self._is_rug_or_dump(entry_mcap, peak_mcap, last_mcap, now_liq, checked=True):
            rec["rugs"] = int(rec.get("rugs", 0)) + 1
        rec["sum_peak_mult"] = round(float(rec.get("sum_peak_mult", 0.0)) + min(mult, 25.0), 2)
        rec["sum_buy_usd"] = round(float(rec.get("sum_buy_usd", 0.0)) + float(entry.get("buy_usd") or 0.0), 1)

    async def evaluate_active_trades(self, client: httpx.AsyncClient, force: bool = False) -> int:
        """Раз в 5 минут проверяет пики всех активных сделок на DexScreener и обновляет рейтинги."""
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_eval_monotonic < EVAL_INTERVAL_SECONDS):
            return 0
        self._last_eval_monotonic = now_mono

        if not self.active_trades:
            return 0

        # Собираем адреса токенов, у которых есть незавершённые входы
        pending_keys = [
            k
            for k, t in self.active_trades.items()
            if any(not e.get("finalized") for e in (t.get("entries") or {}).values())
        ]
        if not pending_keys:
            self.active_trades.clear()
            self.save()
            return 0

        addr_to_keys: dict[str, list[str]] = {}
        for k in pending_keys:
            addr = str(self.active_trades[k]["token_address"]).lower()
            addr_to_keys.setdefault(addr, []).append(k)

        live_best: dict[tuple[str, str], tuple[float, float]] = {}  # (chain_lower, addr_lower) -> (best_liq, mcap)
        unique_addrs = list(addr_to_keys.keys())

        for i in range(0, len(unique_addrs), 5):
            chunk = unique_addrs[i : i + 5]
            try:
                resp = await client.get(
                    DEX_TOKENS_BATCH_URL.format(addresses=",".join(chunk)),
                    timeout=10.0,
                )
                if resp.status_code != 200:
                    continue
                for p in (resp.json() or {}).get("pairs") or []:
                    base_addr = str((p.get("baseToken") or {}).get("address") or "").lower()
                    if base_addr not in addr_to_keys:
                        continue
                    chain_l = str(p.get("chainId") or "").lower()
                    liq = float((p.get("liquidity") or {}).get("usd") or 0.0)
                    mc = float(p.get("marketCap") or p.get("fdv") or 0.0)
                    ck = (chain_l, base_addr)
                    if liq > live_best.get(ck, (-1.0, 0.0))[0]:
                        live_best[ck] = (liq, mc if liq >= 2000.0 else 0.0)
            except Exception as exc:
                logger.debug("Ошибка обновления пиков в TraderStatsEngine: %s", exc)

        now_ts = time.time()
        finalized_count = 0
        keys_to_prune: list[str] = []

        for k in pending_keys:
            trade = self.active_trades[k]
            addr = str(trade["token_address"]).lower()
            ch_l = str(trade.get("chain_id") or "elysium").lower()
            got_live = (ch_l, addr) in live_best
            now_liq, now_mc = live_best.get(
                (ch_l, addr),
                (float(trade.get("last_liq") or 0.0), float(trade.get("last_mcap") or 0.0)),
            )

            if got_live:
                trade["checked_once"] = True
                trade["last_liq"] = now_liq
                if now_mc > 0:
                    trade["last_mcap"] = now_mc
                    trade["peak_mcap"] = max(float(trade.get("peak_mcap") or 0.0), now_mc)
            trade["last_checked_ts"] = now_ts

            peak_mcap = float(trade.get("peak_mcap") or 0.0)
            last_mcap = float(trade.get("last_mcap") or 0.0)
            all_done = True
            for entry in (trade.get("entries") or {}).values():
                if entry.get("finalized"):
                    continue
                age_s = now_ts - float(entry.get("entry_ts") or now_ts)
                is_rugged = bool(trade.get("checked_once")) and now_liq < 1000.0 and age_s >= 900.0
                if age_s >= FINALIZE_AFTER_SECONDS or is_rugged:
                    self._finalize_entry(entry, peak_mcap, last_mcap, now_liq)
                    finalized_count += 1
                else:
                    all_done = False

            if all_done:
                entries_list = list((trade.get("entries") or {}).values())
                if entries_list:
                    first_entry = min(entries_list, key=lambda e: float(e.get("entry_ts") or now_ts))
                    alert_mc = float(trade.get("alert_mcap") or 0.0)
                    base_mc = alert_mc if (trade.get("alerted") and alert_mc > 0) else float(first_entry.get("entry_mcap") or 0.0)
                    pmult = round(min(peak_mcap / base_mc, 100.0), 2) if base_mc > 0 else 0.0
                    self.recent_closed.append(
                        {
                            "chain_id": ch_l,
                            "token_address": addr,
                            "symbol": str(trade.get("symbol") or "TOKEN"),
                            "entry_mcap": round(base_mc, 1),
                            "peak_mcap": round(peak_mcap, 1),
                            "last_mcap": round(last_mcap, 1),
                            "last_liq": round(now_liq, 1),
                            "peak_mult": pmult,
                            "buyers": [str(e.get("handle") or "") for e in entries_list if e.get("handle")][:5],
                            "alerted": bool(trade.get("alerted")),
                            "is_rug": self._is_rug_or_dump(base_mc, peak_mcap, last_mcap, now_liq, checked=bool(trade.get("checked_once"))),
                            "closed_at": int(now_ts),
                        }
                    )
                keys_to_prune.append(k)

        for k in keys_to_prune:
            self.active_trades.pop(k, None)

        # Чистим журнал recent_closed старше 48 часов
        cutoff_48h = now_ts - 48 * 3600.0
        if self.recent_closed:
            self.recent_closed = [x for x in self.recent_closed if float(x.get("closed_at") or 0.0) >= cutoff_48h]

        if finalized_count > 0 or keys_to_prune or live_best:
            self.save()
            if finalized_count > 0:
                logger.info("📊 Зафиксировано %d сделок в авто-рейтинг винрейтов FOMO.", finalized_count)

        return finalized_count

    def get_stats(self, handle: str) -> dict[str, Any] | None:
        return self.traders.get(handle.strip().lower().lstrip("@"))

    def get_tier(self, handle: str, static_vips: set[str], static_muted: set[str]) -> str:
        """
        Динамически определяет тир трейдера:
        - 'vip': WR 2x+ >= 30% при >= 5 сделках (или в базовом VIP-списке без провала)
        - 'muted': WR 2x+ <= 18% при >= 12 сделках (или в базовом mute-списке без высокого WR)
        - 'normal': обычный топ из базы
        """
        h = handle.strip().lower().lstrip("@")
        rec = self.traders.get(h)
        if rec and int(rec.get("total_calls", 0)) >= 5:
            n = int(rec["total_calls"])
            wr2 = int(rec.get("wins_2x", 0)) / n
            if wr2 >= 0.30:
                return "vip"
            if n >= 12 and wr2 <= 0.18:
                return "muted"
            if h in static_vips and n < 10 and wr2 >= 0.25:
                return "vip"
            return "normal"

        if h in static_vips:
            return "vip"
        if h in static_muted:
            return "muted"
        return "normal"

    def format_badge(self, handle: str) -> str:
        """Возвращает честную короткую плашку среднего пика (строго от 8+ сделок, без двойных скобок и WR 100%)."""
        rec = self.get_stats(handle)
        if not rec:
            return ""
        n = int(rec.get("total_calls") or 0)
        if n < 8:
            return ""
        avg_m = float(rec.get("sum_peak_mult") or 0.0) / n
        return f"avg ×{avg_m:.1f}"

    def get_avg_buy_usd(self, handle: str) -> tuple[float, int]:
        """Возвращает (средний чек USD, число сделок) для детектора повышенной убеждённости (Conviction Size)."""
        rec = self.get_stats(handle)
        if not rec:
            return 0.0, 0
        n = int(rec.get("total_calls") or 0)
        if n <= 0:
            return 0.0, 0
        return float(rec.get("sum_buy_usd") or 0.0) / n, n

    def get_leaderboard(self, min_calls: int = 5) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Возвращает (топ-10 снайперов, топ-5 авто-мута) для команды /top в Telegram."""
        eligible: list[dict[str, Any]] = []
        for rec in self.traders.values():
            n = int(rec.get("total_calls") or 0)
            if n < min_calls:
                continue
            w2 = int(rec.get("wins_2x") or 0)
            w3 = int(rec.get("wins_3x") or 0)
            rugs = int(rec.get("rugs") or 0)
            eligible.append(
                {
                    "handle": rec["handle"],
                    "n": n,
                    "w2": w2,
                    "w3": w3,
                    "rugs": rugs,
                    "wr2": w2 / n,
                    "wr3": w3 / n,
                    "avg_mult": float(rec.get("sum_peak_mult") or 0.0) / n,
                    "avg_usd": float(rec.get("sum_buy_usd") or 0.0) / n,
                }
            )
        top_snipers = sorted(eligible, key=lambda x: (x["wr2"], x["wr3"], x["n"]), reverse=True)[:10]
        auto_muted = sorted(
            [x for x in eligible if x["n"] >= 12 and x["wr2"] <= 0.20],
            key=lambda x: (x["wr2"], -x["n"]),
        )[:5]
        return top_snipers, auto_muted

    def should_send_daily_digest(self, target_utc_hour: int = 20) -> bool:
        """Возвращает True строго 1 раз в сутки (после target_utc_hour UTC, по умолчанию 20:00 UTC / 23:00 MSK)."""
        now_utc = datetime.now(timezone.utc)
        today_str = now_utc.strftime("%Y-%m-%d")
        if self.last_digest_day == today_str:
            return False
        return now_utc.hour >= target_utc_hour

    def mark_digest_sent(self) -> None:
        self.last_digest_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.save()

    async def sync_to_github(self, client: httpx.AsyncClient) -> bool:
        """Мгновенно сохраняет trader_stats.json в GitHub (после дайджеста и т.д.)."""
        token = os.getenv("GH_PAT", "").strip()
        repo = os.getenv("GITHUB_REPOSITORY", "vampyrials/Public").strip()
        if not token or not repo or not self.path.exists():
            return False
        url = f"https://api.github.com/repos/{repo}/contents/{self.path.name}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        try:
            sha: str | None = None
            gr = await client.get(url, headers=headers, timeout=8.0)
            if gr.status_code == 200:
                sha = (gr.json() or {}).get("sha")
            body: dict[str, Any] = {
                "message": "chore: sync trader_stats.json [skip ci]",
                "content": base64.b64encode(self.path.read_bytes()).decode("ascii"),
                "branch": "main",
            }
            if sha:
                body["sha"] = sha
            pr = await client.put(url, headers=headers, json=body, timeout=10.0)
            return pr.status_code in (200, 201)
        except Exception:
            return False

    def get_daily_digest_data(
        self,
        window_hours: float = 24.0,
        alerted_addrs: set[str] | None = None,
    ) -> dict[str, Any]:
        """Собирает честные итоги дайджеста строго по монетам, которые реально выходили алертами в группу за 24ч."""
        now_ts = time.time()
        cutoff = now_ts - window_hours * 3600.0
        allowed_set = {a.lower() for a in alerted_addrs} if alerted_addrs else None
        items_by_addr: dict[str, dict[str, Any]] = {}

        def _is_included(is_alerted_flag: bool, addr_l: str) -> bool:
            if is_alerted_flag:
                return True
            if allowed_set is not None:
                return addr_l in allowed_set
            return False

        for item in self.recent_closed:
            if float(item.get("closed_at") or 0.0) < cutoff:
                continue
            addr = str(item.get("token_address") or "").lower()
            if not addr or not _is_included(bool(item.get("alerted")), addr):
                continue
            prev = items_by_addr.get(addr)
            if not prev or float(item.get("peak_mult") or 0.0) > float(prev.get("peak_mult") or 0.0):
                items_by_addr[addr] = dict(item)

        for trade in self.active_trades.values():
            addr = str(trade.get("token_address") or "").lower()
            if not addr or not _is_included(bool(trade.get("alerted")), addr):
                continue
            entries_list = list((trade.get("entries") or {}).values())
            first_ts = (
                min(float(e.get("entry_ts") or now_ts) for e in entries_list)
                if entries_list
                else float(trade.get("alert_ts") or now_ts)
            )
            if first_ts < cutoff:
                continue
            alert_mc = float(trade.get("alert_mcap") or 0.0)
            if alert_mc > 0:
                base_mc = alert_mc
            elif entries_list:
                first_entry = min(entries_list, key=lambda e: float(e.get("entry_ts") or now_ts))
                base_mc = float(first_entry.get("entry_mcap") or 0.0)
            else:
                base_mc = 0.0
            peak_mc = float(trade.get("peak_mcap") or 0.0)
            last_mc = float(trade.get("last_mcap") or base_mc)
            last_liq = float(trade.get("last_liq") or 0.0)
            if base_mc <= 0:
                continue
            pmult = round(min(peak_mc / base_mc, 100.0), 2)
            checked = bool(trade.get("checked_once")) or (last_liq > 0.0)
            prev = items_by_addr.get(addr)
            if not prev or pmult > float(prev.get("peak_mult") or 0.0):
                items_by_addr[addr] = {
                    "chain_id": str(trade.get("chain_id") or "elysium"),
                    "token_address": addr,
                    "symbol": str(trade.get("symbol") or "TOKEN"),
                    "entry_mcap": round(base_mc, 1),
                    "peak_mcap": round(peak_mc, 1),
                    "last_mcap": round(last_mc, 1),
                    "last_liq": round(last_liq, 1),
                    "peak_mult": pmult,
                    "buyers": [str(e.get("handle") or "") for e in entries_list if e.get("handle")][:5],
                    "alerted": True,
                    "is_rug": self._is_rug_or_dump(base_mc, peak_mc, last_mc, last_liq, checked=checked),
                    "closed_at": int(now_ts),
                }

        all_items = list(items_by_addr.values())
        top_runners = sorted(all_items, key=lambda x: float(x.get("peak_mult") or 0.0), reverse=True)[:7]
        rugs_cnt = sum(1 for x in all_items if x.get("is_rug"))
        green_cnt = sum(
            1 for x in all_items if (not x.get("is_rug")) and float(x.get("peak_mult") or 0.0) >= 1.30
        )
        avg_peak = (
            sum(float(x.get("peak_mult") or 0.0) for x in all_items) / len(all_items)
            if all_items
            else 0.0
        )
        # Пульс рынка Elysium за 24ч: суммарный приток FOMO ($) и число уникальных активных китов
        fomo_flow_24h = 0.0
        whales_24h: set[str] = set()
        for tr in self.active_trades.values():
            for e in (tr.get("entries") or {}).values():
                if float(e.get("entry_ts") or 0.0) >= cutoff:
                    fomo_flow_24h += float(e.get("buy_usd") or 0.0)
                    h_n = str(e.get("handle") or "").lower()
                    if h_n:
                        whales_24h.add(h_n)
        for item in self.recent_closed:
            if float(item.get("closed_at") or 0.0) >= cutoff:
                for b in item.get("buyers") or []:
                    if b:
                        whales_24h.add(str(b).lower())

        top_snipers, auto_muted = self.get_leaderboard(min_calls=5)

        return {
            "total_tokens": len(all_items),
            "green_count": green_cnt,
            "rugs": rugs_cnt,
            "avg_peak_mult": round(avg_peak, 2),
            "best_runner": top_runners[0] if top_runners else None,
            "top_runners": top_runners,
            "top_snipers": top_snipers[:5],
            "auto_muted": auto_muted[:3],
            "fomo_flow_24h": round(fomo_flow_24h, 1),
            "active_whales_24h": len(whales_24h),
            "active_tracking": sum(
                1 for t in self.active_trades.values() if _is_included(bool(t.get("alerted")), str(t.get("token_address") or "").lower())
            ),
        }
