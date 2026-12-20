from __future__ import annotations

import asyncio
import csv
import html
import io
import logging
import statistics
import time
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

import httpx

from chart_renderer import (
    _fmt_compact_usd,
    render_callout_quote_card,
    render_live_traders_table,
)

logger = logging.getLogger("dexscreener-bot")

CALLOUTS_TOPIC_SLOT = "callouts"
CALLOUTS_TOPIC_TITLE = "📣 CALLOUTS"

CHAIN_BADGES: dict[str, str] = {
    "elysium": "ELY",
    "solana": "SOL",
    "base": "BASE",
    "ethereum": "ETH",
    "bsc": "BSC",
}

GMGN_CHAIN_SLUGS: dict[str, str] = {
    "elysium": "hyperevm",
    "solana": "sol",
    "base": "base",
    "ethereum": "eth",
    "bsc": "bsc",
}

DEX_EXPLORER_TX: dict[str, str] = {
    "elysium": "https://elysium.kinetiq.xyz/tx/{tx}",
    "solana": "https://solscan.io/tx/{tx}",
    "base": "https://basescan.org/tx/{tx}",
    "ethereum": "https://etherscan.io/tx/{tx}",
    "bsc": "https://bscscan.com/tx/{tx}",
}

SEED_PINNED_VIPS_FALLBACK: tuple[str, ...] = (
    "unipcs",
    "shibzero",
    "thepumponomics",
    "marvolo_hl",
    "caprix",
    "dumbcrayoneater",
    "brrrgrrrz",
    "natan_benish",
    "thedazzlenovak",
    "surveillor",
)


def _norm_handle(h: Any) -> str:
    return str(h or "").strip().lstrip("@").lower()


def _norm_ca(ca: Any) -> str:
    s = str(ca or "").strip()
    return s.lower() if s.startswith(("0x", "0X")) else s


def _fmt_usd(val: float) -> str:
    return _fmt_compact_usd(float(val or 0.0))


def _chain_short_url_tx(chain: str, tx_hash: str, ca: str) -> str:
    ch = str(chain or "").lower()
    if tx_hash:
        tpl = DEX_EXPLORER_TX.get(ch)
        if tpl:
            return tpl.format(tx=tx_hash)
    if ch == "solana":
        return f"https://solscan.io/token/{ca}"
    if ch == "base":
        return f"https://basescan.org/token/{ca}"
    if ch == "ethereum":
        return f"https://etherscan.io/token/{ca}"
    if ch == "bsc":
        return f"https://bscscan.com/token/{ca}"
    return f"https://elysium.kinetiq.xyz/token/{ca}"


def _gmgn_url(chain: str, ca: str) -> str:
    slug = GMGN_CHAIN_SLUGS.get(str(chain or "").lower(), "sol")
    return f"https://gmgn.ai/{slug}/token/{ca}"


def _dex_url(chain: str, ca: str) -> str:
    ch = str(chain or "").lower()
    return f"https://dexscreener.com/{ch}/{ca}"


def _profile_url(handle: str, fomo_dir: Any = None, wallet: str = "", chain: str = "") -> str:
    h = str(handle or "").strip().lstrip("@")
    if h and fomo_dir is not None:
        prof = getattr(fomo_dir, "by_handle", {}).get(h.lower())
        if isinstance(prof, dict) and prof.get("userId"):
            return f"https://fomo.family/profile/{h}"
        if prof:
            return f"https://x.com/{h}"
    if chain == "solana" and wallet and not wallet.startswith("0x"):
        return f"https://pump.fun/profile/{wallet}"
    if h and not h.startswith(("0x", "SOL:")):
        return f"https://x.com/{h}"
    return f"https://solscan.io/account/{wallet}" if (chain == "solana" and wallet) else f"https://gmgn.ai/"


def _is_pump_token(ca: str, pair: dict[str, Any] | None = None, is_migration: bool = False) -> bool:
    if is_migration:
        return True
    s = str(ca or "").strip()
    if s.endswith("pump"):
        return True
    if isinstance(pair, dict):
        dex_id = str(pair.get("dexId") or "").lower()
        if "pump" in dex_id:
            return True
    return False


class PumpOfficialProvider:
    """
    Адаптер для нативных коллаутов pump.fun:
    - Если задан PUMP_API_KEY (pf_live_...), обращается к официальному https://api.pump.fun/v1.
    - При отсутствии ключа ($0 режим) выполняет максимум 1 аккуратную read-only проверку
      публичных метаданных в 24ч (без обхода авторизации и антибот-защит).
      При 401/403/429/ошибке отключает пробы на 24ч и работает чисто на $0 ончейн-стеке.
    """

    OFFICIAL_BASE = "https://api.pump.fun/v1"
    PUBLIC_COIN_URL = "https://frontend-api-v3.pump.fun/coins/{mint}"

    def __init__(self, api_key: str = "") -> None:
        self.api_key = str(api_key or "").strip()
        self.public_probe_blocked_until: float = 0.0
        self.last_public_probe_ts: float = 0.0

    @property
    def has_official_key(self) -> bool:
        return bool(self.api_key)

    async def probe_public_coin(self, client: httpx.AsyncClient, mint: str) -> dict[str, Any] | None:
        clean_m = str(mint or "").strip()
        if not clean_m or clean_m.startswith("0x"):
            return None
        now = time.time()
        if self.has_official_key:
            try:
                r = await client.get(
                    f"{self.OFFICIAL_BASE}/coins/{clean_m}",
                    headers={"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"},
                    timeout=5.0,
                )
                if r.status_code == 200:
                    data = r.json()
                    return data if isinstance(data, dict) else None
            except Exception as exc:
                logger.debug("PumpOfficialProvider official error: %s", exc)
            return None

        # Polite single read-only check per 24h on public endpoint (no bypass)
        if now < self.public_probe_blocked_until:
            return None
        if self.last_public_probe_ts > 0.0 and (now - self.last_public_probe_ts) < 86400.0:
            return None
        self.last_public_probe_ts = now
        try:
            r = await client.get(
                self.PUBLIC_COIN_URL.format(mint=clean_m),
                headers={"Accept": "application/json", "User-Agent": "hex-oracle-bot/1.0"},
                timeout=5.0,
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("mint"):
                    return data
            self.public_probe_blocked_until = now + 86400.0
            logger.info("Pump.fun public read-only probe HTTP %d — working on $0 on-chain stack for 24h", r.status_code)
        except Exception:
            self.public_probe_blocked_until = now + 86400.0
        return None

    @staticmethod
    def build_onchain_auto_thesis(
        *,
        symbol: str,
        chain: str,
        buy_usd: float,
        liq_usd: float,
        mcap_usd: float,
        co_buyers_cnt: int = 1,
        is_pump: bool = False,
        is_migration: bool = False,
        avg_mult: float = 0.0,
        calls_count: int = 0,
        is_pinned_vip: bool = False,
        dev_tag: str = "",
    ) -> str:
        """Генерирует резкий 1–2 строчный ончейн Авто-Тезис, когда у входа нет ручного текста."""
        parts: list[str] = []
        lp_pct = (buy_usd / liq_usd * 100.0) if (liq_usd > 0.0 and buy_usd > 0.0) else 0.0
        src = "после миграции pump.fun" if is_migration else ("на pump.fun" if is_pump else f"в сети {CHAIN_BADGES.get(chain, chain.upper())}")
        if is_pinned_vip:
            head = f"VIP зашёл на {_fmt_usd(buy_usd)} {src}"
        elif co_buyers_cnt >= 2:
            head = f"Консенсус {co_buyers_cnt} трейдеров {src}"
        else:
            head = f"Крупный вход {_fmt_usd(buy_usd)} {src}"
        if lp_pct >= 0.8:
            head += f" ({lp_pct:.1f}% от LP)"
        parts.append(head + ".")

        tail: list[str] = []
        if mcap_usd > 0.0:
            tail.append(f"MC {_fmt_usd(mcap_usd)}")
        if calls_count >= 8 and avg_mult > 0.0:
            tail.append(f"история avg ×{avg_mult:.1f}")
        if dev_tag:
            tail.append(dev_tag)
        if tail:
            parts.append(" · ".join(tail) + ".")
        return " ".join(parts)


class PrivateInsiderHunter:
    """
    Приватный 100% автономный охотник на инсайдеров и альт-кошельки @unipcs/топ-10:
    - Хранится ТОЛЬКО в приватном Cloudflare D1 kv_state (НИКАКИХ записей в публичный репо!).
    - Co-buy граф (±10 мин от покупок PINNED VIP).
    - Точечный funder trace (макс 5/час) только для горячих кандидатов (2+ co-buy или 2+ ранние ракеты).
    - Авто-промоушен в alpha_hunter shadow tracking и авто-прунинг флипперов.
    - DM владельцу только на подтверждённый альт / авто-промоушен монстра + тихий недельный CSV в памяти.
    """

    CO_BUY_WINDOW_SEC = 600.0
    MAX_TRACES_PER_HOUR = 5
    WEEKLY_CSV_INTERVAL_SEC = 7 * 86400.0

    def __init__(self) -> None:
        # wallet_key -> record dict
        self.insiders: dict[str, dict[str, Any]] = {}
        # "wallet:vip" -> { pair_key, wallet, vip_handle, chain, tokens, hits, last_seen }
        self.co_buy_graph: dict[str, dict[str, Any]] = {}
        # (chain, ca_low) -> list of (ts, vip_handle, vip_wallet)
        self._recent_vip_buys: dict[tuple[str, str], list[tuple[float, str, str]]] = {}
        # Rate limiting funder traces
        self._trace_timestamps: list[float] = []
        self._traced_wallets: set[str] = set()
        self.last_csv_sent_ts: float = 0.0
        self.dirty: bool = False

    def load_from_cloud_state(self, state: dict[str, Any]) -> None:
        if not isinstance(state, dict):
            return
        for r in state.get("private_insiders") or []:
            if not isinstance(r, dict) or not r.get("wallet"):
                continue
            w = _norm_ca(r["wallet"])
            self.insiders[w] = dict(r)
            if r.get("funder"):
                self._traced_wallets.add(w)
        for g in state.get("co_buy_graph") or []:
            if not isinstance(g, dict) or not g.get("pair_key"):
                continue
            self.co_buy_graph[str(g["pair_key"])] = dict(g)
        self.last_csv_sent_ts = float(state.get("last_private_csv_ts") or 0.0)

    def _can_trace_now(self) -> bool:
        now = time.time()
        self._trace_timestamps = [t for t in self._trace_timestamps if (now - t) < 3600.0]
        return len(self._trace_timestamps) < self.MAX_TRACES_PER_HOUR

    def record_vip_buy(self, chain: str, ca: str, vip_handle: str, vip_wallet: str = "", ts: float | None = None) -> None:
        now = float(ts or time.time())
        key = (str(chain or "").lower(), _norm_ca(ca).lower())
        lst = self._recent_vip_buys.setdefault(key, [])
        lst = [(t, h, w) for (t, h, w) in lst if (now - t) <= self.CO_BUY_WINDOW_SEC * 2]
        lst.append((now, _norm_handle(vip_handle), str(vip_wallet or "").strip()))
        self._recent_vip_buys[key] = lst[-10:]
        if len(self._recent_vip_buys) > 400:
            oldest_k = next(iter(self._recent_vip_buys))
            self._recent_vip_buys.pop(oldest_k, None)

    def observe_wallet_buy(
        self,
        *,
        chain: str,
        ca: str,
        wallet: str,
        handle: str = "",
        source: str = "fomo_ws",
        mcap_usd: float = 0.0,
        pinned_vips: set[str] | None = None,
        vip_wallets: set[str] | None = None,
        ts: float | None = None,
    ) -> dict[str, Any] | None:
        """
        Отмечает покупку не-VIP кошелька. Если в пределах ±10 мин по этому токену заходил PINNED VIP —
        инкрементит приватный co_buy_graph. Возвращает запись кандидата при достижении порога трассировки.
        """
        w_raw = str(wallet or "").strip()
        if not w_raw:
            return None
        w_key = _norm_ca(w_raw)
        h_low = _norm_handle(handle)
        if pinned_vips and h_low and h_low in pinned_vips:
            return None
        if vip_wallets and w_key.lower() in vip_wallets:
            return None

        now = float(ts or time.time())
        ch = str(chain or "").lower()
        ca_low = _norm_ca(ca).lower()
        matches = self._recent_vip_buys.get((ch, ca_low)) or []
        hot_hits = [(t, vh, vw) for (t, vh, vw) in matches if abs(now - t) <= self.CO_BUY_WINDOW_SEC]
        if not hot_hits:
            return None

        rec = self.insiders.get(w_key)
        if rec is None:
            rec = {
                "wallet": w_key,
                "chain": ch,
                "label": handle or f"{w_raw[:6]}..{w_raw[-4:]}",
                "source": source,
                "co_buy_whales": [],
                "co_buy_hits": 0,
                "runner_wins": [],
                "funder": "",
                "matched_vip": "",
                "conviction_score": 0.0,
                "is_confirmed_alt": False,
                "status": "candidate",
                "notified_at": 0,
                "updated_at": int(now),
            }
            self.insiders[w_key] = rec

        whales_set = set(str(x).lower() for x in (rec.get("co_buy_whales") or []))
        updated_graph = False
        for _, vh, _ in hot_hits:
            if not vh:
                continue
            pair_key = f"{w_key.lower()}:{vh}"
            g = self.co_buy_graph.get(pair_key)
            if g is None:
                g = {
                    "pair_key": pair_key,
                    "wallet": w_key,
                    "vip_handle": vh,
                    "chain": ch,
                    "tokens": [],
                    "hits": 0,
                    "last_seen": int(now),
                }
                self.co_buy_graph[pair_key] = g
            toks = list(g.get("tokens") or [])
            if ca_low not in toks:
                toks.append(ca_low)
                g["tokens"] = toks[-20:]
                g["hits"] = len(g["tokens"])
                g["last_seen"] = int(now)
                updated_graph = True
                whales_set.add(vh)

        if updated_graph:
            rec["co_buy_whales"] = sorted(whales_set)
            rec["co_buy_hits"] = sum(
                int(gv.get("hits") or 0)
                for pk, gv in self.co_buy_graph.items()
                if pk.startswith(f"{w_key.lower()}:")
            )
            rec["conviction_score"] = round(
                float(rec.get("conviction_score") or 0.0) + (2.0 if (0.0 < mcap_usd < 100_000.0) else 1.0),
                2,
            )
            rec["updated_at"] = int(now)
            self.dirty = True
            return rec
        return None

    def observe_runner_win(
        self,
        *,
        chain: str,
        ca: str,
        symbol: str,
        wallet: str,
        entry_mcap: float,
        peak_mult: float,
        source: str = "alpha_hunter",
        label: str = "",
    ) -> dict[str, Any] | None:
        w_raw = str(wallet or "").strip()
        if not w_raw or peak_mult < 3.0:
            return None
        w_key = _norm_ca(w_raw)
        now = int(time.time())
        rec = self.insiders.get(w_key)
        if rec is None:
            rec = {
                "wallet": w_key,
                "chain": str(chain or "").lower(),
                "label": label or f"{w_raw[:6]}..{w_raw[-4:]}",
                "source": source,
                "co_buy_whales": [],
                "co_buy_hits": 0,
                "runner_wins": [],
                "funder": "",
                "matched_vip": "",
                "conviction_score": 0.0,
                "is_confirmed_alt": False,
                "status": "candidate",
                "notified_at": 0,
                "updated_at": now,
            }
            self.insiders[w_key] = rec
        wins = [w for w in (rec.get("runner_wins") or []) if isinstance(w, dict)]
        ca_low = _norm_ca(ca).lower()
        if any(_norm_ca(w.get("ca") or "").lower() == ca_low for w in wins):
            return None
        is_early_10x = (0.0 < entry_mcap < 100_000.0) and (peak_mult >= 10.0)
        wins.append(
            {
                "ca": _norm_ca(ca),
                "symbol": str(symbol or "TOKEN")[:16],
                "entry_mcap": round(float(entry_mcap or 0.0), 1),
                "mult": round(float(peak_mult or 0.0), 2),
                "ts": now,
            }
        )
        rec["runner_wins"] = wins[-12:]
        rec["conviction_score"] = round(
            float(rec.get("conviction_score") or 0.0) + (5.0 if is_early_10x else (3.0 if peak_mult >= 5.0 else 1.5)),
            2,
        )
        rec["updated_at"] = now
        self.dirty = True
        return rec

    def prune_wallet(self, wallet: str, reason: str = "flipper") -> bool:
        w_key = _norm_ca(wallet)
        rec = self.insiders.get(w_key)
        if not rec or rec.get("status") == "pruned":
            return False
        rec["status"] = "pruned"
        rec["label"] = f"{rec.get('label') or ''} [{reason}]".strip()[:40]
        rec["updated_at"] = int(time.time())
        self.dirty = True
        return True

    async def maybe_trace_and_promote(
        self,
        client: httpx.AsyncClient,
        *,
        wallet: str,
        helius_api_key: str,
        alpha_hunter: Any,
        vip_wallet_to_handle: dict[str, str],
        on_owner_notify: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
    ) -> str:
        """
        Если кандидат набрал >= 2 co-buy совпадений или >= 2 ранние ракеты:
        - делает 1 точечную проверку funder (макс 5/час);
        - при совпадении funder с топ-10 помечает is_confirmed_alt=True;
        - автоматически промоутит в alpha_hunter shadow tracking;
        - уведомляет строго владельца в DM 1 раз (notified_at == 0).
        """
        w_key = _norm_ca(wallet)
        rec = self.insiders.get(w_key)
        if not rec or rec.get("status") == "pruned":
            return ""
        co_hits = int(rec.get("co_buy_hits") or 0)
        wins = rec.get("runner_wins") or []
        early_big = [w for w in wins if isinstance(w, dict) and float(w.get("mult") or 0.0) >= 10.0 and float(w.get("entry_mcap") or 0.0) < 100_000.0]
        if co_hits < 2 and len(wins) < 2:
            return ""

        chain = str(rec.get("chain") or "solana").lower()
        newly_confirmed = False
        if w_key not in self._traced_wallets and self._can_trace_now():
            self._traced_wallets.add(w_key)
            self._trace_timestamps.append(time.time())
            funder = ""
            if chain == "solana" and helius_api_key:
                try:
                    from solana_explorer import get_solana_first_funder

                    funder = await get_solana_first_funder(client, w_key, helius_api_key)
                except Exception:
                    funder = ""
            elif chain == "elysium" and alpha_hunter is not None:
                try:
                    funder = await alpha_hunter.get_elysium_first_funder(client, w_key)
                except Exception:
                    funder = ""
            if funder:
                rec["funder"] = funder
                f_low = funder.lower()
                matched_vip = vip_wallet_to_handle.get(f_low, "")
                if matched_vip:
                    rec["matched_vip"] = matched_vip
                    rec["is_confirmed_alt"] = True
                    rec["conviction_score"] = round(float(rec.get("conviction_score") or 0.0) + 10.0, 2)
                    newly_confirmed = True
                self.dirty = True

        # Auto-promote confirmed alt or conviction monster (>= 2 early 10x+ OR >= 3 wins OR co_hits >= 3)
        should_promote = bool(rec.get("is_confirmed_alt")) or len(early_big) >= 2 or len(wins) >= 3 or co_hits >= 3
        newly_promoted = False
        if should_promote and rec.get("status") != "promoted":
            rec["status"] = "promoted"
            rec["updated_at"] = int(time.time())
            self.dirty = True
            newly_promoted = True
            if alpha_hunter is not None and hasattr(alpha_hunter, "promote_private_shadow_wallet"):
                alpha_hunter.promote_private_shadow_wallet(chain, w_key, wins, label="conv_auto")

        if (newly_confirmed or newly_promoted) and int(rec.get("notified_at") or 0) == 0 and on_owner_notify is not None:
            rec["notified_at"] = int(time.time())
            self.dirty = True
            await on_owner_notify(dict(rec))
            return "notified"
        return "promoted" if newly_promoted else ("confirmed" if newly_confirmed else "")

    def build_private_csv_bytes(self) -> bytes:
        """Собирает CSV строго в памяти (io.StringIO) — НИКОГДА не пишет файл на диск."""
        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "wallet",
                "chain",
                "status",
                "conviction_score",
                "is_confirmed_alt",
                "matched_vip",
                "funder",
                "co_buy_hits",
                "co_buy_whales",
                "runner_wins_count",
                "source",
                "updated_utc",
            ]
        )
        ordered = sorted(
            self.insiders.values(),
            key=lambda r: (
                1 if r.get("is_confirmed_alt") else 0,
                1 if r.get("status") == "promoted" else 0,
                float(r.get("conviction_score") or 0.0),
                int(r.get("co_buy_hits") or 0),
            ),
            reverse=True,
        )
        for r in ordered:
            ts = int(r.get("updated_at") or 0)
            utc_s = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M") if ts > 0 else ""
            writer.writerow(
                [
                    r.get("wallet", ""),
                    r.get("chain", ""),
                    r.get("status", "candidate"),
                    f"{float(r.get('conviction_score') or 0.0):.2f}",
                    "YES" if r.get("is_confirmed_alt") else "NO",
                    r.get("matched_vip", ""),
                    r.get("funder", ""),
                    int(r.get("co_buy_hits") or 0),
                    "|".join(r.get("co_buy_whales") or []),
                    len(r.get("runner_wins") or []),
                    r.get("source", ""),
                    utc_s,
                ]
            )
        return ("\ufeff" + buf.getvalue()).encode("utf-8")

    def export_sync_payload(self) -> dict[str, Any]:
        return {
            "private_insiders": sorted(
                self.insiders.values(),
                key=lambda r: int(r.get("updated_at") or 0),
                reverse=True,
            )[:300],
            "co_buy_graph": sorted(
                self.co_buy_graph.values(),
                key=lambda g: (int(g.get("hits") or 0), int(g.get("last_seen") or 0)),
                reverse=True,
            )[:300],
            "last_private_csv_ts": self.last_csv_sent_ts,
        }


class CalloutsEngine:
    """
    Мультичейн-движок коллаутов (Elysium, Solana/pump.fun, Base, ETH, BSC) внутри HEX // 00:
    - Инсайдерский скоринг: PINNED VIP соло на любой сети, любой не-замученный тезис,
      консенсус 2+ трейдеров за 60 мин, или аномальный вход >= 1% LP & >= $1,500.
    - Гибридный визуал: Obsidian PNG-цитата (render_callout_quote_card) при наличии тезиса / авто-тезиса,
      свечной график для чистого консенсуса без текста.
    - Авто-репутация (Alpha Score) + детектор флипперов "Слово vs Дело" (sell >= 60% < 30m -> -2 rep + sound ON expose).
    - Закреплённая живая PNG-таблица LIVE TRADERS (обновление раз в 6ч + по кнопке).
    - Приватный PrivateInsiderHunter (строго D1 + DM владельцу).
    """

    CONSENSUS_WINDOW_SEC = 3600.0
    FLIPPER_WINDOW_SEC = 1800.0  # 30 мин
    FLIPPER_SELL_RATIO = 0.60
    BOARD_REFRESH_SEC = 6 * 3600.0
    PRIVATE_SYNC_SEC = 300.0  # 5 мин (только если dirty)

    def __init__(self, pump_api_key: str = "") -> None:
        self.pump = PumpOfficialProvider(pump_api_key)
        self.insider_hunter = PrivateInsiderHunter()

        self.pinned_vips: set[str] = set()
        self.rep_summary: dict[str, dict[str, Any]] = {}
        self._hold_samples: dict[str, list[float]] = {}

        # (chain, ca_low) -> active callout state
        self.active_callouts: dict[tuple[str, str], dict[str, Any]] = {}
        # (chain, ca_low) -> { handle_low: { handle, buy_usd, ts, mcap, had_thesis, wallet } }
        self.recent_buys: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
        # Deduplication of exposed flippers: (chain, ca_low, handle_low)
        self._exposed_flippers: set[tuple[str, str, str]] = set()
        # Dedup of reconciled outcome keys
        self._reconciled_outcomes: set[str] = set()

        self._last_board_mono: float = 0.0
        self._last_private_sync_mono: float = 0.0
        self._dirty_rep: bool = False
        self._board_tabs_cache: dict[str, str] = {}
        self._dossiers_cache: dict[str, str] = {}

    def seed_pinned_vips(self, fomo_dir: Any = None, cloud_pinned: list[str] | None = None) -> None:
        if cloud_pinned is not None and len(cloud_pinned) > 0:
            self.pinned_vips = {_norm_handle(h) for h in cloud_pinned if _norm_handle(h)}
            return
        seeded: set[str] = set()
        if fomo_dir is not None and getattr(fomo_dir, "by_handle", None):
            ranked = sorted(
                [
                    (h, p)
                    for h, p in fomo_dir.by_handle.items()
                    if isinstance(p, dict) and p.get("pnl_7d") is not None
                ],
                key=lambda kv: float(kv[1].get("pnl_7d") or 0.0),
                reverse=True,
            )
            for h, _ in ranked[:10]:
                seeded.add(_norm_handle(h))
        seeded.add("unipcs")
        if not seeded:
            seeded.update(SEED_PINNED_VIPS_FALLBACK)
        self.pinned_vips = seeded

    def toggle_pinned_vip(self, handle: str) -> bool:
        h = _norm_handle(handle)
        if not h:
            return False
        if h in self.pinned_vips:
            self.pinned_vips.discard(h)
            self._dirty_rep = True
            return False
        self.pinned_vips.add(h)
        self._dirty_rep = True
        return True

    def set_pinned_vips(self, handles: list[str]) -> None:
        self.pinned_vips = {_norm_handle(h) for h in handles if _norm_handle(h)}
        self._dirty_rep = True

    def _vip_wallet_to_handle(self, fomo_dir: Any) -> dict[str, str]:
        out: dict[str, str] = {}
        if fomo_dir is None or not getattr(fomo_dir, "by_handle", None):
            return out
        for h in self.pinned_vips:
            prof = fomo_dir.by_handle.get(h)
            if not isinstance(prof, dict):
                continue
            for k in ("solana", "evm"):
                w = str(prof.get(k) or "").strip().lower()
                if w:
                    out[w] = h
        return out

    def get_rep_info(self, handle: str) -> dict[str, Any]:
        h = _norm_handle(handle)
        rec = self.rep_summary.get(h)
        if not isinstance(rec, dict):
            return {"rep_sum": 0, "events_cnt": 0, "flipper_cnt": 0, "median_hold_min": 0.0}
        return rec

    def _record_rep_delta(self, handle: str, delta: int, reason: str, hold_min: float | None = None) -> None:
        h = _norm_handle(handle)
        if not h:
            return
        cur = self.rep_summary.setdefault(
            h,
            {"rep_sum": 0, "events_cnt": 0, "flipper_cnt": 0, "median_hold_min": 0.0},
        )
        cur["rep_sum"] = int(cur.get("rep_sum") or 0) + int(delta)
        cur["events_cnt"] = int(cur.get("events_cnt") or 0) + 1
        if reason == "thesis_flipper":
            cur["flipper_cnt"] = int(cur.get("flipper_cnt") or 0) + 1
        if hold_min is not None and hold_min > 0.0:
            samples = self._hold_samples.setdefault(h, [])
            samples.append(float(hold_min))
            if len(samples) > 30:
                del samples[:-30]
            cur["median_hold_min"] = round(float(statistics.median(samples)), 1)
        self._dirty_rep = True

    def is_auto_kicked(self, handle: str) -> bool:
        h = _norm_handle(handle)
        if h in self.pinned_vips:
            return False
        info = self.get_rep_info(h)
        return int(info.get("rep_sum") or 0) <= -4 or int(info.get("flipper_cnt") or 0) >= 3

    async def ensure_topic(self, client: httpx.AsyncClient, cfg: Any, group_ui: Any) -> int | None:
        if not group_ui or not getattr(group_ui, "group_chat_id", ""):
            return None
        topics = getattr(group_ui, "topics", None) or {}
        existing = int(topics.get(CALLOUTS_TOPIC_SLOT) or 0)
        if existing > 0:
            return existing
        tid = await group_ui.ensure_topic(client, cfg.telegram_bot_token, CALLOUTS_TOPIC_SLOT, CALLOUTS_TOPIC_TITLE)
        if tid:
            try:
                await group_ui.sync_to_github(client)
            except Exception as exc:
                logger.debug("sync_to_github after callouts topic error: %s", exc)
            logger.info("📣 Создан топик %s (thread_id=%d)", CALLOUTS_TOPIC_TITLE, tid)
            return int(tid)
        fallback = int(topics.get("combo") or 0)
        logger.warning("Не удалось создать топик CALLOUTS — fallback на combo (%d)", fallback)
        return fallback or None

    async def bootstrap_from_cloud(self, client: httpx.AsyncClient, cloud_bridge: Any, fomo_dir: Any) -> None:
        cloud_pinned: list[str] | None = None
        if cloud_bridge is not None and cloud_bridge.is_enabled:
            state = await cloud_bridge.pull_private_state(client)
            if isinstance(state, dict) and state.get("ok"):
                self.insider_hunter.load_from_cloud_state(state)
                if isinstance(state.get("pinned_vips"), list):
                    cloud_pinned = state["pinned_vips"]
                rep_s = state.get("trader_rep_summary")
                if isinstance(rep_s, dict):
                    for k, v in rep_s.items():
                        if isinstance(v, dict):
                            self.rep_summary[_norm_handle(k)] = dict(v)
                logger.info(
                    "🕵️ Загружен приватный D1-стейт: %d insiders, %d co-buy links, %d rep records",
                    len(self.insider_hunter.insiders),
                    len(self.insider_hunter.co_buy_graph),
                    len(self.rep_summary),
                )
        self.seed_pinned_vips(fomo_dir=fomo_dir, cloud_pinned=cloud_pinned)

    def _target_thread_id(self, group_ui: Any) -> int | None:
        if not group_ui:
            return None
        topics = getattr(group_ui, "topics", None) or {}
        tid = int(topics.get(CALLOUTS_TOPIC_SLOT) or topics.get("combo") or 0)
        return tid or None

    def _build_callout_markup(self, chain: str, ca: str, handle: str, cur_mcap: float, entry_mcap: float, tx_hash: str = "") -> dict[str, Any]:
        """Строго 2 чистых ряда кнопок: GMGN всегда #1, БЕЗ CSV-кнопки в группе."""
        ca_norm = _norm_ca(ca)
        mc_lbl = _fmt_usd(cur_mcap or entry_mcap) if (cur_mcap or entry_mcap) > 0 else "MC"
        mc_btn: dict[str, Any] = {"text": mc_lbl, "callback_data": f"ref:{ca_norm}"}
        if entry_mcap > 0 and cur_mcap > 0:
            ratio = cur_mcap / entry_mcap
            if ratio >= 1.2:
                mc_btn["text"] = f"{mc_lbl} ×{ratio:.1f}"
                mc_btn["style"] = "success"
            elif ratio <= 0.9:
                mc_btn["text"] = f"{mc_lbl} {int(round((ratio - 1.0) * 100))}%"
                mc_btn["style"] = "danger"
        row1 = [
            {"text": "GMGN", "url": _gmgn_url(chain, ca_norm)},
            {"text": "FOMO", "url": f"https://fomo.family/token/{ca_norm}"},
            {"text": "Dex", "url": _dex_url(chain, ca_norm)},
            {"text": "Tx", "url": _chain_short_url_tx(chain, tx_hash, ca_norm)},
        ]
        row2 = [
            mc_btn,
            {"text": "Досье", "callback_data": f"dos:{_norm_handle(handle)}"},
        ]
        return {"inline_keyboard": [row1, row2]}

    def build_dossier_html(self, handle: str, trader_stats: Any = None, chain: str = "elysium") -> str:
        h = _norm_handle(handle)
        info = self.get_rep_info(h)
        rep_v = int(info.get("rep_sum") or 0)
        flips = int(info.get("flipper_cnt") or 0)
        hold_m = float(info.get("median_hold_min") or 0.0)
        calls, wins, avg_m = 0, 0, 0.0
        if trader_stats is not None:
            for ch_map in (
                getattr(trader_stats, "traders", {}),
                getattr(trader_stats, "sol_traders", {}),
                *((getattr(trader_stats, "evm_chain_traders", {}) or {}).values()),
            ):
                rec = ch_map.get(h) if isinstance(ch_map, dict) else None
                if isinstance(rec, dict):
                    calls += int(rec.get("calls") or 0)
                    wins += int(rec.get("wins_2x") or 0)
                    am = float(rec.get("avg_mult") or 0.0)
                    if am > avg_m:
                        avg_m = am
        status_s = "⚠️ ФЛИППЕР" if flips > 0 else ("★ PINNED VIP" if h in self.pinned_vips else "● OK")
        hold_s = f"{hold_m / 60.0:.1f}ч" if hold_m >= 60.0 else (f"{int(round(hold_m))}м" if hold_m >= 1.0 else "—")
        avg_s = f"avg ×{avg_m:.1f}" if (calls >= 8 and avg_m > 0.0) else f"коллов: {calls}"
        return (
            f"<blockquote><b>@{html.escape(h)}</b> · {status_s}\n"
            f"Alpha Rep: <b>{rep_v:+d}</b> · Флипов: <b>{flips}</b> · Холд: <b>{hold_s}</b>\n"
            f"Статистика: {avg_s}</blockquote>"
        )

    def evaluate_trigger(
        self,
        *,
        chain: str,
        ca: str,
        handle: str,
        alert_type: str,
        usd_val: float,
        liq_usd: float,
        is_muted: bool,
        thesis_text: str = "",
    ) -> tuple[bool, bool, str, int]:
        """
        Инсайдерский скоринг: возвращает (should_fire, sound_on, trigger_reason, co_buyers_count).
        """
        h_low = _norm_handle(handle)
        if not h_low or is_muted or self.is_auto_kicked(h_low):
            return (False, False, "", 0)
        is_vip = h_low in self.pinned_vips
        key = (str(chain or "").lower(), _norm_ca(ca).lower())
        buyers = self.recent_buys.get(key) or {}
        now = time.time()
        fresh_buyers = {k: v for k, v in buyers.items() if (now - float(v.get("ts") or 0.0)) <= self.CONSENSUS_WINDOW_SEC}
        co_cnt = len(fresh_buyers)

        if alert_type == "thesis" and thesis_text.strip():
            return (True, is_vip, "vip_thesis" if is_vip else "thesis", max(1, co_cnt))
        if alert_type == "buy":
            if is_vip:
                return (True, True, "pinned_vip_solo", max(1, co_cnt))
            if co_cnt >= 2:
                return (True, True, "consensus", co_cnt)
            if liq_usd > 0.0 and usd_val >= 1500.0 and (usd_val / liq_usd) >= 0.01:
                return (True, False, "lp_impact", max(1, co_cnt))
        return (False, False, "", co_cnt)

    def check_flipper_on_sell(
        self,
        *,
        chain: str,
        ca: str,
        handle: str,
        sell_usd: float,
        cur_mcap: float = 0.0,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        """
        Детектор "Слово vs Дело": если трейдер написал тезис/коллаут и продал >= 60% позиции
        быстрее 30 минут -> штраф -2 rep, +1 flipper_cnt и словарь для sound-ON реплая-разоблачения.
        """
        now = float(now_ts or time.time())
        ch = str(chain or "").lower()
        ca_key = _norm_ca(ca).lower()
        h_low = _norm_handle(handle)
        exp_key = (ch, ca_key, h_low)
        if exp_key in self._exposed_flippers:
            return None
        b_map = self.recent_buys.get((ch, ca_key)) or {}
        entry = b_map.get(h_low)
        if not entry or not entry.get("had_thesis"):
            return None
        entry_ts = float(entry.get("ts") or 0.0)
        elapsed_s = now - entry_ts
        if elapsed_s < 0.0 or elapsed_s > self.FLIPPER_WINDOW_SEC:
            return None
        entry_usd = float(entry.get("buy_usd") or 0.0)
        if entry_usd <= 0.0:
            ratio = 1.0 if sell_usd >= 200.0 else 0.0
        else:
            ratio = sell_usd / entry_usd
        if ratio < self.FLIPPER_SELL_RATIO:
            return None

        self._exposed_flippers.add(exp_key)
        hold_min = max(1.0, elapsed_s / 60.0)
        self._record_rep_delta(h_low, -2, "thesis_flipper", hold_min=hold_min)
        if entry.get("wallet"):
            self.insider_hunter.prune_wallet(str(entry["wallet"]), reason="flipper")

        entry_mc = float(entry.get("mcap") or 0.0)
        pnl_pct = ((cur_mcap - entry_mc) / entry_mc * 100.0) if (entry_mc > 0.0 and cur_mcap > 0.0) else 0.0
        active = self.active_callouts.get((ch, ca_key))
        return {
            "chain": ch,
            "ca": _norm_ca(ca),
            "handle": str(entry.get("handle") or handle),
            "sold_pct": min(100, int(round(ratio * 100.0))),
            "hold_min": int(round(hold_min)),
            "sell_usd": sell_usd,
            "entry_mcap": entry_mc,
            "cur_mcap": cur_mcap,
            "pnl_pct": pnl_pct,
            "card_msg_id": int((active or {}).get("msg_id") or 0),
            "symbol": str((active or {}).get("symbol") or "TOKEN"),
        }

    async def process_event(
        self,
        *,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        fomo_dir: Any,
        trader_stats: Any,
        alpha_hunter: Any,
        send_photo_fn: Callable[..., Awaitable[int | None]],
        send_text_fn: Callable[..., Awaitable[int | None]],
        chain: str,
        ca: str,
        symbol: str,
        handle: str,
        alert_type: str,
        usd_val: float = 0.0,
        mcap_val: float = 0.0,
        liq_usd: float = 0.0,
        thesis_text: str = "",
        wallet: str = "",
        tx_hash: str = "",
        pair: dict[str, Any] | None = None,
        is_migration: bool = False,
        is_muted: bool = False,
        sparkline_prices: list[float] | None = None,
        candlestick_png: bytes | None = None,
        dev_tag: str = "",
    ) -> dict[str, Any] | None:
        ch = str(chain or "elysium").lower()
        ca_norm = _norm_ca(ca)
        ca_key = ca_norm.lower()
        h_clean = str(handle or "").strip().lstrip("@")
        h_low = _norm_handle(h_clean)
        if not ca_norm or not h_low:
            return None

        now = time.time()
        pair_k = (ch, ca_key)

        # Feed PrivateInsiderHunter co-buy graph (zero disk writes)
        if alert_type == "buy":
            if h_low in self.pinned_vips:
                self.insider_hunter.record_vip_buy(ch, ca_norm, h_low, wallet, ts=now)
            elif wallet:
                cand = self.insider_hunter.observe_wallet_buy(
                    chain=ch,
                    ca=ca_norm,
                    wallet=wallet,
                    handle=h_clean,
                    source="pump_migration" if is_migration else "fomo_ws",
                    mcap_usd=mcap_val,
                    pinned_vips=self.pinned_vips,
                    vip_wallets=set(self._vip_wallet_to_handle(fomo_dir).keys()),
                    ts=now,
                )
                if cand is not None:
                    await self.insider_hunter.maybe_trace_and_promote(
                        client,
                        wallet=str(cand["wallet"]),
                        helius_api_key=getattr(cfg, "helius_api_key", ""),
                        alpha_hunter=alpha_hunter,
                        vip_wallet_to_handle=self._vip_wallet_to_handle(fomo_dir),
                        on_owner_notify=lambda rec: self._notify_owner_private_insider(client, cfg, rec),
                    )

        # Flipper check on sell
        if alert_type == "sell":
            expose = self.check_flipper_on_sell(
                chain=ch,
                ca=ca_norm,
                handle=h_clean,
                sell_usd=usd_val,
                cur_mcap=mcap_val,
                now_ts=now,
            )
            if expose and group_ui and getattr(group_ui, "group_chat_id", ""):
                tid = self._target_thread_id(group_ui)
                if tid:
                    pnl_s = f"{expose['pnl_pct']:+.0f}%" if expose["entry_mcap"] > 0 else "—"
                    mc_s = _fmt_usd(expose["cur_mcap"]) if expose["cur_mcap"] > 0 else "—"
                    txt = (
                        f"🚨 <b>ПЕРЕОБУЛСЯ · ${html.escape(expose['symbol'])}</b>\n"
                        f"<b>@{html.escape(expose['handle'])}</b> продал ~{expose['sold_pct']}% ({_fmt_usd(expose['sell_usd'])}) "
                        f"через <b>{expose['hold_min']}м</b> после тезиса · MC {mc_s} · PnL {pnl_s}\n"
                        f"<i>Alpha Rep −2 · метка ⚠️ ФЛИППЕР</i>"
                    )
                    await send_text_fn(
                        client,
                        cfg,
                        txt,
                        chat_id=group_ui.group_chat_id,
                        message_thread_id=tid,
                        reply_to_message_id=expose["card_msg_id"] or None,
                        disable_notification=False,
                    )
            return expose

        # Record buy/thesis activity
        b_map = self.recent_buys.setdefault(pair_k, {})
        prev_entry = b_map.get(h_low)
        is_dip_add = False
        active = self.active_callouts.get(pair_k)
        if active and mcap_val > 0.0:
            peak_mc = max(float(active.get("peak_mcap") or 0.0), float(active.get("entry_mcap") or 0.0))
            if peak_mc > 0.0 and mcap_val <= peak_mc * 0.75 and alert_type == "buy":
                is_dip_add = True
            if mcap_val > float(active.get("peak_mcap") or 0.0):
                active["peak_mcap"] = mcap_val
        b_map[h_low] = {
            "handle": h_clean,
            "buy_usd": max(usd_val, float((prev_entry or {}).get("buy_usd") or 0.0)),
            "ts": now,
            "mcap": mcap_val or float((prev_entry or {}).get("mcap") or 0.0),
            "had_thesis": bool(thesis_text.strip()) or bool((prev_entry or {}).get("had_thesis")),
            "wallet": wallet or str((prev_entry or {}).get("wallet") or ""),
        }
        if len(self.recent_buys) > 600:
            old_k = next(iter(self.recent_buys))
            self.recent_buys.pop(old_k, None)

        should_fire, sound_on, reason, co_cnt = self.evaluate_trigger(
            chain=ch,
            ca=ca_norm,
            handle=h_clean,
            alert_type=alert_type,
            usd_val=usd_val,
            liq_usd=liq_usd,
            is_muted=is_muted,
            thesis_text=thesis_text,
        )
        if not should_fire or not group_ui or not getattr(group_ui, "group_chat_id", ""):
            return None
        tid = self._target_thread_id(group_ui)
        if not tid:
            return None

        is_pump = _is_pump_token(ca_norm, pair=pair, is_migration=is_migration)
        src_badge = "FOMO + PUMP" if (is_pump and thesis_text) else ("PUMP" if is_pump else "FOMO")
        ch_badge = CHAIN_BADGES.get(ch, ch.upper())
        if is_pump and ch == "solana":
            ch_badge = "SOL · pump"

        # UPDATE reply if card already exists in CALLOUTS
        if active and int(active.get("msg_id") or 0) > 0:
            em = float(active.get("entry_mcap") or 0.0)
            now_mc = mcap_val if mcap_val > 0.0 else em
            pnl_s = f"{((now_mc - em) / em * 100.0):+.0f}%" if (em > 0.0 and now_mc > 0.0) else "—"
            if is_dip_add:
                tag_lbl = "💎 УБЕЖДЕНИЕ (ДОБОР НА ДИПЕ)"
            elif alert_type == "thesis" and thesis_text.strip():
                tag_lbl = "НОВЫЙ ТЕЗИС"
            elif h_low not in (active.get("buyers") or set()):
                active.setdefault("buyers", set()).add(h_low)
                tag_lbl = f"+1 кит ({len(active['buyers'])} всего)"
            else:
                tag_lbl = "ДОКУПИЛ"
            upd_lines = [
                f"<b>UPDATE · ${html.escape(symbol)}</b>  <i>{tag_lbl}</i>",
                f"👤 <b>@{html.escape(h_clean)}</b>" + (f" · <b>{_fmt_usd(usd_val)}</b>" if usd_val >= 100 else ""),
            ]
            if thesis_text.strip():
                qt = thesis_text.strip()
                if len(qt) > 280:
                    qt = qt[:280].rsplit(" ", 1)[0] + "…"
                upd_lines.append(f"<blockquote>{html.escape(qt)}</blockquote>")
            upd_lines.append(f"MCAP: <b>{_fmt_usd(now_mc)}</b> · от коллаута: <b>{pnl_s}</b>")
            await send_text_fn(
                client,
                cfg,
                "\n".join(upd_lines),
                chat_id=group_ui.group_chat_id,
                message_thread_id=tid,
                reply_to_message_id=int(active["msg_id"]),
                disable_notification=(not is_dip_add and reason != "consensus"),
            )
            return {"action": "update", "reason": reason}

        # First callout card for (chain, ca)
        if is_pump and not self.pump.has_official_key:
            await self.pump.probe_public_coin(client, ca_norm)

        rep_info = self.get_rep_info(h_clean)
        rep_v = int(rep_info.get("rep_sum") or 0)
        is_vip = h_low in self.pinned_vips
        is_flip = int(rep_info.get("flipper_cnt") or 0) > 0
        calls_c, avg_m = 0, 0.0
        if trader_stats is not None:
            mp = trader_stats._traders_map_for(ch) if hasattr(trader_stats, "_traders_map_for") else {}
            tr_r = mp.get(h_low) if isinstance(mp, dict) else None
            if isinstance(tr_r, dict):
                calls_c = int(tr_r.get("calls") or 0)
                avg_m = float(tr_r.get("avg_mult") or 0.0)

        use_quote_text = thesis_text.strip()
        if not use_quote_text and reason != "consensus":
            use_quote_text = self.pump.build_onchain_auto_thesis(
                symbol=symbol,
                chain=ch,
                buy_usd=usd_val,
                liq_usd=liq_usd,
                mcap_usd=mcap_val,
                co_buyers_cnt=co_cnt,
                is_pump=is_pump,
                is_migration=is_migration,
                avg_mult=avg_m,
                calls_count=calls_c,
                is_pinned_vip=is_vip,
                dev_tag=dev_tag,
            )

        photo_bytes: bytes | None
        if use_quote_text:
            photo_bytes = render_callout_quote_card(
                symbol=symbol,
                chain_label=ch_badge,
                source_label=src_badge,
                quote_text=use_quote_text,
                handle=h_clean,
                entry_mcap=mcap_val,
                cur_mcap=mcap_val,
                buy_usd=usd_val,
                rep_score=rep_v,
                avg_mult=avg_m,
                calls_count=calls_c,
                is_pinned_vip=is_vip,
                is_flipper=is_flip,
                sparkline_prices=sparkline_prices,
            )
        else:
            photo_bytes = candlestick_png or render_callout_quote_card(
                symbol=symbol,
                chain_label=ch_badge,
                source_label=src_badge,
                quote_text=f"Consensus entry: {co_cnt} tracked whales bought ${symbol}",
                handle=h_clean,
                entry_mcap=mcap_val,
                cur_mcap=mcap_val,
                buy_usd=usd_val,
                rep_score=rep_v,
                avg_mult=avg_m,
                calls_count=calls_c,
                is_pinned_vip=is_vip,
                is_flipper=is_flip,
                sparkline_prices=sparkline_prices,
            )

        prof_url = html.escape(_profile_url(h_clean, fomo_dir=fomo_dir, wallet=wallet, chain=ch), quote=True)
        rep_badge = "⚠️ ФЛИППЕР" if is_flip else (f"Rep {rep_v:+d}" if rep_v != 0 else "Rep: новый")
        vip_mark = "★ " if is_vip else ""
        q_html = html.escape(use_quote_text[:420] + ("…" if len(use_quote_text) > 420 else "")) if use_quote_text else f"Консенсус: {co_cnt} китов вошли в токен."
        caption = (
            f"<b>{vip_mark}${html.escape(symbol)}</b> · <i>{ch_badge} · {src_badge}</i>\n"
            f'<a href="{prof_url}"><b>@{html.escape(h_clean)}</b></a> · {rep_badge}\n'
            f"<blockquote>{q_html}</blockquote>\n"
            f"Bought: <b>{_fmt_usd(usd_val)}</b> · MCAP: <b>{_fmt_usd(mcap_val)}</b>\n"
            f"<code>{html.escape(ca_norm)}</code>"
        )
        markup = self._build_callout_markup(ch, ca_norm, h_clean, mcap_val, mcap_val, tx_hash=tx_hash)
        msg_id = await send_photo_fn(
            client,
            cfg,
            photo_bytes,
            caption,
            reply_markup=markup,
            chat_id=group_ui.group_chat_id,
            message_thread_id=tid,
            disable_notification=not sound_on,
        )
        if msg_id:
            self.active_callouts[pair_k] = {
                "msg_id": int(msg_id),
                "symbol": symbol,
                "chain": ch,
                "ca": ca_norm,
                "entry_mcap": mcap_val,
                "peak_mcap": mcap_val,
                "entry_ts": now,
                "lead_handle": h_low,
                "buyers": {h_low},
            }
            self._dossiers_cache[h_low] = self.build_dossier_html(h_clean, trader_stats=trader_stats, chain=ch)
            return {"action": "card", "msg_id": msg_id, "reason": reason, "sound": sound_on}
        return None

    async def _notify_owner_private_insider(self, client: httpx.AsyncClient, cfg: Any, rec: dict[str, Any]) -> None:
        owner_id = str(getattr(cfg, "telegram_chat_id", "") or "").strip()
        token = str(getattr(cfg, "telegram_bot_token", "") or "").strip()
        if not owner_id or not token:
            return
        is_alt = bool(rec.get("is_confirmed_alt"))
        title = "🕵️ <b>ПОДТВЕРЖДЁННЫЙ АЛЬТ VIP</b>" if is_alt else "💎 <b>НОВЫЙ CONVICTION-ИНСАЙДЕР</b>"
        ch = str(rec.get("chain") or "solana").upper()
        w = str(rec.get("wallet") or "")
        lines = [title, f"Сеть: <b>{html.escape(ch)}</b> · Score: <b>{float(rec.get('conviction_score') or 0.0):.1f}</b>"]
        if rec.get("matched_vip"):
            lines.append(f"Общий фандер с: <b>@{html.escape(str(rec['matched_vip']))}</b>")
        if int(rec.get("co_buy_hits") or 0) > 0:
            lines.append(f"Co-buy совпадений: <b>{int(rec['co_buy_hits'])}</b> ({html.escape(', '.join(rec.get('co_buy_whales') or []))})")
        wins = rec.get("runner_wins") or []
        if wins:
            lines.append(f"Ранние ракеты: <b>{len(wins)}</b> (последняя ${html.escape(str(wins[-1].get('symbol') or ''))} ×{float(wins[-1].get('mult') or 0):.1f})")
        lines.append(f"<code>{html.escape(w)}</code>")
        lines.append("<i>Добавлен в авто-отслеживание. Приватный DM (не видно в группе).</i>")
        markup = {"inline_keyboard": [[{"text": "📥 CSV", "callback_data": "pcsv:now"}]]}
        try:
            await client.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": owner_id,
                    "text": "\n".join(lines),
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                    "reply_markup": markup,
                },
                timeout=10.0,
            )
        except Exception as exc:
            logger.debug("Owner private insider DM error: %s", exc)

    def reconcile_outcomes(self, trader_stats: Any) -> int:
        if trader_stats is None:
            return 0
        applied = 0
        for cl in (getattr(trader_stats, "recent_closed", None) or [])[-40:]:
            if not isinstance(cl, dict):
                continue
            ca = _norm_ca(cl.get("raw_address") or cl.get("token_address") or "")
            closed_at = int(cl.get("closed_at") or 0)
            okey = f"{ca.lower()}:{closed_at}"
            if not ca or okey in self._reconciled_outcomes:
                continue
            self._reconciled_outcomes.add(okey)
            pm = float(cl.get("peak_mult") or 0.0)
            em = float(cl.get("entry_mcap") or 0.0)
            is_rug = bool(cl.get("is_rug"))
            buyers = cl.get("buyers") or []
            if is_rug and pm < 1.5:
                delta, reason = -1, "rug"
            elif pm >= 10.0:
                delta, reason = (4 if 0.0 < em < 100_000.0 else 3), "win_10x"
            elif pm >= 5.0:
                delta, reason = (3 if 0.0 < em < 100_000.0 else 2), "win_5x"
            elif pm >= 2.0:
                delta, reason = 1, "win_2x"
            else:
                continue
            for b in buyers:
                h = _norm_handle(b)
                if h:
                    self._record_rep_delta(h, delta, reason)
                    applied += 1
        if len(self._reconciled_outcomes) > 500:
            self._reconciled_outcomes = set(list(self._reconciled_outcomes)[-250:])
        return applied

    def build_board_views(self, fomo_dir: Any, trader_stats: Any, alpha_hunter: Any) -> tuple[dict[str, list[dict[str, Any]]], dict[str, str]]:
        """Готовит публичные списки для таблицы LIVE TRADERS (СТРОГО БЕЗ секретных альт-адресов!)."""
        top_rows: list[dict[str, Any]] = []
        flip_rows: list[dict[str, Any]] = []
        pump_rows: list[dict[str, Any]] = []

        seen_h: set[str] = set()
        # 1) Pinned VIPs first
        for h in sorted(self.pinned_vips):
            info = self.get_rep_info(h)
            calls, avg_m = 0, 0.0
            if trader_stats is not None:
                for mp in (getattr(trader_stats, "traders", {}), getattr(trader_stats, "sol_traders", {})):
                    r = mp.get(h) if isinstance(mp, dict) else None
                    if isinstance(r, dict):
                        calls += int(r.get("calls") or 0)
                        avg_m = max(avg_m, float(r.get("avg_mult") or 0.0))
            top_rows.append(
                {
                    "handle": h,
                    "rep": int(info.get("rep_sum") or 0),
                    "avg_mult": avg_m,
                    "calls": calls,
                    "hold_min": float(info.get("median_hold_min") or 0.0),
                    "is_vip": True,
                    "is_flipper": int(info.get("flipper_cnt") or 0) > 0,
                    "status": "VIP",
                }
            )
            seen_h.add(h)

        # 2) Highest rep non-VIPs + flippers
        for h, info in sorted(self.rep_summary.items(), key=lambda kv: int(kv[1].get("rep_sum") or 0), reverse=True):
            flips = int(info.get("flipper_cnt") or 0)
            rep_v = int(info.get("rep_sum") or 0)
            row = {
                "handle": h,
                "rep": rep_v,
                "avg_mult": 0.0,
                "calls": 0,
                "hold_min": float(info.get("median_hold_min") or 0.0),
                "is_vip": h in self.pinned_vips,
                "is_flipper": flips > 0,
                "status": "FLIP" if flips > 0 else "OK",
            }
            if flips > 0 or rep_v <= -2:
                flip_rows.append(row)
            if h not in seen_h and rep_v >= 0 and flips == 0:
                top_rows.append(row)
                seen_h.add(h)

        # 3) New Pump winners (anonymous short labels only — NO raw secret alt addresses or VIP linkage!)
        if alpha_hunter is not None:
            sol_cands = list((getattr(alpha_hunter, "sol_shadow_wallets", {}) or {}).values())
            for idx, sw in enumerate(sol_cands[:14], 1):
                if not isinstance(sw, dict):
                    continue
                wins = sw.get("wins") or []
                mults = [float(w.get("mult") or 0.0) for w in wins if isinstance(w, dict) and float(w.get("mult") or 0.0) > 0]
                pump_rows.append(
                    {
                        "handle": f"pump_alpha_{idx:02d}",
                        "rep": len(wins),
                        "avg_mult": (sum(mults) / len(mults)) if mults else 0.0,
                        "calls": len(wins),
                        "hold_min": 0.0,
                        "is_vip": False,
                        "is_flipper": False,
                        "status": "PUMP",
                    }
                )

        def _fmt_cap(title: str, items: list[dict[str, Any]]) -> str:
            lines = [f"<b>HEX // 00 · LIVE TRADERS</b>  <i>{title}</i>"]
            if not items:
                lines.append("<i>Пока пусто — авто-сбор в процессе</i>")
            for i, it in enumerate(items[:10], 1):
                mark = "×" if it["is_flipper"] else ("★" if it["is_vip"] else ("▲" if it["status"] == "PUMP" else "●"))
                lines.append(f"{i}. {mark} <b>@{html.escape(it['handle'])}</b> · Rep {int(it['rep']):+d}")
            return "\n".join(lines)

        tabs_html = {
            "top": _fmt_cap("VIP & Топ", top_rows),
            "flippers": _fmt_cap("Флипперы", flip_rows),
            "pump": _fmt_cap("Новые Pump", pump_rows),
        }
        return ({"top": top_rows, "flippers": flip_rows, "pump": pump_rows}, tabs_html)

    async def refresh_live_traders_board(
        self,
        *,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        fomo_dir: Any,
        trader_stats: Any,
        alpha_hunter: Any,
        cloud_bridge: Any,
        send_photo_fn: Callable[..., Awaitable[int | None]],
        tab: str = "top",
    ) -> bool:
        if not group_ui or not getattr(group_ui, "group_chat_id", ""):
            return False
        tid = self._target_thread_id(group_ui)
        if not tid:
            return False
        views, tabs_html = self.build_board_views(fomo_dir, trader_stats, alpha_hunter)
        self._board_tabs_cache = tabs_html
        title_map = {"top": "VIP & TOP", "flippers": "FLIPPERS", "pump": "NEW PUMP"}
        total_tracked = len(getattr(fomo_dir, "by_handle", {}) or {}) if fomo_dir else len(self.pinned_vips)
        png = render_live_traders_table(
            views.get(tab) or views["top"],
            tab_title=title_map.get(tab, "VIP & TOP"),
            total_tracked=total_tracked,
            pinned_count=len(self.pinned_vips),
        )
        specs = [("top", "VIP & Топ"), ("flippers", "Флипперы"), ("pump", "Новые Pump")]
        row1: list[dict[str, Any]] = []
        for k, lbl in specs:
            b: dict[str, Any] = {"text": lbl, "callback_data": f"lt:{k}"}
            if k == tab:
                b["style"] = "primary"
            row1.append(b)
        row1.append({"text": "🔄", "callback_data": "lt:refresh"})
        markup = {"inline_keyboard": [row1]}

        cap = tabs_html.get(tab) or tabs_html["top"]
        old_msg_id = int(getattr(group_ui, "live_traders_msg_id", 0) or 0)
        msg_id: int | None = None
        if old_msg_id > 0:
            # Edit existing pinned board cleanly (delete & resend if media edit unsupported)
            try:
                r = await client.post(
                    f"https://api.telegram.org/bot{cfg.telegram_bot_token}/editMessageMedia",
                    data={
                        "chat_id": str(group_ui.group_chat_id),
                        "message_id": str(old_msg_id),
                        "media": '{"type":"photo","media":"attach://photo","parse_mode":"HTML","caption":'
                        + __import__("json").dumps(cap, ensure_ascii=False)
                        + "}",
                        "reply_markup": __import__("json").dumps(markup, ensure_ascii=False),
                    },
                    files={"photo": ("traders.png", png, "image/png")},
                    timeout=15.0,
                )
                if r.status_code == 200 and (r.json() or {}).get("ok"):
                    msg_id = old_msg_id
            except Exception as exc:
                logger.debug("LIVE TRADERS editMessageMedia error: %s", exc)
        if not msg_id:
            msg_id = await send_photo_fn(
                client,
                cfg,
                png,
                cap,
                reply_markup=markup,
                chat_id=group_ui.group_chat_id,
                message_thread_id=tid,
                disable_notification=True,
            )
            if msg_id:
                group_ui.live_traders_msg_id = int(msg_id)
                group_ui.save()
                try:
                    await client.post(
                        f"https://api.telegram.org/bot{cfg.telegram_bot_token}/pinChatMessage",
                        json={"chat_id": group_ui.group_chat_id, "message_id": int(msg_id), "disable_notification": True},
                        timeout=8.0,
                    )
                except Exception:
                    pass

        if cloud_bridge is not None and cloud_bridge.is_enabled and msg_id:
            await cloud_bridge.push_private_sync(
                client,
                live_traders_board={"msg_id": int(msg_id), "tabs": tabs_html, "updated_at": int(time.time())},
                trader_dossiers=dict(list(self._dossiers_cache.items())[:120]),
            )
        self._last_board_mono = time.monotonic()
        return bool(msg_id)

    async def send_private_csv_to_owner(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        send_doc_fn: Callable[..., Awaitable[int | None]],
        cloud_bridge: Any = None,
    ) -> bool:
        owner_id = str(getattr(cfg, "telegram_chat_id", "") or "").strip()
        if not owner_id:
            return False
        csv_bytes = self.insider_hunter.build_private_csv_bytes()
        n_all = len(self.insider_hunter.insiders)
        n_alt = sum(1 for r in self.insider_hunter.insiders.values() if r.get("is_confirmed_alt"))
        n_pro = sum(1 for r in self.insider_hunter.insiders.values() if r.get("status") == "promoted")
        cap = (
            f"📥 <b>Приватный CSV инсайдеров</b>\n"
            f"Всего: <b>{n_all}</b> · Альт VIP: <b>{n_alt}</b> · Авто-промо: <b>{n_pro}</b>\n"
            f"<i>Строго твой DM (не в репо и не в группе).</i>"
        )
        msg_id = await send_doc_fn(
            client,
            cfg,
            csv_bytes,
            "insiders_private.csv",
            cap,
            chat_id=owner_id,
            disable_notification=True,
        )
        if msg_id:
            self.insider_hunter.last_csv_sent_ts = time.time()
            self.insider_hunter.dirty = True
            if cloud_bridge is not None and cloud_bridge.is_enabled:
                await cloud_bridge.push_private_sync(client, last_private_csv_ts=self.insider_hunter.last_csv_sent_ts)
            return True
        return False

    async def maintenance_tick(
        self,
        *,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        fomo_dir: Any,
        trader_stats: Any,
        alpha_hunter: Any,
        cloud_bridge: Any,
        send_photo_fn: Callable[..., Awaitable[int | None]],
        send_doc_fn: Callable[..., Awaitable[int | None]],
    ) -> None:
        self.reconcile_outcomes(trader_stats)

        now_m = time.monotonic()
        if self._last_board_mono == 0.0 or (now_m - self._last_board_mono) >= self.BOARD_REFRESH_SEC:
            await self.refresh_live_traders_board(
                client=client,
                cfg=cfg,
                group_ui=group_ui,
                fomo_dir=fomo_dir,
                trader_stats=trader_stats,
                alpha_hunter=alpha_hunter,
                cloud_bridge=cloud_bridge,
                send_photo_fn=send_photo_fn,
                tab="top",
            )

        if cloud_bridge is not None and cloud_bridge.is_enabled:
            if (self.insider_hunter.dirty or self._dirty_rep) and (now_m - self._last_private_sync_mono) >= self.PRIVATE_SYNC_SEC:
                payload = self.insider_hunter.export_sync_payload()
                if self._dirty_rep:
                    payload["trader_rep_summary"] = dict(list(self.rep_summary.items())[:400])
                    payload["pinned_vips"] = sorted(self.pinned_vips)
                    payload["trader_dossiers"] = dict(list(self._dossiers_cache.items())[:120])
                ok = await cloud_bridge.push_private_sync(client, **payload)
                self._last_private_sync_mono = now_m
                if ok:
                    self.insider_hunter.dirty = False
                    self._dirty_rep = False

        now_ts = time.time()
        if (
            self.insider_hunter.insiders
            and (now_ts - self.insider_hunter.last_csv_sent_ts) >= self.insider_hunter.WEEKLY_CSV_INTERVAL_SEC
        ):
            await self.send_private_csv_to_owner(client, cfg, send_doc_fn, cloud_bridge=cloud_bridge)
