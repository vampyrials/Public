from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
import logging
import math
import os
import time
from pathlib import Path
from typing import Any

import httpx

logger = logging.getLogger("dexscreener-bot")

try:
    from fomo_tracker import is_ignored_token as _is_ignored_token_ext
except Exception:
    _is_ignored_token_ext = None

_FALLBACK_IGNORED_SYMBOLS: set[str] = {
    "USDC",
    "USDT",
    "USDT0",
    "USDH",
    "USDE",
    "DAI",
    "WETH",
    "UETH",
    "WBTC",
    "UBTC",
    "WHYPE",
    "KHYPE",
    "KNTQ",
    "SKNTQ",
    "VKHYPE",
    "KMHYPE",
    "USOL",
    "ETH",
    "HYPE",
}

_FALLBACK_IGNORED_TOKENS: set[str] = {
    "0x0000000000000000000000000000000000000000",
    "0x5555555555555555555555555555555555555555",
    "0x000000000000780555bd0bca3791f89f9542c2d6",
    "0xb47c4c8f73f009cc0c0d3f92b388d13e293f0b65",
}


def _is_ignored_token(token_address: str, symbol: str = "") -> bool:
    if _is_ignored_token_ext is not None:
        try:
            if _is_ignored_token_ext(token_address, symbol):
                return True
        except Exception:
            pass
    addr_l = str(token_address or "").strip().lower()
    sym_u = str(symbol or "").strip().lstrip("$").upper()
    return (addr_l in _FALLBACK_IGNORED_TOKENS) or (sym_u in _FALLBACK_IGNORED_SYMBOLS)


DEX_TOKENS_BATCH_URL = "https://api.dexscreener.com/latest/dex/tokens/{addresses}"
FINALIZE_AFTER_SECONDS = 6 * 3600.0  # 6 часов отслеживаем пик, затем фиксируем результат в рейтинг
EVAL_INTERVAL_SECONDS = 300.0        # Раз в 5 минут обновляем пики активных сделок

MAX_VALID_MCAP_USD = 5_000_000_000.0  # $5B потолок отсекает стейблкоины и инфраструктурные обёртки
RUG_LIQ_THRESHOLD_USD = 1500.0        # Единый порог мёртвого пула для ранней финализации и раг-детектора
PEAK_MIN_LIQ_USD = 2000.0             # Минимум ликвидности для зачёта нового пика капы

AUTO_VIP_MIN_CALLS = 8
AUTO_VIP_MIN_WR2 = 0.30
AUTO_VIP_MAX_RUG_RATE = 0.25
AUTO_VIP_FAST_MIN_CALLS = 5
AUTO_VIP_FAST_MIN_WR2 = 0.40
AUTO_VIP_FAST_MAX_RUG_RATE = 0.20
AUTO_VIP_MULT_MIN_CALLS = 6
AUTO_VIP_MULT_MIN_AVG = 2.8
AUTO_MUTE_ZERO_WINS_CALLS = 7
AUTO_MUTE_MIN_CALLS = 10
AUTO_MUTE_MAX_WR2 = 0.15


def _safe_positive_float(val: Any) -> float:
    try:
        f = float(val)
        return f if (math.isfinite(f) and f > 0.0) else 0.0
    except Exception:
        return 0.0


def _is_valid_token_and_mcap(token_address: str, symbol: str, mcap: float) -> bool:
    addr = str(token_address or "").strip().lower()
    if not addr or _is_ignored_token(addr, symbol):
        return False
    if not isinstance(mcap, (int, float)) or not math.isfinite(mcap):
        return False
    return 0.0 < mcap <= MAX_VALID_MCAP_USD


class TraderStatsEngine:
    """
    Самообучающийся движок авто-винрейтов FOMO-трейдеров:
    - записывает каждую покупку FOMO-кошелька (индивидуальный entry_mcap и peak_mcap на запись);
    - отдельно отслеживает alert_mcap / alert_peak_mcap для честного утреннего дайджеста;
    - каждые 5 минут обновляет пики по самому ликвидному пулу на DexScreener;
    - через 6 часов (или при раге ликвидности) фиксирует итог в статистику трейдера;
    - динамически присваивает статус ⭐️ VIP (WR >= 30% на 8+ сделках, rugs <= 25%)
      или 🔇 MUTE (WR <= 18% на 12+ сделках).
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self.traders: dict[str, dict[str, Any]] = {}
        self.active_trades: dict[str, dict[str, Any]] = {}
        self.recent_closed: list[dict[str, Any]] = []
        self.last_digest_day: str = ""
        self._last_eval_monotonic: float = 0.0
        self._sync_lock: asyncio.Lock | None = None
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
                "recent_closed": self.recent_closed[-600:],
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
        if not handle or not _is_valid_token_and_mcap(token_address, symbol, entry_mcap):
            return
        safe_mc = _safe_positive_float(entry_mcap)
        safe_buy = _safe_positive_float(buy_usd)
        safe_liq = _safe_positive_float(entry_liq)
        if safe_mc <= 0.0:
            return

        t_key = f"{chain_id.lower()}:{token_address.lower()}"
        h_key = handle.strip().lower().lstrip("@")
        if not h_key:
            return
        now_ts = time.time()

        trade = self.active_trades.setdefault(
            t_key,
            {
                "chain_id": chain_id.lower(),
                "token_address": token_address.lower(),
                "symbol": symbol,
                "peak_mcap": safe_mc,
                "last_mcap": safe_mc,
                "last_liq": safe_liq,
                "last_checked_ts": now_ts,
                "checked_once": False,
                "miss_count": 0,
                "alerted": False,
                "alert_finalized": False,
                "alert_mcap": 0.0,
                "alert_peak_mcap": 0.0,
                "alert_ts": 0.0,
                "entries": {},
            },
        )
        trade["peak_mcap"] = max(float(trade.get("peak_mcap") or 0.0), safe_mc)
        if trade.get("alerted") and not trade.get("alert_finalized"):
            cur_ap = float(trade.get("alert_peak_mcap") or trade.get("alert_mcap") or 0.0)
            if safe_liq >= PEAK_MIN_LIQ_USD or float(trade.get("last_liq") or 0.0) >= PEAK_MIN_LIQ_USD:
                trade["alert_peak_mcap"] = max(cur_ap, safe_mc)
        if safe_liq > 0.0 and float(trade.get("last_liq") or 0.0) <= 0.0:
            trade["last_liq"] = safe_liq

        # Фиксируем первый вход этого трейдера в этот токен в рамках окна (с личным peak_mcap!)
        if h_key not in trade["entries"]:
            trade["entries"][h_key] = {
                "handle": handle.strip().lstrip("@"),
                "entry_mcap": safe_mc,
                "peak_mcap": safe_mc,
                "buy_usd": safe_buy,
                "entry_ts": now_ts,
                "finalized": False,
                "flow_flushed": False,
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
        if not _is_valid_token_and_mcap(token_address, symbol, alert_mcap):
            return
        safe_mc = _safe_positive_float(alert_mcap)
        safe_liq = _safe_positive_float(alert_liq)
        if safe_mc <= 0.0:
            return

        t_key = f"{chain_id.lower()}:{token_address.lower()}"
        now_ts = time.time()
        trade = self.active_trades.get(t_key)
        if trade is None:
            trade = {
                "chain_id": chain_id.lower(),
                "token_address": token_address.lower(),
                "symbol": symbol,
                "peak_mcap": safe_mc,
                "last_mcap": safe_mc,
                "last_liq": safe_liq,
                "last_checked_ts": now_ts,
                "checked_once": False,
                "miss_count": 0,
                "alerted": True,
                "alert_finalized": False,
                "alert_mcap": safe_mc,
                "alert_peak_mcap": safe_mc,
                "alert_ts": now_ts,
                "entries": {},
            }
            self.active_trades[t_key] = trade
        else:
            # Начинаем чистое окно алерта (и не наследуем до-алертовый пик!),
            # если ранее алерта ещё не было ИЛИ предыдущее 6ч окно алерта уже закрылось.
            if (not trade.get("alerted")) or trade.get("alert_finalized") or not float(trade.get("alert_mcap") or 0.0):
                trade["alerted"] = True
                trade["alert_finalized"] = False
                trade["alert_mcap"] = safe_mc
                trade["alert_peak_mcap"] = safe_mc
                trade["alert_ts"] = now_ts
            else:
                cur_ap = float(trade.get("alert_peak_mcap") or trade.get("alert_mcap") or safe_mc)
                trade["alert_peak_mcap"] = max(cur_ap, safe_mc)
            trade["peak_mcap"] = max(float(trade.get("peak_mcap") or 0.0), safe_mc)
            if safe_liq > 0.0 and float(trade.get("last_liq") or 0.0) <= 0.0:
                trade["last_liq"] = safe_liq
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
        peak_mult = (peak_mcap / entry_mcap) if entry_mcap > 0.0 else 0.0
        if last_liq < RUG_LIQ_THRESHOLD_USD:
            if peak_mult < 1.5:
                return True
            if entry_mcap > 0.0 and last_mcap > 0.0 and (last_mcap / entry_mcap) <= 0.50 and peak_mult < 2.0:
                return True
        if entry_mcap > 0.0 and last_mcap > 0.0 and (last_mcap / entry_mcap) <= 0.35 and peak_mult < 1.5:
            return True
        return False

    def _finalize_entry(
        self,
        entry: dict[str, Any],
        peak_mcap: float,
        last_mcap: float,
        now_liq: float,
        checked: bool = True,
    ) -> None:
        if entry.get("finalized"):
            return
        entry["finalized"] = True

        handle = str(entry.get("handle") or "").strip().lstrip("@")
        h_key = handle.lower()
        entry_mcap = _safe_positive_float(entry.get("entry_mcap"))
        if not h_key or entry_mcap <= 0.0:
            return

        eff_peak = max(entry_mcap, _safe_positive_float(peak_mcap))
        mult = max(0.0, eff_peak / entry_mcap)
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
        if self._is_rug_or_dump(entry_mcap, eff_peak, last_mcap, now_liq, checked=checked):
            rec["rugs"] = int(rec.get("rugs", 0)) + 1
        rec["sum_peak_mult"] = round(float(rec.get("sum_peak_mult", 0.0)) + min(mult, 25.0), 2)
        rec["sum_buy_usd"] = round(float(rec.get("sum_buy_usd", 0.0)) + _safe_positive_float(entry.get("buy_usd")), 1)

    def _collect_unflushed_flow(self, trade: dict[str, Any], mark_flushed: bool = True) -> tuple[float, list[str], float]:
        """Собирает ещё не перенесённый в recent_closed объём покупок и полный список покупателей."""
        entries_list = list((trade.get("entries") or {}).values())
        flow_usd = 0.0
        buyers: list[str] = []
        seen_b: set[str] = set()
        first_ts = 0.0
        for e in entries_list:
            h = str(e.get("handle") or "").strip().lstrip("@")
            if h and h.lower() not in seen_b:
                seen_b.add(h.lower())
                buyers.append(h)
            ets = float(e.get("entry_ts") or 0.0)
            if ets > 0.0 and (first_ts <= 0.0 or ets < first_ts):
                first_ts = ets
            if not e.get("flow_flushed"):
                flow_usd += _safe_positive_float(e.get("buy_usd"))
                if mark_flushed:
                    e["flow_flushed"] = True
        return round(flow_usd, 1), buyers, first_ts

    async def evaluate_active_trades(self, client: httpx.AsyncClient, force: bool = False) -> int:
        """Раз в 5 минут проверяет пики всех активных сделок на DexScreener и обновляет рейтинги."""
        now_mono = time.monotonic()
        if not force and (now_mono - self._last_eval_monotonic < EVAL_INTERVAL_SECONDS):
            return 0
        self._last_eval_monotonic = now_mono

        if not self.active_trades:
            return 0

        # Собираем активные токены с незавершёнными входами ИЛИ незавершённым окном алерта (напр. THESIS)
        pending_keys: list[str] = []
        stale_pruned = False
        for k, t in list(self.active_trades.items()):
            addr_l = str(t.get("token_address") or "").lower()
            sym_s = str(t.get("symbol") or "")
            ref_mc = float(t.get("alert_mcap") or t.get("last_mcap") or 0.0)
            if _is_ignored_token(addr_l, sym_s) or ref_mc > MAX_VALID_MCAP_USD:
                self.active_trades.pop(k, None)
                stale_pruned = True
                continue
            has_unfin_entry = any(not e.get("finalized") for e in (t.get("entries") or {}).values())
            has_unfin_alert = bool(t.get("alerted")) and not bool(t.get("alert_finalized"))
            if has_unfin_entry or has_unfin_alert:
                pending_keys.append(k)
            else:
                self.active_trades.pop(k, None)
                stale_pruned = True

        if not pending_keys:
            if stale_pruned:
                self.save()
            return 0

        addr_to_keys: dict[str, list[str]] = {}
        for k in pending_keys:
            addr = str(self.active_trades[k]["token_address"]).lower()
            addr_to_keys.setdefault(addr, []).append(k)

        live_best: dict[tuple[str, str], tuple[float, float]] = {}  # (chain_lower, addr_lower) -> (best_liq, mcap)
        fetched_addrs: set[str] = set()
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
                fetched_addrs.update(chunk)
                for p in (resp.json() or {}).get("pairs") or []:
                    base_addr = str((p.get("baseToken") or {}).get("address") or "").lower()
                    if base_addr not in addr_to_keys:
                        continue
                    chain_l = str(p.get("chainId") or "").lower()
                    liq = _safe_positive_float((p.get("liquidity") or {}).get("usd"))
                    mc = _safe_positive_float(p.get("marketCap") or p.get("fdv"))
                    ck = (chain_l, base_addr)
                    if liq > live_best.get(ck, (-1.0, 0.0))[0]:
                        live_best[ck] = (liq, mc)
            except Exception as exc:
                logger.debug("Ошибка обновления пиков в TraderStatsEngine: %s", exc)

        now_ts = time.time()
        finalized_count = 0
        alert_closed_count = 0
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
                trade["miss_count"] = 0
                trade["last_liq"] = now_liq
                if now_mc > 0.0:
                    # Всегда обновляем last_mcap (даже при liq < $2K, чтобы честно фиксировать раги!)
                    trade["last_mcap"] = now_mc
                    # Новый пик капы засчитываем строго при ликвидности >= $2K
                    if now_liq >= PEAK_MIN_LIQ_USD:
                        trade["peak_mcap"] = max(float(trade.get("peak_mcap") or 0.0), now_mc)
                        if trade.get("alerted") and not trade.get("alert_finalized"):
                            base_ap = float(trade.get("alert_peak_mcap") or trade.get("alert_mcap") or 0.0)
                            trade["alert_peak_mcap"] = max(base_ap, now_mc)
                        for entry in (trade.get("entries") or {}).values():
                            if not entry.get("finalized"):
                                cur_ep = float(entry.get("peak_mcap") or entry.get("entry_mcap") or 0.0)
                                entry["peak_mcap"] = max(cur_ep, now_mc)
            elif addr in fetched_addrs and trade.get("checked_once"):
                trade["miss_count"] = int(trade.get("miss_count") or 0) + 1
            trade["last_checked_ts"] = now_ts

            checked_once = bool(trade.get("checked_once"))
            last_mcap = float(trade.get("last_mcap") or 0.0)
            entries_map = trade.get("entries") or {}
            all_entries_done = True

            for entry in entries_map.values():
                if entry.get("finalized"):
                    continue
                age_s = now_ts - float(entry.get("entry_ts") or now_ts)
                is_rugged = checked_once and now_liq < RUG_LIQ_THRESHOLD_USD and age_s >= 900.0
                if age_s >= FINALIZE_AFTER_SECONDS or is_rugged:
                    # Используем личный peak_mcap этого входа (для старых записей без поля — max(entry, last))
                    entry_mc = _safe_positive_float(entry.get("entry_mcap"))
                    if "peak_mcap" in entry:
                        entry_peak = _safe_positive_float(entry.get("peak_mcap"))
                    else:
                        entry_peak = max(entry_mc, last_mcap)
                    self._finalize_entry(entry, entry_peak, last_mcap, now_liq, checked=checked_once)
                    finalized_count += 1
                else:
                    all_entries_done = False

            # Отдельная финализация 6ч окна алерта (в т.ч. alert-only без entries, например FOMO THESIS)
            alert_still_open = bool(trade.get("alerted")) and not bool(trade.get("alert_finalized"))
            if alert_still_open:
                entries_list = list(entries_map.values())
                alert_ts = float(trade.get("alert_ts") or 0.0)
                if alert_ts <= 0.0:
                    alert_ts = (
                        min(float(e.get("entry_ts") or now_ts) for e in entries_list)
                        if entries_list
                        else now_ts
                    )
                    trade["alert_ts"] = alert_ts
                alert_age_s = now_ts - alert_ts
                alert_rugged = checked_once and now_liq < RUG_LIQ_THRESHOLD_USD and alert_age_s >= 900.0
                if alert_age_s >= FINALIZE_AFTER_SECONDS or alert_rugged:
                    trade["alert_finalized"] = True
                    alert_still_open = False
                    alert_mc = _safe_positive_float(trade.get("alert_mcap"))
                    if alert_mc <= 0.0 and entries_list:
                        first_e = min(entries_list, key=lambda e: float(e.get("entry_ts") or now_ts))
                        alert_mc = _safe_positive_float(first_e.get("entry_mcap"))
                    alert_peak = max(
                        alert_mc,
                        _safe_positive_float(trade.get("alert_peak_mcap") or trade.get("peak_mcap")),
                    )
                    if alert_mc > 0.0:
                        flow_usd, all_buyers, _ = self._collect_unflushed_flow(trade, mark_flushed=True)
                        pmult = round(min(alert_peak / alert_mc, 100.0), 2)
                        self.recent_closed.append(
                            {
                                "chain_id": ch_l,
                                "token_address": addr,
                                "symbol": str(trade.get("symbol") or "TOKEN"),
                                "entry_mcap": round(alert_mc, 1),
                                "peak_mcap": round(alert_peak, 1),
                                "last_mcap": round(last_mcap, 1),
                                "last_liq": round(now_liq, 1),
                                "peak_mult": pmult,
                                "buyers": all_buyers,
                                "total_buy_usd": flow_usd,
                                "alerted": True,
                                "alert_ts": int(alert_ts),
                                "is_rug": self._is_rug_or_dump(
                                    alert_mc, alert_peak, last_mcap, now_liq, checked=checked_once
                                ),
                                "closed_at": int(now_ts),
                            }
                        )
                        alert_closed_count += 1

            # Полностью удаляем из active_trades, когда закрыты и все входы, и окно алерта
            if all_entries_done and not alert_still_open:
                flow_usd, all_buyers, first_ts = self._collect_unflushed_flow(trade, mark_flushed=True)
                entries_list = list(entries_map.values())
                # Записываем не-алертованный итог (или хвост поздних покупок после уже закрытого алерта)
                if entries_list and ((not trade.get("alerted")) or flow_usd > 0.0):
                    first_entry = min(entries_list, key=lambda e: float(e.get("entry_ts") or now_ts))
                    base_mc = _safe_positive_float(first_entry.get("entry_mcap"))
                    peak_mc = max(
                        base_mc,
                        _safe_positive_float(trade.get("peak_mcap")),
                    )
                    pmult = round(min(peak_mc / base_mc, 100.0), 2) if base_mc > 0.0 else 0.0
                    self.recent_closed.append(
                        {
                            "chain_id": ch_l,
                            "token_address": addr,
                            "symbol": str(trade.get("symbol") or "TOKEN"),
                            "entry_mcap": round(base_mc, 1),
                            "peak_mcap": round(peak_mc, 1),
                            "last_mcap": round(last_mcap, 1),
                            "last_liq": round(now_liq, 1),
                            "peak_mult": pmult,
                            "buyers": all_buyers,
                            "total_buy_usd": flow_usd,
                            "alerted": False,
                            "alert_ts": int(first_ts or now_ts),
                            "is_rug": self._is_rug_or_dump(
                                base_mc, peak_mc, last_mcap, now_liq, checked=checked_once
                            ),
                            "closed_at": int(now_ts),
                        }
                    )
                keys_to_prune.append(k)

        for k in keys_to_prune:
            self.active_trades.pop(k, None)

        # Чистим журнал recent_closed старше 48 часов
        cutoff_48h = now_ts - 48 * 3600.0
        if self.recent_closed:
            self.recent_closed = [
                x for x in self.recent_closed if float(x.get("closed_at") or 0.0) >= cutoff_48h
            ]

        if finalized_count > 0 or alert_closed_count > 0 or keys_to_prune or live_best or stale_pruned:
            self.save()
            if finalized_count > 0:
                logger.info("📊 Зафиксировано %d сделок в авто-рейтинг винрейтов FOMO.", finalized_count)

        return finalized_count

    def get_stats(self, handle: str) -> dict[str, Any] | None:
        return self.traders.get(handle.strip().lower().lstrip("@"))

    def get_tier(self, handle: str, static_vips: set[str], static_muted: set[str]) -> str:
        """
        Динамически определяет статус трейдера:
        - 'vip': WR 2x+ >= 30% (8+ сделок, раги <= 25%), ИЛИ ранний снайпер WR >= 40% (5+ сделок, раги <= 20%),
                 ИЛИ высокий средний пик avg >= 2.8x (6+ сделок, 0 рагов);
        - 'muted': 0 побед 2x+ на 7+ сделках ИЛИ WR 2x+ <= 15% на 10+ сделках (exit-liquidity авто-мут);
        - 'normal': обычный кит из базы.
        """
        h = handle.strip().lower().lstrip("@")
        rec = self.traders.get(h)
        if rec and int(rec.get("total_calls", 0)) >= 5:
            n = int(rec["total_calls"])
            w2 = int(rec.get("wins_2x", 0))
            rugs = int(rec.get("rugs", 0))
            wr2 = w2 / n
            rug_rate = rugs / n
            avg_mult = float(rec.get("sum_peak_mult") or 0.0) / n
            if n >= AUTO_VIP_MIN_CALLS and wr2 >= AUTO_VIP_MIN_WR2 and rug_rate <= AUTO_VIP_MAX_RUG_RATE:
                return "vip"
            if n >= AUTO_VIP_FAST_MIN_CALLS and wr2 >= AUTO_VIP_FAST_MIN_WR2 and rug_rate <= AUTO_VIP_FAST_MAX_RUG_RATE:
                return "vip"
            if n >= AUTO_VIP_MULT_MIN_CALLS and avg_mult >= AUTO_VIP_MULT_MIN_AVG and rugs == 0:
                return "vip"
            if (n >= AUTO_MUTE_ZERO_WINS_CALLS and w2 == 0) or (n >= AUTO_MUTE_MIN_CALLS and wr2 <= AUTO_MUTE_MAX_WR2):
                return "muted"
            if h in static_vips and n < 10 and wr2 >= 0.25 and rug_rate <= AUTO_VIP_MAX_RUG_RATE:
                return "vip"
            if h in static_muted and wr2 < 0.25:
                return "muted"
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
            [
                x
                for x in eligible
                if (x["n"] >= AUTO_MUTE_ZERO_WINS_CALLS and x["w2"] == 0)
                or (x["n"] >= AUTO_MUTE_MIN_CALLS and x["wr2"] <= AUTO_MUTE_MAX_WR2)
            ],
            key=lambda x: (x["wr2"], -x["n"]),
        )[:8]
        return top_snipers, auto_muted

    def should_send_daily_digest(self, target_utc_hour: int = 6) -> bool:
        """Возвращает True строго 1 раз в сутки (после target_utc_hour UTC, по умолчанию 06:00 UTC / 09:00 МСК)."""
        now_utc = datetime.now(timezone.utc)
        today_str = now_utc.strftime("%Y-%m-%d")
        if self.last_digest_day == today_str:
            return False
        return now_utc.hour >= target_utc_hour

    def mark_digest_sent(self) -> None:
        self.last_digest_day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.save()

    def _repo_rel_path(self) -> str:
        base_dir = Path(__file__).resolve().parent
        try:
            return self.path.resolve().relative_to(base_dir).as_posix()
        except Exception:
            return self.path.name

    async def sync_to_github(self, client: httpx.AsyncClient) -> bool:
        """Мгновенно сохраняет trader_stats.json в GitHub с защитой от гонок (Lock + retry на 409)."""
        token = (os.getenv("GH_PAT") or os.getenv("GITHUB_TOKEN") or "").strip()
        repo = os.getenv("GITHUB_REPOSITORY", "vampyrials/Public").strip()
        if not token or not repo or not self.path.exists():
            return False
        if self._sync_lock is None:
            self._sync_lock = asyncio.Lock()

        rel_path = self._repo_rel_path()
        url = f"https://api.github.com/repos/{repo}/contents/{rel_path}"
        headers = {
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
        }
        async with self._sync_lock:
            for attempt in range(2):
                try:
                    sha: str | None = None
                    gr = await client.get(url, headers=headers, timeout=8.0)
                    if gr.status_code == 200:
                        sha = (gr.json() or {}).get("sha")
                    body: dict[str, Any] = {
                        "message": f"chore: sync {self.path.name} [skip ci]",
                        "content": base64.b64encode(self.path.read_bytes()).decode("ascii"),
                        "branch": "main",
                    }
                    if sha:
                        body["sha"] = sha
                    pr = await client.put(url, headers=headers, json=body, timeout=10.0)
                    if pr.status_code in (200, 201):
                        logger.info("☁️ %s мгновенно сохранён в GitHub (%s).", rel_path, repo)
                        return True
                    if pr.status_code == 409 and attempt == 0:
                        logger.debug("GitHub 409 Conflict при sync %s — повторяю с новым sha.", rel_path)
                        continue
                    logger.warning(
                        "Не удалось синхронизировать %s в GitHub: HTTP %s",
                        rel_path,
                        pr.status_code,
                    )
                    return False
                except Exception as exc:
                    logger.warning("Ошибка sync_to_github (%s): %s", rel_path, type(exc).__name__)
                    return False
        return False

    def get_daily_digest_data(
        self,
        window_hours: float = 24.0,
        alerted_addrs: set[str] | None = None,
    ) -> dict[str, Any]:
        """Собирает честные итоги дайджеста строго по монетам с alerted=True за последние window_hours."""
        _ = alerted_addrs  # Сохраняем параметр в сигнатуре для обратной совместимости; не пускаем alerted=False!
        now_ts = time.time()
        cutoff = now_ts - window_hours * 3600.0
        # Ключ (addr, is_rug) не позволяет более высокому иксу другой сессии стереть реальный раг!
        items_by_key: dict[tuple[str, bool], dict[str, Any]] = {}

        def _upsert_digest_item(cand: dict[str, Any]) -> None:
            addr_l = str(cand.get("token_address") or "").lower()
            is_rug_f = bool(cand.get("is_rug"))
            key = (addr_l, is_rug_f)
            prev = items_by_key.get(key)
            if not prev or float(cand.get("peak_mult") or 0.0) > float(prev.get("peak_mult") or 0.0):
                items_by_key[key] = dict(cand)

        for item in self.recent_closed:
            if not bool(item.get("alerted")):
                continue
            item_ts = float(item.get("alert_ts") or item.get("closed_at") or 0.0)
            if item_ts < cutoff:
                continue
            addr = str(item.get("token_address") or "").lower()
            sym = str(item.get("symbol") or "TOKEN")
            em = _safe_positive_float(item.get("entry_mcap"))
            if not addr or not _is_valid_token_and_mcap(addr, sym, em):
                continue
            _upsert_digest_item(item)

        active_tracking_cnt = 0
        for trade in self.active_trades.values():
            if not bool(trade.get("alerted")) or bool(trade.get("alert_finalized")):
                continue
            addr = str(trade.get("token_address") or "").lower()
            sym = str(trade.get("symbol") or "TOKEN")
            entries_list = list((trade.get("entries") or {}).values())
            alert_ts = float(trade.get("alert_ts") or 0.0)
            if alert_ts <= 0.0:
                alert_ts = (
                    min(float(e.get("entry_ts") or now_ts) for e in entries_list)
                    if entries_list
                    else now_ts
                )
            alert_mc = _safe_positive_float(trade.get("alert_mcap"))
            if alert_mc > 0.0:
                base_mc = alert_mc
            elif entries_list:
                first_entry = min(entries_list, key=lambda e: float(e.get("entry_ts") or now_ts))
                base_mc = _safe_positive_float(first_entry.get("entry_mcap"))
            else:
                base_mc = 0.0
            if not addr or not _is_valid_token_and_mcap(addr, sym, base_mc):
                continue
            active_tracking_cnt += 1
            if alert_ts < cutoff:
                continue

            peak_mc = max(
                base_mc,
                _safe_positive_float(trade.get("alert_peak_mcap") or trade.get("peak_mcap")),
            )
            last_mc = _safe_positive_float(trade.get("last_mcap")) or base_mc
            last_liq = _safe_positive_float(trade.get("last_liq"))
            pmult = round(min(peak_mc / base_mc, 100.0), 2)
            checked = bool(trade.get("checked_once")) or (last_liq > 0.0)
            buyers_all = [str(e.get("handle") or "") for e in entries_list if e.get("handle")]
            _upsert_digest_item(
                {
                    "chain_id": str(trade.get("chain_id") or "elysium"),
                    "token_address": addr,
                    "symbol": sym,
                    "entry_mcap": round(base_mc, 1),
                    "peak_mcap": round(peak_mc, 1),
                    "last_mcap": round(last_mc, 1),
                    "last_liq": round(last_liq, 1),
                    "peak_mult": pmult,
                    "buyers": buyers_all,
                    "alerted": True,
                    "alert_ts": int(alert_ts),
                    "is_rug": self._is_rug_or_dump(base_mc, peak_mc, last_mc, last_liq, checked=checked),
                    "closed_at": int(now_ts),
                }
            )

        all_items = list(items_by_key.values())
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

        # Пульс рынка Elysium за полные 24ч: учитываем И активные, И закрытые сделки без двойного счёта
        fomo_flow_24h = 0.0
        whales_24h: set[str] = set()
        for tr in self.active_trades.values():
            tr_addr = str(tr.get("token_address") or "").lower()
            tr_sym = str(tr.get("symbol") or "")
            if _is_ignored_token(tr_addr, tr_sym):
                continue
            for e in (tr.get("entries") or {}).values():
                if float(e.get("entry_ts") or 0.0) >= cutoff:
                    if not e.get("flow_flushed"):
                        fomo_flow_24h += _safe_positive_float(e.get("buy_usd"))
                    h_n = str(e.get("handle") or "").strip().lower().lstrip("@")
                    if h_n:
                        whales_24h.add(h_n)
        for item in self.recent_closed:
            item_ts = float(item.get("alert_ts") or item.get("closed_at") or 0.0)
            if item_ts < cutoff:
                continue
            i_addr = str(item.get("token_address") or "").lower()
            i_sym = str(item.get("symbol") or "")
            if _is_ignored_token(i_addr, i_sym):
                continue
            fomo_flow_24h += _safe_positive_float(item.get("total_buy_usd"))
            for b in item.get("buyers") or []:
                b_n = str(b or "").strip().lower().lstrip("@")
                if b_n:
                    whales_24h.add(b_n)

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
            "active_tracking": active_tracking_cnt,
        }
