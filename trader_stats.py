from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timezone
import json
import logging
import math
import os
import statistics
import time
from pathlib import Path
from typing import Any

import httpx

from formatting_ui import confirm_peak_mcap_tick, is_sane_mcap_for_liq

logger = logging.getLogger("hex-oracle")

try:
    from fomo_tracker import is_ignored_token as _is_ignored_token_ext
except Exception:
    _is_ignored_token_ext = None

try:
    from web_intel import (
        get_cached_live_pair as _get_cached_live_pair,
        put_cached_live_pair as _put_cached_live_pair,
    )
except Exception:
    def _get_cached_live_pair(chain: str, ca: str, max_age_sec: float = 10.0) -> dict[str, Any] | None:
        return None

    def _put_cached_live_pair(chain: str, ca: str, pair: dict[str, Any]) -> None:
        return None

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


_EVM_CHAINS: tuple[str, ...] = ("base", "ethereum", "bsc", "xlayer", "ink")
DEX_TOKENS_BATCH_URL = "https://api.dexscreener.com/latest/dex/tokens/{addresses}"
FINALIZE_AFTER_SECONDS = 24 * 3600.0          # 24ч окно для фоновых (неалертованных) покупок китов
ALERTED_FINALIZE_AFTER_SECONDS = 72 * 3600.0  # 72ч окно для реальных алертов бота (alerted=True)
EVAL_INTERVAL_SECONDS = 300.0                 # Раз в 5 минут обновляем пики активных сделок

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

AUTO_ULTRA_MIN_CALLS = 8
AUTO_ULTRA_MIN_WR2 = 0.45
AUTO_ULTRA_MIN_AVG_MULT = 2.5
AUTO_ULTRA_MAX_RUG_RATE = 0.15
BOOTSTRAP_ULTRA_MIN_PNL_7D = 15_000.0
BOOTSTRAP_ULTRA_MIN_PNL_30D = 75_000.0
BOOTSTRAP_ULTRA_MIN_BALANCE_USD = 250_000.0
BOOTSTRAP_ULTRA_MIN_PNL_ALL_WITH_BAL = 100_000.0


def compute_sim_trade_roi(
    peak_mult: float,
    cur_mult: float,
    *,
    is_rug: bool = False,
    lead_exited: bool = False,
) -> float:
    """
    Simulated ROI (%) under the 2x-initial-out rule:
    - If peak >= 2.0x: pull 100% initial at 2.0x, leave 0.5x moonbag running.
      Rug after 2x => 0.0% (breakeven), alive => +0.5 * min(cur_mult, 15.0) * 100%.
    - If peak < 2.0x: rug => -50% (Lead Exit) or -85% (held), else bounded mark-to-market.
    """
    pm = max(1.0, float(peak_mult or 1.0))
    cm = max(0.0, float(cur_mult or 0.0))
    if pm >= 2.0:
        if is_rug:
            return 0.0
        return round(0.5 * min(cm, 15.0) * 100.0, 1)
    if is_rug:
        return -50.0 if lead_exited else -85.0
    eff_cm = min(cm, pm) if cm > 0.0 else 0.15
    return round(max(-85.0, min(99.0, (eff_cm - 1.0) * 100.0)), 1)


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
        self.sol_traders: dict[str, dict[str, Any]] = {}
        self.evm_chain_traders: dict[str, dict[str, dict[str, Any]]] = {
            ch: {} for ch in _EVM_CHAINS
        }
        self.active_trades: dict[str, dict[str, Any]] = {}
        self.recent_closed: list[dict[str, Any]] = []
        self.pair_stats: dict[str, dict[str, int]] = {}
        self.sol_pair_stats: dict[str, dict[str, int]] = {}
        self.evm_chain_pair_stats: dict[str, dict[str, dict[str, int]]] = {
            ch: {} for ch in _EVM_CHAINS
        }
        self.last_digest_day: str = ""
        self.rug_cooldown_until: dict[str, float] = {}
        self._last_eval_monotonic: float = 0.0
        self._last_save_mono: float = 0.0
        self._dirty: bool = False
        self._sync_lock: asyncio.Lock | None = None
        self._sync_lock_loop_id: int | None = None
        self._entry_class_cache: dict[str, tuple[float, str]] = {}
        self.load()

    def _traders_map_for(self, chain_id: str) -> dict[str, dict[str, Any]]:
        c = str(chain_id or "").lower()
        if c == "x-layer":
            c = "xlayer"
        if c == "solana":
            return self.sol_traders
        if c in _EVM_CHAINS:
            return self.evm_chain_traders.setdefault(c, {})
        return self.traders

    def _pair_map_for(self, chain_id: str) -> dict[str, dict[str, int]]:
        c = str(chain_id or "").lower()
        if c == "x-layer":
            c = "xlayer"
        if c == "solana":
            return self.sol_pair_stats
        if c in _EVM_CHAINS:
            return self.evm_chain_pair_stats.setdefault(c, {})
        return self.pair_stats

    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self.traders = raw.get("traders") or {}
                self.sol_traders = raw.get("sol_traders") or {}
                loaded_evm_t = raw.get("evm_chain_traders") or {}
                self.evm_chain_traders = {
                    ch: dict(loaded_evm_t.get(ch) or {})
                    for ch in _EVM_CHAINS
                }
                self.active_trades = raw.get("active_trades") or {}
                for _tr in self.active_trades.values():
                    if isinstance(_tr, dict) and _tr.get("alerted"):
                        _rmc = self._resolve_trade_entry_mcap(_tr)
                        if _rmc > 0.0:
                            if _safe_positive_float(_tr.get("alert_mcap")) <= 0.0:
                                _tr["alert_mcap"] = _rmc
                            if _safe_positive_float(_tr.get("entry_mcap")) <= 0.0:
                                _tr["entry_mcap"] = _safe_positive_float(_tr.get("alert_mcap")) or _rmc
                self.recent_closed = raw.get("recent_closed") or []
                self.pair_stats = raw.get("pair_stats") or {}
                self.sol_pair_stats = raw.get("sol_pair_stats") or {}
                loaded_evm_p = raw.get("evm_chain_pair_stats") or {}
                self.evm_chain_pair_stats = {
                    ch: dict(loaded_evm_p.get(ch) or {})
                    for ch in _EVM_CHAINS
                }
                self.last_digest_day = str(raw.get("last_digest_day") or "")
                now_load = time.time()
                self.rug_cooldown_until = {
                    str(k).strip().lower().lstrip("@"): float(v)
                    for k, v in (raw.get("rug_cooldown_until") or {}).items()
                    if float(v or 0.0) > now_load
                }
                # Одноразовый бутстрап связок китов из существующего recent_closed, если оба pair_stats пусты
                if not self.pair_stats and not self.sol_pair_stats and self.recent_closed:
                    seen_cas: set[str] = set()
                    for c in self.recent_closed:
                        ca_k = str(c.get("token_address") or "").lower()
                        if not ca_k or ca_k in seen_cas:
                            continue
                        seen_cas.add(ca_k)
                        bs = list(c.get("buyers") or [])
                        if len(bs) >= 2:
                            pm = float(c.get("peak_mult") or 0.0)
                            rug = bool(c.get("is_rug"))
                            self._record_pair_outcome(
                                bs,
                                pm >= 2.0 and not rug,
                                rug,
                                chain_id=str(c.get("chain_id") or "elysium").lower(),
                            )
                logger.info(
                    "Загружена статистика винрейтов: %d EVM / %d SOL трейдеров, %d активных токенов, %d связок",
                    len(self.traders),
                    len(self.sol_traders),
                    len(self.active_trades),
                    len(self.pair_stats) + len(self.sol_pair_stats),
                )
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s", self.path, exc)

    def save(self, force: bool = False) -> None:
        now_m = time.monotonic()
        if not force and self._last_save_mono > 0.0 and (now_m - self._last_save_mono) < 4.0:
            self._dirty = True
            return
        try:
            # Ограничиваем pair_stats и sol_pair_stats топ-400 самых частых пар
            for p_attr in ("pair_stats", "sol_pair_stats"):
                pmap = getattr(self, p_attr)
                if len(pmap) > 400:
                    top_p = sorted(
                        pmap.items(),
                        key=lambda kv: (int((kv[1] or {}).get("n") or 0), int((kv[1] or {}).get("w2") or 0)),
                        reverse=True,
                    )[:400]
                    setattr(self, p_attr, dict(top_p))
            for ch_k, pmap in list(self.evm_chain_pair_stats.items()):
                if len(pmap) > 400:
                    top_p = sorted(
                        pmap.items(),
                        key=lambda kv: (int((kv[1] or {}).get("n") or 0), int((kv[1] or {}).get("w2") or 0)),
                        reverse=True,
                    )[:400]
                    self.evm_chain_pair_stats[ch_k] = dict(top_p)
            now_save = time.time()
            self.rug_cooldown_until = {
                str(k).strip().lower().lstrip("@"): float(v)
                for k, v in self.rug_cooldown_until.items()
                if float(v or 0.0) > now_save
            }
            tmp = self.path.with_suffix(".tmp")
            payload = {
                "traders": self.traders,
                "sol_traders": self.sol_traders,
                "evm_chain_traders": self.evm_chain_traders,
                "active_trades": self.active_trades,
                "recent_closed": self.recent_closed[-600:],
                "pair_stats": self.pair_stats,
                "sol_pair_stats": self.sol_pair_stats,
                "evm_chain_pair_stats": self.evm_chain_pair_stats,
                "last_digest_day": self.last_digest_day,
                "rug_cooldown_until": self.rug_cooldown_until,
                "updated_at": int(now_save),
            }
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                encoding="utf-8",
            )
            tmp.replace(self.path)
            self._last_save_mono = time.monotonic()
            self._dirty = False
        except Exception as exc:
            logger.error("Ошибка сохранения %s: %s", self.path, exc)

    def flush_if_dirty(self) -> None:
        if self._dirty:
            self.save(force=True)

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

        raw_addr = str(token_address).strip()
        trade = self.active_trades.setdefault(
            t_key,
            {
                "chain_id": chain_id.lower(),
                "token_address": token_address.lower(),
                "raw_address": raw_addr,
                "symbol": symbol,
                "entry_mcap": safe_mc,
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
        if raw_addr and not trade.get("raw_address"):
            trade["raw_address"] = raw_addr
        if _safe_positive_float(trade.get("entry_mcap")) <= 0.0:
            trade["entry_mcap"] = safe_mc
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

    @staticmethod
    def _resolve_trade_entry_mcap(trade: dict[str, Any], default_ts: float | None = None) -> float:
        mc = _safe_positive_float(trade.get("alert_mcap"))
        if mc <= 0.0:
            mc = _safe_positive_float(trade.get("entry_mcap"))
        if mc <= 0.0:
            entries_list = [e for e in (trade.get("entries") or {}).values() if isinstance(e, dict)]
            if entries_list:
                ref_ts = default_ts if default_ts is not None else float("inf")
                first_e = min(entries_list, key=lambda e: float(e.get("entry_ts") or ref_ts))
                mc = _safe_positive_float(first_e.get("entry_mcap"))
        if mc <= 0.0:
            mc = _safe_positive_float(trade.get("last_mcap"))
        return mc

    def mark_alerted(
        self,
        chain_id: str,
        token_address: str,
        symbol: str,
        alert_mcap: float,
        alert_liq: float = 0.0,
        alpha_score: int = 0,
    ) -> None:
        """Помечает токен как реально вышедший алертом в группу (только такие идут в дайджест)."""
        t_key = f"{chain_id.lower()}:{token_address.lower()}"
        trade = self.active_trades.get(t_key)
        safe_mc = _safe_positive_float(alert_mcap)
        if safe_mc <= 0.0 and isinstance(trade, dict):
            safe_mc = self._resolve_trade_entry_mcap(trade)
        if not _is_valid_token_and_mcap(token_address, symbol, safe_mc):
            return
        safe_liq = _safe_positive_float(alert_liq)
        if safe_mc <= 0.0:
            return

        raw_addr = str(token_address).strip()
        now_ts = time.time()
        if trade is None:
            trade = {
                "chain_id": chain_id.lower(),
                "token_address": token_address.lower(),
                "raw_address": raw_addr,
                "symbol": symbol,
                "entry_mcap": safe_mc,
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
                "alpha_score": int(alpha_score or 0),
                "entries": {},
            }
            self.active_trades[t_key] = trade
        else:
            if raw_addr and not trade.get("raw_address"):
                trade["raw_address"] = raw_addr
            # Начинаем чистое окно алерта (и не наследуем до-алертовый пик!),
            # если ранее алерта ещё не было ИЛИ предыдущее 72ч окно алерта уже закрылось.
            if (not trade.get("alerted")) or trade.get("alert_finalized") or _safe_positive_float(trade.get("alert_mcap")) <= 0.0:
                trade["alerted"] = True
                trade["alert_finalized"] = False
                trade["alert_mcap"] = safe_mc
                trade["entry_mcap"] = safe_mc
                trade["alert_peak_mcap"] = safe_mc
                trade["alert_ts"] = now_ts
            else:
                if _safe_positive_float(trade.get("entry_mcap")) <= 0.0:
                    trade["entry_mcap"] = _safe_positive_float(trade.get("alert_mcap")) or safe_mc
                cur_ap = float(trade.get("alert_peak_mcap") or trade.get("alert_mcap") or safe_mc)
                trade["alert_peak_mcap"] = max(cur_ap, safe_mc)
            trade["peak_mcap"] = max(float(trade.get("peak_mcap") or 0.0), safe_mc)
            if safe_liq > 0.0 and float(trade.get("last_liq") or 0.0) <= 0.0:
                trade["last_liq"] = safe_liq
            if alpha_score > 0 and int(trade.get("alpha_score") or 0) < int(alpha_score):
                trade["alpha_score"] = int(alpha_score)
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
        chain_id: str = "elysium",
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
        traders_map = self._traders_map_for(chain_id)
        rec = traders_map.setdefault(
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
        em_hist = list(rec.get("entry_mcaps") or [])
        em_hist.append(round(entry_mcap, 1))
        rec["entry_mcaps"] = em_hist[-12:]
        if mult >= 2.0:
            rec["wins_2x"] = int(rec.get("wins_2x", 0)) + 1
        if mult >= 3.0:
            rec["wins_3x"] = int(rec.get("wins_3x", 0)) + 1
        is_rug = self._is_rug_or_dump(entry_mcap, eff_peak, last_mcap, now_liq, checked=checked)
        if is_rug:
            rec["rugs"] = int(rec.get("rugs", 0)) + 1
        cur_m = (last_mcap / entry_mcap) if (entry_mcap > 0.0 and last_mcap > 0.0) else 0.0
        sim_roi = compute_sim_trade_roi(mult, cur_m, is_rug=is_rug)
        rec["sum_sim_roi"] = round(float(rec.get("sum_sim_roi") or 0.0) + sim_roi, 1)
        rec["sim_roi_calls"] = int(rec.get("sim_roi_calls") or 0) + 1
        rec["sum_peak_mult"] = round(float(rec.get("sum_peak_mult", 0.0)) + min(mult, 25.0), 2)
        rec["sum_buy_usd"] = round(float(rec.get("sum_buy_usd", 0.0)) + _safe_positive_float(entry.get("buy_usd")), 1)
        # Скользящая форма (последние 10 сделок): [peak_mult, is_rug] для горячей/холодной адаптации VIP
        hist = rec.get("recent")
        if not isinstance(hist, list):
            hist = []
        hist.append([round(min(mult, 25.0), 2), 1 if is_rug else 0])
        rec["recent"] = hist[-10:]
        if is_rug and len(hist) >= 2 and int(hist[-1][1]) == 1 and int(hist[-2][1]) == 1:
            self.rug_cooldown_until[h_key] = time.time() + 7 * 86400.0

    def record_exit(
        self,
        chain_id: str,
        token_address: str,
        handle: str,
        exit_mcap: float,
        *,
        exit_ts: float | None = None,
        is_full_exit: bool = True,
    ) -> dict[str, Any] | None:
        """Tracks real hold time and exit multiple to auto-fade serial jeets dumping on the group."""
        _ = is_full_exit
        ch = str(chain_id or "").strip().lower()
        ca = str(token_address or "").strip().lower()
        h_key = str(handle or "").strip().lower().lstrip("@")
        if not ch or not ca or not h_key:
            return None
        t_key = f"{ch}:{ca}"
        trade = self.active_trades.get(t_key)
        if not isinstance(trade, dict):
            return None
        entries = trade.get("entries") or {}
        entry = entries.get(h_key) if isinstance(entries, dict) else None
        if not isinstance(entry, dict) or entry.get("exit_recorded"):
            return None
        now = float(exit_ts if exit_ts is not None else time.time())
        ent_ts = float(entry.get("entry_ts") or now)
        ent_mc = _safe_positive_float(entry.get("entry_mcap"))
        ex_mc = _safe_positive_float(exit_mcap)
        hold_min = max(0.0, (now - ent_ts) / 60.0)
        exit_mult = (ex_mc / ent_mc) if (ent_mc > 0.0 and ex_mc > 0.0) else 0.0
        is_jeet = bool(hold_min <= 5.0 or (hold_min <= 15.0 and 0.0 < exit_mult < 1.35))
        entry["exit_recorded"] = True
        entry["exit_ts"] = round(now, 1)
        if ex_mc > 0.0:
            entry["exit_mcap"] = round(ex_mc, 1)
        traders_map = self._traders_map_for(ch)
        rec = traders_map.setdefault(
            h_key,
            {
                "handle": str(entry.get("handle") or handle).strip().lstrip("@"),
                "total_calls": 0,
                "wins_2x": 0,
                "wins_3x": 0,
                "rugs": 0,
                "sum_peak_mult": 0.0,
                "sum_buy_usd": 0.0,
            },
        )
        rec["exit_calls"] = int(rec.get("exit_calls") or 0) + 1
        if is_jeet:
            rec["jeet_exits"] = int(rec.get("jeet_exits") or 0) + 1
        hh = list(rec.get("hold_mins_hist") or [])
        hh.append(round(hold_min, 1))
        rec["hold_mins_hist"] = hh[-12:]
        if exit_mult > 0.0:
            rec["sum_exit_mult"] = round(float(rec.get("sum_exit_mult") or 0.0) + min(exit_mult, 25.0), 2)
            rec["exit_mult_calls"] = int(rec.get("exit_mult_calls") or 0) + 1
        self.save()
        return {"hold_min": round(hold_min, 1), "exit_mult": round(exit_mult, 2), "is_jeet": is_jeet}

    def get_hold_profile(self, handle: str, chain_id: str = "solana") -> tuple[float | None, float | None, int]:
        rec = self._resolve_combined_rec(handle.strip().lower().lstrip("@"), str(chain_id or "solana").lower())
        if not rec:
            return None, None, 0
        ec = int(rec.get("exit_calls") or 0)
        if ec <= 0:
            return None, None, 0
        je = int(rec.get("jeet_exits") or 0)
        hh = [float(x) for x in (rec.get("hold_mins_hist") or []) if isinstance(x, (int, float))]
        med_h = round(float(statistics.median(hh)), 1) if hh else None
        return med_h, round(je / ec, 3), ec

    def _record_pair_outcome(
        self,
        buyers: list[str],
        is_win_2x: bool,
        is_rug: bool,
        chain_id: str = "elysium",
    ) -> None:
        """Записывает совместный результат всех пар китов (до 8 покупателей), вошедших в одну монету."""
        uniq = sorted({str(b).strip().lower().lstrip("@") for b in buyers if b and not str(b).lower().startswith("shadow ")})[:8]
        if len(uniq) < 2:
            return
        pair_map = self._pair_map_for(chain_id)
        for i in range(len(uniq)):
            for j in range(i + 1, len(uniq)):
                pk = f"{uniq[i]}|{uniq[j]}"
                st = pair_map.setdefault(pk, {"n": 0, "w2": 0, "rugs": 0})
                st["n"] = int(st.get("n") or 0) + 1
                if is_win_2x:
                    st["w2"] = int(st.get("w2") or 0) + 1
                if is_rug:
                    st["rugs"] = int(st.get("rugs") or 0) + 1

    def get_best_synergy(
        self,
        handles: list[str],
        chain_id: str = "elysium",
    ) -> tuple[str, str, int, int] | None:
        """Возвращает лучшую проверенную связку среди покупателей монеты (n >= 3, WR 2x+ >= 60%, 0 рагов)."""
        clean: dict[str, str] = {}
        for h in handles:
            hs = str(h or "").strip().lstrip("@")
            if hs and not hs.lower().startswith("shadow "):
                clean[hs.lower()] = hs
        keys = sorted(clean.keys())
        if len(keys) < 2:
            return None
        pair_map = self._pair_map_for(chain_id)
        best: tuple[float, int, str, str, int, int] | None = None
        for i in range(len(keys)):
            for j in range(i + 1, len(keys)):
                st = pair_map.get(f"{keys[i]}|{keys[j]}")
                if not isinstance(st, dict):
                    continue
                n = int(st.get("n") or 0)
                w2 = int(st.get("w2") or 0)
                rugs = int(st.get("rugs") or 0)
                if n >= 3 and rugs == 0 and (w2 / n) >= 0.60:
                    cand = (w2 / n, n, clean[keys[i]], clean[keys[j]], w2, n)
                    if best is None or cand[:2] > best[:2]:
                        best = cand
        if best is None:
            return None
        return best[2], best[3], best[4], best[5]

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
        addr_to_raw: dict[str, str] = {}
        for k in pending_keys:
            tr_k = self.active_trades[k]
            addr = str(tr_k["token_address"]).lower()
            raw_a = str(tr_k.get("raw_address") or tr_k["token_address"]).strip()
            addr_to_keys.setdefault(addr, []).append(k)
            if raw_a:
                addr_to_raw[addr] = raw_a

        live_best: dict[tuple[str, str], tuple[float, float]] = {}  # (chain_lower, addr_lower) -> (best_liq, mcap)
        fetched_addrs: set[str] = set()
        single_checked_addrs: set[str] = set()
        single_fallbacks = 0
        max_single_fallbacks = 12
        unique_addrs = list(addr_to_keys.keys())

        def _ingest_pairs(pairs_list: Any) -> None:
            for p in pairs_list or []:
                if not isinstance(p, dict):
                    continue
                base_addr = str((p.get("baseToken") or {}).get("address") or "").lower()
                if base_addr not in addr_to_keys:
                    continue
                chain_l = str(p.get("chainId") or "").lower()
                liq = _safe_positive_float((p.get("liquidity") or {}).get("usd"))
                mc = _safe_positive_float(p.get("marketCap") or p.get("fdv"))
                if mc > 0.0 and not is_sane_mcap_for_liq(mc, liq):
                    continue
                ck = (chain_l, base_addr)
                if liq > live_best.get(ck, (-1.0, 0.0))[0]:
                    live_best[ck] = (liq, mc)
                    _put_cached_live_pair(chain_l, base_addr, p)

        # Reuse fresh shared live_pair cache on periodic sweeps (skip when force=True)
        addrs_to_fetch: list[str] = []
        if not force:
            for a in unique_addrs:
                exp_chains = {
                    str(self.active_trades[tk].get("chain_id") or "elysium").lower()
                    for tk in addr_to_keys.get(a, [])
                }
                all_hit = True
                for ch_e in exp_chains:
                    cached_p = _get_cached_live_pair(ch_e, a, max_age_sec=45.0)
                    if isinstance(cached_p, dict):
                        liq_c = _safe_positive_float((cached_p.get("liquidity") or {}).get("usd"))
                        mc_c = _safe_positive_float(cached_p.get("marketCap") or cached_p.get("fdv"))
                        if mc_c > 0.0 and is_sane_mcap_for_liq(mc_c, liq_c):
                            live_best[(ch_e, a)] = (liq_c, mc_c)
                            fetched_addrs.add(a)
                            continue
                    all_hit = False
                if not all_hit:
                    addrs_to_fetch.append(a)
        else:
            addrs_to_fetch = list(unique_addrs)

        xl_addrs = [
            a for a in addrs_to_fetch
            if any(str(self.active_trades[tk].get("chain_id") or "").lower() in ("xlayer", "x-layer") for tk in addr_to_keys.get(a, []))
        ]
        ds_addrs = [a for a in addrs_to_fetch if a not in set(xl_addrs)]
        if xl_addrs:
            try:
                from web_intel import fetch_geckoterminal_token_pairs

                xl_pairs = await fetch_geckoterminal_token_pairs(client, "xlayer", xl_addrs, ttl_sec=15.0, timeout=10.0)
                fetched_addrs.update(xl_addrs)
                single_checked_addrs.update(xl_addrs)
                _ingest_pairs(xl_pairs)
            except Exception as exc_xl:
                logger.debug("Ошибка обновления X Layer в TraderStatsEngine: %s", exc_xl)

        for i in range(0, len(ds_addrs), 5):
            chunk_low = ds_addrs[i : i + 5]
            chunk_raw = [addr_to_raw.get(a, a) for a in chunk_low]
            try:
                resp = await client.get(
                    DEX_TOKENS_BATCH_URL.format(addresses=",".join(chunk_raw)),
                    timeout=10.0,
                )
                if resp.status_code != 200:
                    continue
                fetched_addrs.update(chunk_low)
                _ingest_pairs((resp.json() or {}).get("pairs"))
                if len(chunk_low) == 1:
                    single_checked_addrs.add(chunk_low[0])
                elif len(chunk_low) > 1:
                    for a in chunk_low:
                        exp_chains = {
                            str(self.active_trades[tk].get("chain_id") or "elysium").lower()
                            for tk in addr_to_keys.get(a, [])
                        }
                        if any((ch_e, a) not in live_best for ch_e in exp_chains):
                            if single_fallbacks >= max_single_fallbacks:
                                break
                            single_fallbacks += 1
                            try:
                                r1 = await client.get(
                                    DEX_TOKENS_BATCH_URL.format(addresses=addr_to_raw.get(a, a)),
                                    timeout=6.0,
                                )
                                if r1.status_code == 200:
                                    single_checked_addrs.add(a)
                                    _ingest_pairs((r1.json() or {}).get("pairs"))
                            except Exception as exc1:
                                logger.debug("Single-CA fallback error for %s: %s", a, exc1)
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
                    if trade.get("alerted") and _safe_positive_float(trade.get("alert_mcap")) <= 0.0:
                        trade["alert_mcap"] = self._resolve_trade_entry_mcap(trade, now_ts) or now_mc
                    if _safe_positive_float(trade.get("entry_mcap")) <= 0.0:
                        trade["entry_mcap"] = _safe_positive_float(trade.get("alert_mcap")) or now_mc
                    # 2-tick confirmed peak updates (kills 1-tick spikes in REPORT and trader winrates)
                    ref_em = (
                        _safe_positive_float(trade.get("entry_mcap"))
                        or _safe_positive_float(trade.get("alert_mcap"))
                        or now_mc
                    )
                    ok_pk, conf_mc = confirm_peak_mcap_tick(
                        trade, now_mc, ref_em, now_liq, min_liq=PEAK_MIN_LIQ_USD
                    )
                    if ok_pk and conf_mc > 0.0:
                        trade["peak_mcap"] = max(float(trade.get("peak_mcap") or 0.0), conf_mc)
                        if trade.get("alerted") and not trade.get("alert_finalized"):
                            base_ap = float(trade.get("alert_peak_mcap") or trade.get("alert_mcap") or 0.0)
                            trade["alert_peak_mcap"] = max(base_ap, conf_mc)
                        for entry in (trade.get("entries") or {}).values():
                            if not entry.get("finalized"):
                                cur_ep = float(entry.get("peak_mcap") or entry.get("entry_mcap") or 0.0)
                                entry["peak_mcap"] = max(cur_ep, conf_mc)
            elif addr in single_checked_addrs and trade.get("checked_once"):
                trade["miss_count"] = int(trade.get("miss_count") or 0) + 1
                if int(trade["miss_count"]) >= 3:
                    now_liq = 0.0
                    trade["last_liq"] = 0.0
            trade["last_checked_ts"] = now_ts

            checked_once = bool(trade.get("checked_once"))
            last_mcap = float(trade.get("last_mcap") or 0.0)
            entries_map = trade.get("entries") or {}
            all_entries_done = True
            entry_finalize_after = (
                ALERTED_FINALIZE_AFTER_SECONDS
                if bool(trade.get("alerted"))
                else FINALIZE_AFTER_SECONDS
            )

            for entry in entries_map.values():
                if entry.get("finalized"):
                    continue
                age_s = now_ts - float(entry.get("entry_ts") or now_ts)
                is_rugged = checked_once and now_liq < RUG_LIQ_THRESHOLD_USD and age_s >= 900.0
                if age_s >= entry_finalize_after or is_rugged:
                    # Используем личный peak_mcap этого входа (для старых записей без поля — max(entry, last))
                    entry_mc = _safe_positive_float(entry.get("entry_mcap"))
                    if "peak_mcap" in entry:
                        entry_peak = _safe_positive_float(entry.get("peak_mcap"))
                    else:
                        entry_peak = max(entry_mc, last_mcap)
                    self._finalize_entry(entry, entry_peak, last_mcap, now_liq, checked=checked_once, chain_id=ch_l)
                    finalized_count += 1
                else:
                    all_entries_done = False

            # Отдельная финализация 72ч окна алерта (в т.ч. alert-only без entries, например FOMO THESIS)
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
                if alert_age_s >= ALERTED_FINALIZE_AFTER_SECONDS or alert_rugged:
                    trade["alert_finalized"] = True
                    alert_still_open = False
                    alert_mc = self._resolve_trade_entry_mcap(trade, now_ts)
                    alert_peak = max(
                        alert_mc,
                        _safe_positive_float(trade.get("alert_peak_mcap") or trade.get("peak_mcap")),
                    )
                    if alert_mc > 0.0:
                        flow_usd, all_buyers, _ = self._collect_unflushed_flow(trade, mark_flushed=True)
                        pmult = round(min(alert_peak / alert_mc, 100.0), 2)
                        is_alert_rug = self._is_rug_or_dump(
                            alert_mc, alert_peak, last_mcap, now_liq, checked=checked_once
                        )
                        if not trade.get("pair_recorded") and len(all_buyers) >= 2:
                            self._record_pair_outcome(all_buyers, pmult >= 2.0 and not is_alert_rug, is_alert_rug, chain_id=ch_l)
                            trade["pair_recorded"] = True
                        self.recent_closed.append(
                            {
                                "chain_id": ch_l,
                                "token_address": addr,
                                "raw_address": str(trade.get("raw_address") or addr),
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
                                "alpha_score": int(trade.get("alpha_score") or 0),
                                "is_rug": is_alert_rug,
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
                    pmult = round(peak_mc / base_mc, 2) if base_mc > 0.0 else 0.0
                    is_tail_rug = self._is_rug_or_dump(
                        base_mc, peak_mc, last_mcap, now_liq, checked=checked_once
                    )
                    if not trade.get("pair_recorded") and len(all_buyers) >= 2:
                        self._record_pair_outcome(all_buyers, pmult >= 2.0 and not is_tail_rug, is_tail_rug, chain_id=ch_l)
                        trade["pair_recorded"] = True
                    self.recent_closed.append(
                        {
                            "chain_id": ch_l,
                            "token_address": addr,
                            "raw_address": str(trade.get("raw_address") or addr),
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
                            "is_rug": is_tail_rug,
                            "closed_at": int(now_ts),
                        }
                    )
                keys_to_prune.append(k)

        for k in keys_to_prune:
            self.active_trades.pop(k, None)

        # Чистим журнал recent_closed старше 72 часов
        cutoff_72h = now_ts - 72 * 3600.0
        if self.recent_closed:
            self.recent_closed = [
                x for x in self.recent_closed if float(x.get("closed_at") or 0.0) >= cutoff_72h
            ]

        if finalized_count > 0 or alert_closed_count > 0 or keys_to_prune or live_best or stale_pruned:
            self.save()
            if finalized_count > 0:
                logger.info("📊 Зафиксировано %d сделок в авто-рейтинг винрейтов FOMO.", finalized_count)

        return finalized_count

    def get_stats(self, handle: str, chain_id: str = "elysium") -> dict[str, Any] | None:
        traders_map = self._traders_map_for(chain_id)
        return traders_map.get(handle.strip().lower().lstrip("@"))

    @staticmethod
    def _qualifies_bootstrap_ultra(fomo_profile: dict[str, Any] | None) -> bool:
        """Стартовый бутстрап элиты ULTRA SMART по подтверждённым PnL или балансу + долгосрочному профиту."""
        if not isinstance(fomo_profile, dict):
            return False
        if not (fomo_profile.get("userId") or fomo_profile.get("fomo_verified")):
            return False
        p7 = _safe_positive_float(fomo_profile.get("pnl_7d"))
        p30 = _safe_positive_float(fomo_profile.get("pnl_30d"))
        p_all = _safe_positive_float(fomo_profile.get("pnl_all"))
        bal = _safe_positive_float(fomo_profile.get("balance_usd"))
        return (
            (p7 >= BOOTSTRAP_ULTRA_MIN_PNL_7D and p30 >= BOOTSTRAP_ULTRA_MIN_PNL_30D)
            or (p7 >= 25_000.0 and p_all >= 150_000.0)
            or (
                bal >= BOOTSTRAP_ULTRA_MIN_BALANCE_USD
                and p_all >= BOOTSTRAP_ULTRA_MIN_PNL_ALL_WITH_BAL
                and (p30 >= 25_000.0 or p7 >= 5_000.0)
            )
        )

    _qualifies_sol_bootstrap_ultra = _qualifies_bootstrap_ultra

    def get_trader_entry_class(
        self,
        handle: str,
        *,
        pinned_vips: set[str] | None = None,
        fomo_profile: dict[str, Any] | None = None,
    ) -> str:
        """
        Soft Core vs Archive classifier (keeps ALL wallets in memory for PrivateInsiderHunter!):
        - 'core': pinned VIP, WR >= 30% on 5+ calls, median entry < $300K (2+ entries), or single entry < $150K;
        - 'late_kol': >= 2 entries with median >= $300K, or dead/walletless profile (no EVM & no SOL);
        - 'normal': insufficient history yet.
        """
        import statistics

        h = str(handle or "").strip().lstrip("@").lower()
        if not h:
            return "late_kol"
        if pinned_vips and h in {str(x).strip().lstrip("@").lower() for x in pinned_vips}:
            return "core"

        now_m = time.monotonic()
        cached = self._entry_class_cache.get(h)
        if cached and (now_m - cached[0]) < 300.0:
            return cached[1]

        def _store(val: str) -> str:
            if len(self._entry_class_cache) > 1500:
                self._entry_class_cache.clear()
            self._entry_class_cache[h] = (now_m, val)
            return val

        # High WR across any tracked chain -> core
        for ch_map in (self.traders, self.sol_traders, *(self.evm_chain_traders.values())):
            rec = ch_map.get(h) if isinstance(ch_map, dict) else None
            if isinstance(rec, dict):
                n_calls = int(rec.get("total_calls") or rec.get("calls") or 0)
                w2 = int(rec.get("wins_2x") or 0)
                if n_calls >= 5 and (w2 / n_calls) >= 0.30:
                    return _store("core")

        mcaps: list[float] = []
        for ch_map in (self.traders, self.sol_traders, *(self.evm_chain_traders.values())):
            rec = ch_map.get(h) if isinstance(ch_map, dict) else None
            if isinstance(rec, dict):
                for raw_em in (rec.get("entry_mcaps") or []):
                    em_v = _safe_positive_float(raw_em)
                    if em_v > 0.0:
                        mcaps.append(em_v)
        for tr in self.active_trades.values():
            if not isinstance(tr, dict):
                continue
            entries = tr.get("entries") or {}
            e_rec = entries.get(h) if isinstance(entries, dict) else None
            if isinstance(e_rec, dict):
                em = float(e_rec.get("entry_mcap") or tr.get("alert_mcap") or 0.0)
                if em > 0.0:
                    mcaps.append(em)
        if len(mcaps) < 2:
            for cl in self.recent_closed:
                if not isinstance(cl, dict):
                    continue
                buyers = [str(b).strip().lstrip("@").lower() for b in (cl.get("buyers") or [])]
                if h in buyers:
                    em = float(cl.get("entry_mcap") or 0.0)
                    if em > 0.0:
                        mcaps.append(em)

        if len(mcaps) >= 2:
            med = float(statistics.median(mcaps))
            return _store("core" if med < 300_000.0 else "late_kol")
        if len(mcaps) == 1 and mcaps[0] < 150_000.0:
            return _store("core")

        if isinstance(fomo_profile, dict) and not fomo_profile.get("evm") and not fomo_profile.get("solana"):
            return _store("late_kol")

        return _store("normal")

    def is_cross_chain_fade(
        self,
        handle: str,
        *,
        flips: int = 0,
        is_manual_muted: bool = False,
        now_ts: float | None = None,
    ) -> bool:
        """True if trader is muted/flipper, on 7d 2-rug cooldown, or fades on ANY tracked chain."""
        if is_manual_muted or int(flips or 0) >= 2:
            return True
        h = handle.strip().lower().lstrip("@")
        if not h:
            return False
        now = float(now_ts if now_ts is not None else time.time())
        if float(self.rug_cooldown_until.get(h) or 0.0) > now:
            return True
        for ch_map in (self.sol_traders, *(self.evm_chain_traders.values())):
            rec = ch_map.get(h) if isinstance(ch_map, dict) else None
            if not isinstance(rec, dict):
                continue
            n = int(rec.get("total_calls") or 0)
            w2 = int(rec.get("wins_2x") or 0)
            rugs = int(rec.get("rugs") or 0)
            if n <= 0:
                continue
            wr2 = w2 / n
            rug_rate = rugs / n
            if (
                (n >= 5 and rug_rate >= 0.38)
                or (n >= 3 and rugs >= 2 and w2 == 0)
                or (rugs >= 3 and rug_rate >= 0.30)
                or (n >= 6 and w2 == 0)
                or (n >= AUTO_MUTE_MIN_CALLS and wr2 <= AUTO_MUTE_MAX_WR2)
            ):
                return True
        # Combined EVM check catches cross-chain ruggers split across EVM chains
        agg_n = 0
        agg_w2 = 0
        agg_rugs = 0
        for ch_k in _EVM_CHAINS:
            r_ch = (self.evm_chain_traders.get(ch_k) or {}).get(h)
            if isinstance(r_ch, dict):
                agg_n += int(r_ch.get("total_calls") or 0)
                agg_w2 += int(r_ch.get("wins_2x") or 0)
                agg_rugs += int(r_ch.get("rugs") or 0)
        if agg_n >= 3:
            agg_rr = agg_rugs / agg_n
            agg_wr2 = agg_w2 / agg_n
            if (
                (agg_n >= 5 and agg_rr >= 0.38)
                or (agg_rugs >= 2 and agg_w2 == 0)
                or (agg_rugs >= 3 and agg_rr >= 0.30)
                or (agg_n >= 6 and agg_w2 == 0)
                or (agg_n >= AUTO_MUTE_MIN_CALLS and agg_wr2 <= AUTO_MUTE_MAX_WR2)
            ):
                return True
        sol_r = self.sol_traders.get(h) if isinstance(self.sol_traders, dict) else None
        if isinstance(sol_r, dict):
            s_ec = int(sol_r.get("exit_calls") or 0)
            if s_ec >= 3 and (int(sol_r.get("jeet_exits") or 0) / s_ec) >= 0.45:
                return True
        evm_ec = 0
        evm_je = 0
        for ch_k in _EVM_CHAINS:
            er = (self.evm_chain_traders.get(ch_k) or {}).get(h)
            if isinstance(er, dict):
                evm_ec += int(er.get("exit_calls") or 0)
                evm_je += int(er.get("jeet_exits") or 0)
        if evm_ec >= 3 and (evm_je / evm_ec) >= 0.45:
            return True
        return False

    def get_edge_tier(
        self,
        handle: str,
        chain_id: str = "solana",
        *,
        flips: int = 0,
        is_manual_muted: bool = False,
    ) -> str:
        """
        Unified 3-tier performance system (Item #17 — replaces ultra_boot / VIP / Whale labels):
        - 'fade': manually muted, flips >= 2, 7d 2-rug cooldown, or fades on ANY chain.
        - 'proven': calls >= 5, not cold, wr2 >= 35%, avg_mult >= 2.0x, rug_rate <= 20%, flips < 2.
        - 'active': everyone else (never triggers solo microcap gambles).
        """
        if self.is_cross_chain_fade(handle, flips=flips, is_manual_muted=is_manual_muted):
            return "fade"
        c_low = str(chain_id or "solana").lower()
        h = handle.strip().lower().lstrip("@")
        rec = self._resolve_combined_rec(h, c_low)
        if not rec:
            return "active"
        n = int(rec.get("total_calls") or 0)
        w2 = int(rec.get("wins_2x") or 0)
        rugs = int(rec.get("rugs") or 0)
        if n <= 0:
            return "active"
        wr2 = w2 / n
        rug_rate = rugs / n
        avg_mult = float(rec.get("sum_peak_mult") or 0.0) / n
        sim_n = int(rec.get("sim_roi_calls") or 0)
        avg_sim_roi = (float(rec.get("sum_sim_roi") or 0.0) / sim_n) if sim_n > 0 else None
        exit_n = int(rec.get("exit_calls") or 0)
        jeet_rate = (int(rec.get("jeet_exits") or 0) / exit_n) if exit_n > 0 else 0.0
        if (
            (n >= 3 and rug_rate >= 0.30)
            or (rugs >= 3 and rug_rate >= 0.25)
            or (n >= 6 and w2 == 0)
            or (n >= AUTO_MUTE_MIN_CALLS and wr2 <= AUTO_MUTE_MAX_WR2)
            or (sim_n >= 6 and avg_sim_roi is not None and avg_sim_roi <= -25.0)
            or (exit_n >= 3 and jeet_rate >= 0.45)
        ):
            return "fade"
        sim_ok_proven = (sim_n < 5) or (avg_sim_roi is not None and avg_sim_roi >= 5.0)
        is_strong_evm = c_low in _EVM_CHAINS and n >= 4 and wr2 >= 0.45 and avg_mult >= 2.0 and rug_rate <= 0.15
        is_proven = sim_ok_proven and (is_strong_evm or (n >= 5 and wr2 >= 0.35 and avg_mult >= 2.0 and rug_rate <= 0.18))
        if is_proven:
            recent = [x for x in (rec.get("recent") or []) if isinstance(x, list) and len(x) >= 2]
            is_cold = False
            if len(recent) >= 6:
                last6 = recent[-6:]
                if sum(1 for x in last6 if float(x[0]) >= 2.0 and int(x[1]) == 0) == 0 or sum(1 for x in last6 if int(x[1]) == 1) >= 3:
                    is_cold = True
            if not is_cold:
                return "proven"
        return "active"

    def _resolve_combined_rec(self, h_low: str, c_low: str) -> dict[str, Any] | None:
        traders_map = self._traders_map_for(c_low)
        rec = traders_map.get(h_low)
        n = int((rec or {}).get("total_calls") or 0)
        if c_low in _EVM_CHAINS and n < 5:
            agg_calls = 0
            agg_w2 = 0
            agg_w3 = 0
            agg_rugs = 0
            agg_sum_m = 0.0
            agg_sum_sim = 0.0
            agg_sim_n = 0
            agg_ec = 0
            agg_je = 0
            agg_hh: list[float] = []
            agg_sum_em = 0.0
            agg_emc = 0
            agg_recent: list[Any] = []
            for ch_k in _EVM_CHAINS:
                r_ch = (self.evm_chain_traders.get(ch_k) or {}).get(h_low)
                if isinstance(r_ch, dict):
                    agg_calls += int(r_ch.get("total_calls") or 0)
                    agg_w2 += int(r_ch.get("wins_2x") or 0)
                    agg_w3 += int(r_ch.get("wins_3x") or 0)
                    agg_rugs += int(r_ch.get("rugs") or 0)
                    agg_sum_m += float(r_ch.get("sum_peak_mult") or 0.0)
                    agg_sum_sim += float(r_ch.get("sum_sim_roi") or 0.0)
                    agg_sim_n += int(r_ch.get("sim_roi_calls") or 0)
                    agg_ec += int(r_ch.get("exit_calls") or 0)
                    agg_je += int(r_ch.get("jeet_exits") or 0)
                    agg_hh.extend(float(x) for x in (r_ch.get("hold_mins_hist") or []) if isinstance(x, (int, float)))
                    agg_sum_em += float(r_ch.get("sum_exit_mult") or 0.0)
                    agg_emc += int(r_ch.get("exit_mult_calls") or 0)
                    agg_recent.extend(x for x in (r_ch.get("recent") or []) if isinstance(x, list) and len(x) >= 2)
            if agg_calls > n:
                return {
                    "total_calls": agg_calls,
                    "wins_2x": agg_w2,
                    "wins_3x": agg_w3,
                    "rugs": agg_rugs,
                    "sum_peak_mult": agg_sum_m,
                    "sum_sim_roi": agg_sum_sim,
                    "sim_roi_calls": agg_sim_n,
                    "exit_calls": agg_ec,
                    "jeet_exits": agg_je,
                    "hold_mins_hist": agg_hh[-12:],
                    "sum_exit_mult": agg_sum_em,
                    "exit_mult_calls": agg_emc,
                    "recent": agg_recent[-10:],
                }
        return rec if isinstance(rec, dict) else None

    def get_sim_roi(self, handle: str, chain_id: str = "solana") -> tuple[float | None, int]:
        rec = self._resolve_combined_rec(handle.strip().lower().lstrip("@"), str(chain_id or "solana").lower())
        if not rec:
            return None, 0
        sim_n = int(rec.get("sim_roi_calls") or 0)
        if sim_n <= 0:
            return None, 0
        return round(float(rec.get("sum_sim_roi") or 0.0) / sim_n, 1), sim_n

    def get_tier(
        self,
        handle: str,
        static_vips: set[str],
        static_muted: set[str],
        chain_id: str = "solana",
        fomo_profile: dict[str, Any] | None = None,
    ) -> str:
        """
        Backward-compatible performance tier (Item #17):
        - ZERO ultra_boot (0-call FOMO leaderboard elevation deleted!).
        - ZERO static VIP bypass (real tracked stats rule equally for everyone!).
        - Returns 'muted' (fade), 'ultra' (proven 8+ high bar), 'vip' (proven 5+), or 'normal' (active).
        """
        _ = (static_vips, fomo_profile)
        c_low = str(chain_id or "solana").lower()
        h = handle.strip().lower().lstrip("@")
        edge = self.get_edge_tier(h, chain_id=c_low)
        if edge == "fade":
            return "muted"
        if edge == "proven":
            rec = self._resolve_combined_rec(h, c_low) or {}
            n = int(rec.get("total_calls") or 0)
            w2 = int(rec.get("wins_2x") or 0)
            rugs = int(rec.get("rugs") or 0)
            wr2 = (w2 / n) if n else 0.0
            rug_rate = (rugs / n) if n else 1.0
            avg_mult = (float(rec.get("sum_peak_mult") or 0.0) / n) if n else 0.0
            if (
                n >= AUTO_ULTRA_MIN_CALLS
                and wr2 >= AUTO_ULTRA_MIN_WR2
                and avg_mult >= AUTO_ULTRA_MIN_AVG_MULT
                and rug_rate <= AUTO_ULTRA_MAX_RUG_RATE
            ):
                return "ultra"
            return "vip"
        if c_low == "elysium" and h in (static_muted or set()):
            return "muted"
        return "normal"

    def format_trader_edge_badge(
        self,
        handle: str,
        chain_id: str = "solana",
        buy_usd: float = 0.0,
    ) -> str:
        """Crisp objective edge badge: e.g. '47% · 2.8x' or '3.2× size' (zero fake VIP/WHALE labels)."""
        rec = self._resolve_combined_rec(handle.strip().lower().lstrip("@"), str(chain_id or "solana").lower())
        parts: list[str] = []
        if rec:
            n = int(rec.get("total_calls") or 0)
            if n >= 3:
                w2 = int(rec.get("wins_2x") or 0)
                wr_pct = int(round((w2 / n) * 100.0))
                avg_m = float(rec.get("sum_peak_mult") or 0.0) / n
                parts.append(f"{wr_pct}% · {avg_m:.1f}x")
            if n >= 2 and buy_usd >= 3000.0:
                avg_b = float(rec.get("sum_buy_usd") or 0.0) / n
                if avg_b >= 200.0 and (buy_usd / avg_b) >= 2.5:
                    parts.append(f"{buy_usd / avg_b:.1f}× size")
        return " · ".join(parts)

    def format_badge(self, handle: str, chain_id: str = "solana") -> str:
        """Objective short stats badge (delegates to format_trader_edge_badge)."""
        return self.format_trader_edge_badge(handle, chain_id=chain_id)

    def get_avg_buy_usd(self, handle: str, chain_id: str = "elysium") -> tuple[float, int]:
        """Возвращает (средний чек USD, число сделок) для детектора повышенной убеждённости (Conviction Size)."""
        rec = self.get_stats(handle, chain_id=chain_id)
        if not rec:
            return 0.0, 0
        n = int(rec.get("total_calls") or 0)
        if n <= 0:
            return 0.0, 0
        return float(rec.get("sum_buy_usd") or 0.0) / n, n

    def get_leaderboard(
        self,
        min_calls: int = 5,
        chain_id: str = "elysium",
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Возвращает (топ-10 снайперов, топ-5 авто-мута) для дайджеста и рейтинга."""
        traders_map = self._traders_map_for(chain_id)
        eligible: list[dict[str, Any]] = []
        for rec in traders_map.values():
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

    def get_multichain_leaderboard(
        self,
        min_calls: int = 5,
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Агрегирует рейтинг снайперов и авто-мутов по Base, Ethereum, BSC и Elysium."""
        agg: dict[str, dict[str, Any]] = {}
        maps_to_agg = [self.traders] + [self.evm_chain_traders.get(ch) or {} for ch in _EVM_CHAINS]
        for tmap in maps_to_agg:
            for h_key, rec in tmap.items():
                if not isinstance(rec, dict):
                    continue
                cur = agg.setdefault(
                    h_key,
                    {
                        "handle": str(rec.get("handle") or h_key),
                        "n": 0,
                        "w2": 0,
                        "w3": 0,
                        "rugs": 0,
                        "sum_mult": 0.0,
                        "sum_usd": 0.0,
                    },
                )
                cur["n"] += int(rec.get("total_calls") or 0)
                cur["w2"] += int(rec.get("wins_2x") or 0)
                cur["w3"] += int(rec.get("wins_3x") or 0)
                cur["rugs"] += int(rec.get("rugs") or 0)
                cur["sum_mult"] += float(rec.get("sum_peak_mult") or 0.0)
                cur["sum_usd"] += float(rec.get("sum_buy_usd") or 0.0)
        eligible: list[dict[str, Any]] = []
        for cur in agg.values():
            n = int(cur["n"])
            if n < min_calls:
                continue
            eligible.append(
                {
                    "handle": cur["handle"],
                    "n": n,
                    "w2": cur["w2"],
                    "w3": cur["w3"],
                    "rugs": cur["rugs"],
                    "wr2": cur["w2"] / n,
                    "wr3": cur["w3"] / n,
                    "avg_mult": cur["sum_mult"] / n,
                    "avg_usd": cur["sum_usd"] / n,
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
        self.save(force=True)

    def _repo_rel_path(self) -> str:
        base_dir = Path(__file__).resolve().parent
        try:
            return self.path.resolve().relative_to(base_dir).as_posix()
        except Exception:
            return self.path.name

    async def sync_to_github(self, client: httpx.AsyncClient) -> bool:
        """Мгновенно сохраняет trader_stats.json в GitHub с защитой от гонок (Lock + retry на 409)."""
        self.flush_if_dirty()
        token = (os.getenv("GH_PAT") or os.getenv("GITHUB_TOKEN") or "").strip()
        repo = os.getenv("GITHUB_REPOSITORY", "vampyrials/hex-oracle").strip()
        if not token or not repo or not self.path.exists():
            return False
        lid = id(asyncio.get_running_loop())
        if self._sync_lock is None or self._sync_lock_loop_id != lid:
            self._sync_lock = asyncio.Lock()
            self._sync_lock_loop_id = lid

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
            ch_item = str(item.get("chain_id") or item.get("chain") or "elysium").strip().lower()
            if ch_item in ("elysium", "ely"):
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
            ch_tr = str(trade.get("chain_id") or trade.get("chain") or "elysium").strip().lower()
            if ch_tr in ("elysium", "ely"):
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
            base_mc = self._resolve_trade_entry_mcap(trade, now_ts)
            if base_mc > 0.0:
                if _safe_positive_float(trade.get("alert_mcap")) <= 0.0:
                    trade["alert_mcap"] = base_mc
                if _safe_positive_float(trade.get("entry_mcap")) <= 0.0:
                    trade["entry_mcap"] = base_mc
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
            pmult = round(peak_mc / base_mc, 2)
            checked = bool(trade.get("checked_once")) or (last_liq > 0.0)
            buyers_all = [str(e.get("handle") or "") for e in entries_list if e.get("handle")]
            _upsert_digest_item(
                {
                    "chain_id": str(trade.get("chain_id") or "elysium"),
                    "token_address": addr,
                    "raw_address": str(trade.get("raw_address") or addr),
                    "symbol": sym,
                    "entry_mcap": round(base_mc, 1),
                    "peak_mcap": round(peak_mc, 1),
                    "last_mcap": round(last_mc, 1),
                    "last_liq": round(last_liq, 1),
                    "peak_mult": pmult,
                    "buyers": buyers_all,
                    "alerted": True,
                    "alert_ts": int(alert_ts),
                    "alpha_score": int(trade.get("alpha_score") or 0),
                    "is_rug": self._is_rug_or_dump(base_mc, peak_mc, last_mc, last_liq, checked=checked),
                    "closed_at": int(now_ts),
                }
            )

        raw_all_items = list(items_by_key.values())
        sol_items = [x for x in raw_all_items if str(x.get("chain_id") or "").lower() == "solana"]
        multi_ext_items = [
            x
            for x in raw_all_items
            if str(x.get("chain_id") or "").lower() in _EVM_CHAINS
        ]
        # Active chains only (Elysium permanently retired in v8)
        active_items = sol_items + multi_ext_items

        def _summarize_bucket(items: list[dict[str, Any]], top_n: int = 20) -> dict[str, Any]:
            top_r = sorted(items, key=lambda x: float(x.get("peak_mult") or 0.0), reverse=True)[:top_n]
            rugs_c = sum(1 for x in items if x.get("is_rug"))
            green_c = sum(
                1 for x in items if (not x.get("is_rug")) and float(x.get("peak_mult") or 0.0) >= 1.30
            )
            avg_p = (
                sum(float(x.get("peak_mult") or 0.0) for x in items) / len(items)
                if items
                else 0.0
            )
            return {
                "total_tokens": len(items),
                "green_count": green_c,
                "rugs": rugs_c,
                "avg_peak_mult": round(avg_p, 2),
                "top_runners": top_r,
            }

        combined = _summarize_bucket(active_items, top_n=20)
        elys_sum = _summarize_bucket([], top_n=0)
        sol_sum = _summarize_bucket(sol_items, top_n=12)
        evm_ext_sum = _summarize_bucket(multi_ext_items, top_n=12)
        evm_all_sum = evm_ext_sum

        top_runners = combined["top_runners"]
        rugs_cnt = combined["rugs"]
        green_cnt = combined["green_count"]
        avg_peak = combined["avg_peak_mult"]

        sol_top_snipers, sol_auto_muted = self.get_leaderboard(min_calls=5, chain_id="solana")
        multi_top_snipers, multi_auto_muted = self.get_multichain_leaderboard(min_calls=5)

        fomo_flow_24h = 0.0
        whales_24h: set[str] = set()
        for tr in self.active_trades.values():
            ch_t = str(tr.get("chain_id") or "").lower()
            if ch_t not in ("solana", *_EVM_CHAINS):
                continue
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
            ch_i = str(item.get("chain_id") or "").lower()
            if ch_i not in ("solana", *_EVM_CHAINS):
                continue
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

        top_snipers = (sol_top_snipers + multi_top_snipers)[:5]
        auto_muted = (sol_auto_muted + multi_auto_muted)[:3]

        scored_items = [x for x in raw_all_items if int(x.get("alpha_score") or 0) > 0]
        hi_items = [x for x in scored_items if int(x.get("alpha_score") or 0) >= 78]
        lo_items = [x for x in scored_items if int(x.get("alpha_score") or 0) < 78]
        score_calibration = {
            "hi_n": len(hi_items),
            "hi_w2": sum(
                1 for x in hi_items if (not x.get("is_rug")) and float(x.get("peak_mult") or 0.0) >= 2.0
            ),
            "lo_n": len(lo_items),
            "lo_w2": sum(
                1 for x in lo_items if (not x.get("is_rug")) and float(x.get("peak_mult") or 0.0) >= 2.0
            ),
        }

        return {
            "total_tokens": combined["total_tokens"],
            "green_count": green_cnt,
            "rugs": rugs_cnt,
            "avg_peak_mult": avg_peak,
            "best_runner": top_runners[0] if top_runners else None,
            "top_runners": top_runners,
            "top_snipers": top_snipers[:5],
            "auto_muted": auto_muted[:3],
            "fomo_flow_24h": round(fomo_flow_24h, 1),
            "active_whales_24h": len(whales_24h),
            "active_tracking": active_tracking_cnt,
            "score_calibration": score_calibration,
            "elysium": elys_sum,
            "multichain_ext": evm_ext_sum,
            "solana": {
                **sol_sum,
                "top_snipers": sol_top_snipers[:3],
                "auto_muted": sol_auto_muted[:2],
            },
            "multichain": {
                **evm_all_sum,
                "top_snipers": multi_top_snipers[:5],
                "auto_muted": multi_auto_muted[:3],
            },
        }
