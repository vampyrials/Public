from __future__ import annotations

import hashlib
import html
import time
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

from formatting_ui import format_usd

PAPER_INITIAL_USD = 50.0
PAPER_MARKETS: tuple[str, ...] = ("memes", "hyperliquid", "polymarket")
MAX_OPEN_BY_MARKET: dict[str, int] = {
    "memes": 3,
    "hyperliquid": 10,
    "polymarket": 4,
}
DAILY_LOSS_LIMIT_PCT = 15.0

MEME_TIER1_SETUPS: set[str] = {
    "pre_pump",
    "core_whale",
    "ultra_solo",
    "whale_solo",
    "smart_dip_reclaim",
    "midcap_accum",
    "clean_swing_solo",
    "shadow_swing_combo",
}
MEME_ALLOWED_SETUPS: set[str] = {
    "pre_pump",
    "ultra_solo",
    "core_whale",
    "smart_dip_reclaim",
    "midcap_accum",
    "clean_swing_solo",
    "shadow_swing_combo",
    "whale_solo",
    "god",
    "vip2",
    "combo",
    "smart_accum",
    "whale_rotation",
}
MEME_HIGH_LIQ_SETUPS: set[str] = {"combo", "god", "pinned_vip_solo"}
MEME_ALLOWED_CHAINS: set[str] = {"solana", "base", "bsc", "xlayer", "ink"}
MEME_L2_CHAINS: set[str] = {"xlayer", "ink"}

HL_ALLOWED_SETUPS: set[str] = {
    "fresh_cluster",
    "fresh_insider",
    "armed_fresh",
    "dormant_insider",
    "whale_cluster",
    "whale_open",
    "whale_flip",
    "whale_add",
    "prime_squeeze",
    "prime_dump",
}
HL_SOLO_FRESH_SETUPS: set[str] = {"fresh_insider", "armed_fresh", "dormant_insider"}
HL_MAJOR_COINS: set[str] = {"BTC", "ETH", "SOL"}

PM_ALLOWED_KINDS: set[str] = {
    "resonance",
    "niche_sniper",
    "insider",
    "cluster",
    "shark",
    "conviction",
    "big_pos",
}

CHAMPION_PROFILE: dict[str, Any] = {
    "profile_id": "champion",
    "label": "Champion (v13.3)",
    "meme_min_liq": 25_000.0,
    "meme_high_liq": 40_000.0,
    "meme_tp1_mult": 2.0,
    "meme_tp1_frac": 0.50,
    "meme_sl_ratio": 0.78,
    "meme_weak5m_ratio": 0.85,
    "meme_trail_trigger": 1.50,
    "meme_trail_ratio": 0.78,
    "meme_moonbag_trail": 0.75,
    "meme_moonbag_floor": 1.05,
    "meme_stake_pct_1x": 0.15,
    "meme_stake_pct_05x": 0.08,
    "meme_only_1x": False,
    "hl_lev": 2.0,
    "hl_sl_pct": -8.0,
    "hl_tp1_pct": 12.0,
    "hl_tp1_frac": 0.50,
    "hl_be_pct": 0.5,
    "hl_tp2_pct": 35.0,
    "hl_trail_trigger_pct": 18.0,
    "hl_trail_drop_pct": 5.0,
    "hl_allow_whale_open": True,
    "pm_min_odds": 0.10,
    "pm_max_odds": 0.85,
    "pm_tp_cents": 0.15,
    "pm_sl_cents": 0.12,
    "pm_allowed_kinds": sorted(PM_ALLOWED_KINDS),
}

DEFAULT_ARENA_CHALLENGERS: list[dict[str, Any]] = [
    {
        "profile_id": "chal_a",
        "label": "Midcap Sniper",
        "meme_min_liq": 45_000.0,
        "meme_high_liq": 50_000.0,
        "meme_tp1_mult": 1.75,
        "meme_tp1_frac": 0.60,
        "meme_sl_ratio": 0.82,
        "meme_weak5m_ratio": 0.90,
        "meme_trail_trigger": 1.40,
        "meme_trail_ratio": 0.82,
        "meme_moonbag_trail": 0.80,
        "hl_lev": 2.5,
        "hl_sl_pct": -6.0,
        "hl_tp1_pct": 9.0,
        "hl_tp1_frac": 0.60,
        "hl_be_pct": 0.4,
        "hl_trail_trigger_pct": 14.0,
        "hl_trail_drop_pct": 4.0,
        "pm_min_odds": 0.15,
        "pm_max_odds": 0.75,
        "pm_tp_cents": 0.12,
        "pm_sl_cents": 0.10,
        "pm_allowed_kinds": sorted(PM_ALLOWED_KINDS),
    },
    {
        "profile_id": "liq40_wide",
        "label": "Liq40 Runner",
        "meme_min_liq": 40_000.0,
        "meme_high_liq": 45_000.0,
        "meme_tp1_mult": 2.0,
        "meme_tp1_frac": 0.50,
        "meme_sl_ratio": 0.78,
        "meme_weak5m_ratio": 0.88,
        "meme_trail_trigger": 1.50,
        "meme_trail_ratio": 0.78,
        "meme_moonbag_trail": 0.75,
        "hl_lev": 2.0,
        "hl_sl_pct": -7.0,
        "hl_tp1_pct": 12.0,
        "hl_tp1_frac": 0.50,
        "hl_be_pct": 0.5,
        "hl_trail_trigger_pct": 16.0,
        "hl_trail_drop_pct": 4.5,
        "hl_allow_whale_open": True,
        "pm_min_odds": 0.10,
        "pm_max_odds": 0.80,
        "pm_tp_cents": 0.14,
        "pm_sl_cents": 0.11,
        "pm_allowed_kinds": sorted(PM_ALLOWED_KINDS),
    },
]

_MARKET_LABELS: dict[str, str] = {
    "memes": "MEMES",
    "hyperliquid": "HL",
    "polymarket": "PM",
}
_CHAIN_TAGS: dict[str, str] = {
    "solana": "SOL",
    "base": "BASE",
    "bsc": "BSC",
    "ethereum": "ETH",
    "xlayer": "XLAYER",
    "ink": "INK",
}


def _utc_day(ts: float) -> str:
    return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%d")


def _short_id(prefix: str, key: str) -> str:
    digest = hashlib.sha1(key.encode("utf-8", errors="ignore")).hexdigest()[:8]
    return f"{prefix}_{digest}"


def _fmt_price(px: float) -> str:
    v = abs(float(px or 0.0))
    if v <= 0.0:
        return "0"
    if v >= 1000.0:
        return f"${v:,.0f}"
    if v >= 1.0:
        return f"${v:,.2f}"
    if v >= 0.01:
        return f"${v:.4f}"
    return f"${v:.6f}"


def _fmt_signed_usd(val: float) -> str:
    v = float(val or 0.0)
    sign = "+" if v >= 0.0 else "-"
    return f"{sign}${abs(v):.2f}"


def _gmgn_token_url(chain: str, ca: str) -> str:
    ch = str(chain or "solana").lower()
    slug = "sol" if ch == "solana" else ("eth" if ch == "ethereum" else ("xlayer" if ch == "x-layer" else ch))
    return f"https://gmgn.ai/{slug}/token/{ca}"


def _meme_slippage_rate(liq_usd: float, *, panic: bool = False) -> float:
    if panic:
        return 0.10
    liq = float(liq_usd or 0.0)
    if liq >= 100_000.0:
        return 0.015
    if liq >= 50_000.0:
        return 0.025
    return 0.04


def _meme_leg_fee(chain: str, notional_usd: float) -> float:
    ch = str(chain or "solana").lower()
    n = max(0.0, float(notional_usd or 0.0))
    if ch in ("base", "xlayer", "ink"):
        return n * 0.006 + 0.01
    if ch == "bsc":
        return n * 0.005 + 0.05
    return n * 0.008 + 0.05


def _hl_leg_fee(notional_usd: float) -> float:
    return max(0.0, float(notional_usd or 0.0)) * 0.00045


def _new_portfolio(initial_usd: float = PAPER_INITIAL_USD, day: str = "") -> dict[str, Any]:
    init = round(max(1.0, float(initial_usd or PAPER_INITIAL_USD)), 2)
    return {
        "initial_usd": init,
        "cash_usd": init,
        "realized_pnl_usd": 0.0,
        "fees_paid_usd": 0.0,
        "peak_equity_usd": init,
        "max_dd_pct": 0.0,
        "wins": 0,
        "losses": 0,
        "gross_win_usd": 0.0,
        "gross_loss_usd": 0.0,
        "daily_day": day or _utc_day(time.time()),
        "daily_start_equity": init,
        "daily_pnl_usd": 0.0,
        "daily_locked": False,
        "setup_stats": {},
    }


def _hl_api_coin(coin: str) -> str:
    """Preserves lowercase HIP-3 dex prefix (e.g. 'xyz:ANT'); uppercases native symbols."""
    s = str(coin or "").strip()
    if ":" in s:
        dex, sym = s.split(":", 1)
        return f"{dex.strip().lower()}:{sym.strip().upper()}"
    return s.upper()


def _hl_display_coin(coin: str) -> tuple[str, str]:
    api = _hl_api_coin(coin)
    if ":" in api:
        _dex, sym = api.split(":", 1)
        return sym, "HL · STOCK"
    return api, "HL"


def _close_markup(pos: dict[str, Any]) -> dict[str, Any]:
    pos_id = str(pos.get("id") or "")
    mkt = str(pos.get("market") or "")
    row: list[dict[str, str]] = []
    if mkt == "memes":
        row.append({"text": "⚡ GMGN", "url": _gmgn_token_url(str(pos.get("chain") or "solana"), str(pos.get("ca") or ""))})
    elif mkt == "hyperliquid":
        api_cn = _hl_api_coin(str(pos.get("coin") or ""))
        disp_cn, _badge = _hl_display_coin(api_cn)
        row.append({"text": f"HL · {disp_cn}" if ":" in api_cn else "HL", "url": f"https://app.hyperliquid.xyz/trade/{quote(api_cn, safe=':')}"})
    elif mkt == "polymarket":
        slug = str(pos.get("slug") or "").strip()
        if slug:
            row.append({"text": "Market", "url": f"https://polymarket.com/event/{quote(slug, safe='')}"})
    if pos_id:
        row.append({"text": "✂️ Close", "callback_data": f"pp:close:{pos_id}"})
    row.append({"text": "📊 Portfolio", "callback_data": "pp:dash"})
    rows: list[list[dict[str, str]]] = [row]
    sig_url = str(pos.get("signal_url") or "").strip()
    if sig_url.startswith("https://t.me/"):
        rows.append([{"text": "🔎 Signal", "url": sig_url}])
    return {"inline_keyboard": rows}


def _dip_watch_markup(chain: str, ca: str, signal_url: str = "") -> dict[str, Any]:
    ch_short = {"solana": "sol", "base": "base", "bsc": "bsc", "xlayer": "xlayer", "ink": "ink"}.get(str(chain or "").lower(), "sol")
    row0: list[dict[str, str]] = [{"text": "🤖 Paper Buy", "callback_data": f"pp:mbuy:{ch_short}:{ca}"}]
    if signal_url and signal_url.startswith("https://t.me/"):
        row0.append({"text": "🔎 Signal", "url": signal_url})
    row0.append({"text": "📊 Portfolio", "callback_data": "pp:dash"})
    return {"inline_keyboard": [row0]}


def _portfolio_only_markup() -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "📊 Portfolio", "callback_data": "pp:dash"}]]}


class PaperTraderEngine:
    """Autonomous dry-run execution & risk engine ($50 x 3: Memes, HL, PM)."""

    def __init__(
        self,
        initial_usd: float = PAPER_INITIAL_USD,
        *,
        strategy_cfg: dict[str, Any] | None = None,
        is_shadow: bool = False,
        enable_arena: bool = True,
    ) -> None:
        self.version = 1
        merged_cfg = dict(CHAMPION_PROFILE)
        if isinstance(strategy_cfg, dict):
            merged_cfg.update(strategy_cfg)
        self.strategy_cfg: dict[str, Any] = merged_cfg
        self.profile_id: str = str(merged_cfg.get("profile_id") or "champion")
        self.label: str = str(merged_cfg.get("label") or self.profile_id)
        self.is_shadow: bool = bool(is_shadow)
        self._closed_cap: int = 200 if self.is_shadow else 250
        self._cooldown_cap: int = 50 if self.is_shadow else 100
        self.initial_usd = round(max(1.0, float(initial_usd or PAPER_INITIAL_USD)), 2)
        self.state_ver = 0
        self.updated_ts = 0.0
        self.paused = False
        self.welcomed = False
        self.last_brief_day: str = ""
        self.last_brief_eq: dict[str, float] = {}
        self.arena_ready_notified: bool = False
        now_day = _utc_day(time.time())
        self.portfolios: dict[str, dict[str, Any]] = {
            m: _new_portfolio(self.initial_usd, now_day) for m in PAPER_MARKETS
        }
        self.open_positions: dict[str, dict[str, Any]] = {}
        self.closed_trades: list[dict[str, Any]] = []
        self.manual_positions: dict[str, dict[str, Any]] = {}
        self.manual_closed_trades: list[dict[str, Any]] = []
        self.pending_dip_entries: dict[str, dict[str, Any]] = {}
        self.cooldowns: dict[str, float] = {}
        self.challengers: dict[str, PaperTraderEngine] = {}
        if not self.is_shadow and enable_arena:
            for ch_cfg in DEFAULT_ARENA_CHALLENGERS:
                cid = str(ch_cfg.get("profile_id") or "")
                if cid:
                    self.challengers[cid] = PaperTraderEngine(
                        initial_usd=self.initial_usd,
                        strategy_cfg=ch_cfg,
                        is_shadow=True,
                        enable_arena=False,
                    )

    def _bump(self, now_ts: float) -> None:
        self.state_ver += 1
        self.updated_ts = round(float(now_ts), 3)

    def _fan_out_shadow(self, now: float, fn_name: str, **kwargs: Any) -> None:
        if self.is_shadow or not self.challengers:
            return
        any_changed = False
        for child in self.challengers.values():
            before_ver = child.state_ver
            try:
                getattr(child, fn_name)(now_ts=now, **kwargs)
            except Exception:
                continue
            if child.state_ver != before_ver:
                any_changed = True
        if any_changed:
            self._bump(now)

    def mark_welcomed(self, now_ts: float | None = None) -> None:
        if not self.welcomed:
            self.welcomed = True
            self._bump(time.time() if now_ts is None else now_ts)

    def _prune_cooldowns(self, now: float) -> None:
        cutoff = now - 24 * 3600.0
        kept = [(k, float(v)) for k, v in self.cooldowns.items() if float(v or 0.0) >= cutoff]
        if len(kept) > self._cooldown_cap:
            kept.sort(key=lambda kv: kv[1], reverse=True)
            kept = kept[: self._cooldown_cap]
        self.cooldowns = dict(kept)

    def _on_cooldown(self, key: str, ttl_sec: float, now: float) -> bool:
        last = float(self.cooldowns.get(key) or 0.0)
        return last > 0.0 and (now - last) < ttl_sec

    def _open_count(self, market: str) -> int:
        return sum(1 for p in self.open_positions.values() if isinstance(p, dict) and p.get("market") == market)

    def has_open_memes(self) -> bool:
        if self._open_count("memes") > 0 or bool(self.manual_positions) or bool(self.pending_dip_entries):
            return True
        return any(ch._open_count("memes") > 0 or bool(ch.pending_dip_entries) for ch in self.challengers.values())

    def get_open_meme_targets(self) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        engines: list[PaperTraderEngine] = [self]
        if not self.is_shadow and self.challengers:
            engines.extend(self.challengers.values())
        for eng in engines:
            for p in list(eng.open_positions.values()) + list(eng.manual_positions.values()):
                if not isinstance(p, dict) or p.get("market") != "memes":
                    continue
                ca_raw = str(p.get("ca") or "").strip()
                ca_l = ca_raw.lower()
                if not ca_l or ca_l in seen:
                    continue
                seen.add(ca_l)
                ch = str(p.get("chain") or "solana").lower()
                out.append((ch, ca_raw, ca_l))
            for dw in list(eng.pending_dip_entries.values()):
                if not isinstance(dw, dict):
                    continue
                ca_raw = str(dw.get("ca") or "").strip()
                ca_l = ca_raw.lower()
                if not ca_l or ca_l in seen:
                    continue
                seen.add(ca_l)
                ch = str(dw.get("chain") or "solana").lower()
                out.append((ch, ca_raw, ca_l))
        return out

    def _ensure_daily_window(self, market: str, now: float) -> dict[str, Any]:
        pf = self.portfolios.setdefault(market, _new_portfolio(self.initial_usd, _utc_day(now)))
        today = _utc_day(now)
        if str(pf.get("daily_day") or "") != today:
            eq = self.compute_equity(market)
            pf["daily_day"] = today
            pf["daily_start_equity"] = round(max(0.0, eq), 2)
            pf["daily_pnl_usd"] = 0.0
            pf["daily_locked"] = False
        return pf

    def _position_current_value(self, pos: dict[str, Any]) -> float:
        mkt = str(pos.get("market") or "")
        rem_stake = float(pos.get("remaining_stake_usd") or 0.0)
        if rem_stake <= 0.0:
            return 0.0
        if mkt == "memes":
            ent = float(pos.get("entry_fill_mcap") or pos.get("entry_mcap") or 0.0)
            cur = float(pos.get("cur_mcap") or ent)
            if ent <= 0.0 or cur <= 0.0:
                return rem_stake
            return max(0.0, rem_stake * (cur / ent))
        if mkt == "hyperliquid":
            ent = float(pos.get("entry_fill_px") or pos.get("entry_px") or 0.0)
            cur = float(pos.get("cur_px") or ent)
            side = str(pos.get("side") or "LONG").upper()
            lev = float(pos.get("lev") or 2.0)
            if ent <= 0.0 or cur <= 0.0:
                return rem_stake
            sgn = 1.0 if side == "LONG" else -1.0
            move = ((cur - ent) / ent) * sgn
            return max(0.0, rem_stake * (1.0 + move * lev))
        if mkt == "polymarket":
            shares = float(pos.get("remaining_shares") or 0.0)
            cur_px = max(0.0, min(1.0, float(pos.get("cur_px") or pos.get("entry_fill_px") or 0.0)))
            return max(0.0, shares * cur_px)
        return rem_stake

    def compute_equity(self, market: str) -> float:
        pf = self.portfolios.get(market)
        if not isinstance(pf, dict):
            return 0.0
        cash = float(pf.get("cash_usd") or 0.0)
        open_val = sum(
            self._position_current_value(p)
            for p in self.open_positions.values()
            if isinstance(p, dict) and p.get("market") == market
        )
        return round(max(0.0, cash + open_val), 2)

    def _update_portfolio_metrics(
        self,
        market: str,
        *,
        pnl_delta: float,
        fee_delta: float,
        setup: str,
        final_trade_pnl: float | None,
        now: float,
    ) -> bool:
        pf = self._ensure_daily_window(market, now)
        pf["realized_pnl_usd"] = round(float(pf.get("realized_pnl_usd") or 0.0) + pnl_delta, 4)
        pf["fees_paid_usd"] = round(float(pf.get("fees_paid_usd") or 0.0) + fee_delta, 4)
        pf["daily_pnl_usd"] = round(float(pf.get("daily_pnl_usd") or 0.0) + pnl_delta, 4)

        if final_trade_pnl is not None:
            if final_trade_pnl >= 0.0:
                pf["wins"] = int(pf.get("wins") or 0) + 1
                pf["gross_win_usd"] = round(float(pf.get("gross_win_usd") or 0.0) + final_trade_pnl, 4)
            else:
                pf["losses"] = int(pf.get("losses") or 0) + 1
                pf["gross_loss_usd"] = round(float(pf.get("gross_loss_usd") or 0.0) + abs(final_trade_pnl), 4)
            s_stats = pf.setdefault("setup_stats", {})
            st_k = str(setup or "unknown").strip().lower()[:32]
            rec = s_stats.setdefault(st_k, {"n": 0, "wins": 0, "pnl_usd": 0.0})
            rec["n"] = int(rec.get("n") or 0) + 1
            if final_trade_pnl >= 0.0:
                rec["wins"] = int(rec.get("wins") or 0) + 1
            rec["pnl_usd"] = round(float(rec.get("pnl_usd") or 0.0) + final_trade_pnl, 4)

        eq = self.compute_equity(market)
        peak = max(float(pf.get("peak_equity_usd") or self.initial_usd), eq)
        pf["peak_equity_usd"] = round(peak, 2)
        if peak > 0.0:
            dd = ((peak - eq) / peak) * 100.0
            pf["max_dd_pct"] = round(max(float(pf.get("max_dd_pct") or 0.0), dd), 2)

        newly_locked = False
        day_start = max(1.0, float(pf.get("daily_start_equity") or self.initial_usd))
        day_dd_pct = (-float(pf.get("daily_pnl_usd") or 0.0) / day_start) * 100.0
        if day_dd_pct >= DAILY_LOSS_LIMIT_PCT and not pf.get("daily_locked"):
            pf["daily_locked"] = True
            newly_locked = True
        return newly_locked

    def _record_closed_trade(self, pos: dict[str, Any], *, pnl_usd: float, reason: str, now: float) -> None:
        mkt = str(pos.get("market") or "")
        init_stake = max(0.01, float(pos.get("initial_stake_usd") or 1.0))
        roi_pct = (pnl_usd / init_stake) * 100.0
        if mkt == "memes":
            ch_or_side = str(pos.get("chain") or "solana").lower()
        elif mkt == "hyperliquid":
            ch_or_side = str(pos.get("side") or "LONG").upper()
        else:
            ch_or_side = str(pos.get("outcome") or "Yes").upper()
        fees_total = round(float(pos.get("total_fees_usd") or 0.0), 3)
        slip_total = round(float(pos.get("slippage_usd") or 0.0), 3)
        rec_tr: dict[str, Any] = {
            "id": str(pos.get("id") or ""),
            "market": mkt,
            "symbol": str(pos.get("symbol") or "TOKEN")[:24],
            "setup": str(pos.get("setup") or "")[:24],
            "chain_or_side": ch_or_side,
            "stake_usd": round(init_stake, 2),
            "pnl_usd": round(pnl_usd, 3),
            "roi_pct": round(roi_pct, 1),
            "fees_usd": fees_total,
            "slippage_usd": slip_total,
            "drag_usd": round(fees_total + slip_total, 4),
            "reason": str(reason or "CLOSE")[:24],
            "opened_at": round(float(pos.get("opened_at") or now), 1),
            "closed_at": round(float(now), 1),
        }
        jq = pos.get("jup_quote")
        if isinstance(jq, dict) and jq.get("roundtrip_drag_pct") is not None:
            rec_tr["jup_rt_pct"] = round(float(jq["roundtrip_drag_pct"]), 2)
        self.closed_trades.append(rec_tr)
        if len(self.closed_trades) > self._closed_cap:
            self.closed_trades = self.closed_trades[-self._closed_cap :]

    # ── Meme entries ──────────────────────────────────────────────────────────

    def attach_jup_quote(self, pos_id: str, jup_quote: dict[str, Any]) -> bool:
        """Stores real on-chain Jupiter round-trip quote impact diagnostically on Champion & matching shadow challengers."""
        if not isinstance(jup_quote, dict):
            return False
        jq_clean = {
            "buy_impact_pct": round(float(jup_quote.get("buy_impact_pct") or 0.0), 3),
            "sell_impact_pct": round(float(jup_quote.get("sell_impact_pct") or 0.0), 3),
            "roundtrip_drag_pct": round(float(jup_quote.get("roundtrip_drag_pct") or 0.0), 2),
            "hops": int(jup_quote.get("hops") or 1),
        }
        pos = self.open_positions.get(str(pos_id or ""))
        attached = False
        ca_low = ""
        if isinstance(pos, dict):
            pos["jup_quote"] = dict(jq_clean)
            ca_low = str(pos.get("ca_low") or "")
            attached = True
        if not self.is_shadow and ca_low and self.challengers:
            for ch_eng in self.challengers.values():
                for c_pos in ch_eng.open_positions.values():
                    if isinstance(c_pos, dict) and c_pos.get("market") == "memes" and str(c_pos.get("ca_low") or "") == ca_low:
                        c_pos["jup_quote"] = dict(jq_clean)
                        attached = True
        if attached:
            self._bump(time.time())
        return attached

    def open_manual_meme_position(
        self,
        *,
        chain: str,
        ca: str,
        symbol: str,
        entry_mcap: float,
        liq_usd: float,
        jup_quote: dict[str, Any] | None = None,
        stake_usd: float = 6.0,
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        """Manual Owner DM Paper Buy — 100% isolated from Champion portfolios, open_positions & Shadow Arena."""
        now = time.time() if now_ts is None else float(now_ts)
        ch = str(chain or "").strip().lower()
        ca_raw = str(ca or "").strip()
        ca_l = ca_raw.lower()
        em = float(entry_mcap or 0.0)
        liq = float(liq_usd or 0.0)
        if not ca_raw or ch not in MEME_ALLOWED_CHAINS or em <= 0.0 or liq < 5_000.0:
            return None, "", None
        if any(
            isinstance(p, dict) and str(p.get("ca_low") or "") == ca_l
            for p in self.manual_positions.values()
        ):
            return None, "", None
        if len(self.manual_positions) >= 10:
            return None, "", None
        stake = round(max(2.50, min(25.0, float(stake_usd or 6.0))), 2)
        slip = _meme_slippage_rate(liq, panic=False)
        entry_fee = _meme_leg_fee(ch, stake)
        net_after_fee = max(0.0, stake - entry_fee)
        if net_after_fee <= 0.50:
            return None, "", None
        entry_fill_mc = em * (1.0 + slip)
        pos_id = _short_id("mm", f"{ch}:{ca_l}:{int(now)}")
        sym = str(symbol or "TOKEN").strip().lstrip("$")[:24] or "TOKEN"
        pos: dict[str, Any] = {
            "id": pos_id,
            "market": "memes",
            "is_manual": True,
            "chain": ch,
            "ca": ca_raw,
            "ca_low": ca_l,
            "symbol": sym,
            "setup": "manual_dm",
            "conviction": "MANUAL",
            "lead": "owner",
            "whales": 1,
            "entry_mcap": round(em, 2),
            "entry_fill_mcap": round(entry_fill_mc, 2),
            "cur_mcap": round(em, 2),
            "peak_mcap": round(em, 2),
            "entry_liq": round(liq, 2),
            "cur_liq": round(liq, 2),
            "peak_liq": round(liq, 2),
            "initial_stake_usd": stake,
            "remaining_stake_usd": round(net_after_fee, 4),
            "remaining_frac": 1.0,
            "realized_pnl_usd": round(-entry_fee, 4),
            "total_fees_usd": round(entry_fee, 4),
            "tp1_taken": False,
            "tp1_hits": 0,
            "sl_hits": 0,
            "opened_at": round(now, 1),
        }
        if isinstance(jup_quote, dict):
            pos["jup_quote"] = {
                "buy_impact_pct": round(float(jup_quote.get("buy_impact_pct") or 0.0), 3),
                "sell_impact_pct": round(float(jup_quote.get("sell_impact_pct") or 0.0), 3),
                "roundtrip_drag_pct": round(float(jup_quote.get("roundtrip_drag_pct") or 0.0), 2),
                "hops": int(jup_quote.get("hops") or 1),
            }
        self.manual_positions[pos_id] = pos
        self._bump(now)
        ch_tag = _CHAIN_TAGS.get(ch, ch.upper())
        jq_s = ""
        if isinstance(pos.get("jup_quote"), dict):
            jq_s = f" · <b>Jup real RT</b> <code>{pos['jup_quote']['roundtrip_drag_pct']:.2f}%</code>"
        txt = (
            f"🤖 <b>MANUAL PAPER BUY · ${html.escape(sym)}</b> · <code>{ch_tag}</code> · <code>sandbox</code>\n"
            f"<blockquote>"
            f"<b>Stake</b> <code>${stake:.2f}</code> · <b>Fill MC</b> <code>{format_usd(entry_fill_mc)}</code> (<code>+{slip * 100.0:.1f}%</code> slip, fee <code>${entry_fee:.2f}</code>){jq_s}\n"
            f"<b>Liq</b> <code>{format_usd(liq)}</code> · <i>100% isolated from Champion &amp; Shadow Arena A/B stats.</i>"
            f"</blockquote>"
        )
        return pos, txt, _close_markup(pos)

    def _close_manual_meme_pos(
        self,
        pos: dict[str, Any],
        *,
        exit_mcap: float,
        cur_liq: float,
        reason: str,
        panic: bool,
        now: float,
    ) -> dict[str, Any]:
        ch = str(pos.get("chain") or "solana")
        slip = _meme_slippage_rate(cur_liq or float(pos.get("cur_liq") or 0.0), panic=panic)
        fill_mc = max(0.0, float(exit_mcap or 0.0) * (1.0 - slip))
        ent_fill = max(1.0, float(pos.get("entry_fill_mcap") or pos.get("entry_mcap") or 1.0))
        if cur_liq < 1500.0 and fill_mc > ent_fill * 0.15:
            fill_mc = ent_fill * 0.15
        mult = max(0.0, fill_mc / ent_fill)
        rem_basis = float(pos.get("remaining_stake_usd") or 0.0)
        gross_proc = rem_basis * mult
        exit_fee = _meme_leg_fee(ch, gross_proc)
        net_proc = max(0.0, gross_proc - exit_fee)
        tot_pnl = float(pos.get("realized_pnl_usd") or 0.0) + (net_proc - rem_basis)
        tot_fees = float(pos.get("total_fees_usd") or 0.0) + exit_fee
        init_st = max(0.01, float(pos.get("initial_stake_usd") or 1.0))
        roi_pct = (tot_pnl / init_st) * 100.0
        rec_m: dict[str, Any] = {
            "id": str(pos.get("id") or ""),
            "market": "memes",
            "symbol": str(pos.get("symbol") or "TOKEN")[:24],
            "setup": "manual_dm",
            "chain_or_side": ch,
            "stake_usd": round(init_st, 2),
            "pnl_usd": round(tot_pnl, 3),
            "roi_pct": round(roi_pct, 1),
            "fees_usd": round(tot_fees, 3),
            "reason": str(reason or "MANUAL_CLOSE")[:24],
            "opened_at": round(float(pos.get("opened_at") or now), 1),
            "closed_at": round(float(now), 1),
        }
        jq = pos.get("jup_quote")
        if isinstance(jq, dict) and jq.get("roundtrip_drag_pct") is not None:
            rec_m["jup_rt_pct"] = round(float(jq["roundtrip_drag_pct"]), 2)
        self.manual_positions.pop(str(pos.get("id") or ""), None)
        self.manual_closed_trades.append(rec_m)
        if len(self.manual_closed_trades) > 80:
            self.manual_closed_trades = self.manual_closed_trades[-80:]
        self._bump(now)
        ico = "✅" if tot_pnl >= 0.0 else "🛑"
        txt = (
            f"{ico} <b>MANUAL CLOSE · ${html.escape(str(pos.get('symbol') or 'TOKEN'))}</b> · <code>{html.escape(reason)}</code>\n"
            f"<blockquote>"
            f"<b>PnL</b> <code>{_fmt_signed_usd(tot_pnl)}</code> (<code>{roi_pct:+.1f}%</code>) · <b>Mult</b> <code>×{mult:.2f}</code>\n"
            f"<b>MC</b> <code>{format_usd(ent_fill)} → {format_usd(fill_mc)}</code> · <i>Sandbox (A/B untouched)</i>"
            f"</blockquote>"
        )
        return {"text": txt, "reply_markup": _portfolio_only_markup(), "loud": True, "urgent": True}

    def queue_meme_dip_watch(
        self,
        *,
        chain: str,
        ca: str,
        symbol: str,
        setup: str,
        signal_mcap: float,
        signal_liq: float,
        lead: str = "",
        whales: int = 1,
        signal_url: str = "",
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        """Queues a smart 30m pullback limit-watch for WAIT DIP Tier-1 setups (auto-fills on -10% dip + 3% bounce)."""
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(
                now,
                "queue_meme_dip_watch",
                chain=chain,
                ca=ca,
                symbol=symbol,
                setup=setup,
                signal_mcap=signal_mcap,
                signal_liq=signal_liq,
                lead=lead,
                whales=whales,
                signal_url=signal_url,
            )
        if self.paused:
            return None, "", None
        ch = str(chain or "").strip().lower()
        ca_raw = str(ca or "").strip()
        ca_l = ca_raw.lower()
        st = str(setup or "").strip().lower()
        mc = float(signal_mcap or 0.0)
        liq = float(signal_liq or 0.0)
        min_liq_w = 18_000.0 if ch in MEME_L2_CHAINS else float(self.strategy_cfg.get("meme_min_liq") or 25_000.0)
        if not ca_raw or ch not in MEME_ALLOWED_CHAINS or st not in MEME_TIER1_SETUPS:
            return None, "", None
        if mc < 45_000.0 or liq < min_liq_w:
            return None, "", None
        pf = self._ensure_daily_window("memes", now)
        if pf.get("daily_locked"):
            return None, "", None
        if any(
            isinstance(p, dict) and p.get("market") == "memes" and str(p.get("ca_low") or "") == ca_l
            for p in self.open_positions.values()
        ):
            return None, "", None
        self._prune_cooldowns(now)
        if self._on_cooldown(f"m:{ch}:{ca_l}", 6 * 3600.0, now):
            return None, "", None
        for dk in [k for k, v in self.pending_dip_entries.items() if float((v or {}).get("expires_at") or 0.0) <= now]:
            self.pending_dip_entries.pop(dk, None)
        if ca_l in self.pending_dip_entries:
            return None, "", None
        if len(self.pending_dip_entries) >= 6:
            oldest_k = min(self.pending_dip_entries.items(), key=lambda kv: float((kv[1] or {}).get("queued_at") or 0.0))[0]
            self.pending_dip_entries.pop(oldest_k, None)
        sym = str(symbol or "TOKEN").strip().lstrip("$")[:24] or "TOKEN"
        rec: dict[str, Any] = {
            "chain": ch,
            "ca": ca_raw,
            "ca_low": ca_l,
            "symbol": sym,
            "setup": st,
            "lead": str(lead or "").strip().lstrip("@")[:24],
            "whales": max(1, int(whales or 1)),
            "signal_mcap": round(mc, 2),
            "min_seen_mcap": round(mc, 2),
            "target_max_mcap": round(mc * 0.90, 2),
            "abort_mcap": round(mc * 0.65, 2),
            "signal_liq": round(liq, 2),
            "signal_url": str(signal_url or "")[:200],
            "queued_at": round(now, 1),
            "expires_at": round(now + 1800.0, 1),
        }
        self.pending_dip_entries[ca_l] = rec
        self._bump(now)
        if self.is_shadow:
            return rec, "", None
        ch_tag = _CHAIN_TAGS.get(ch, ch.upper())
        txt = (
            f"⏳ <b>DIP WATCH · ${html.escape(sym)}</b> · <code>{ch_tag}</code> · <code>{html.escape(st)}</code>\n"
            f"<blockquote>"
            f"<b>Signal MC</b> <code>{format_usd(mc)}</code> · <b>Target</b> <code>&lt;={format_usd(mc * 0.90)}</code> + <code>+3%</code> bounce\n"
            f"<b>Abort</b> <code>&lt;{format_usd(mc * 0.65)}</code> · <b>TTL</b> <code>30m</code>"
            f"</blockquote>"
        )
        return rec, txt, _dip_watch_markup(ch, ca_raw, str(signal_url or ""))

    def open_meme_position(
        self,
        *,
        chain: str,
        ca: str,
        symbol: str,
        setup: str,
        entry_mcap: float,
        liq_usd: float,
        conviction_tier: str = "buy_05x",
        lead: str = "",
        whales: int = 1,
        signal_url: str = "",
        entry_reason: str = "",
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(
                now,
                "open_meme_position",
                chain=chain,
                ca=ca,
                symbol=symbol,
                setup=setup,
                entry_mcap=entry_mcap,
                liq_usd=liq_usd,
                conviction_tier=conviction_tier,
                lead=lead,
                whales=whales,
                signal_url=signal_url,
                entry_reason=entry_reason,
            )
        if self.paused:
            return None, "", None
        cfg = self.strategy_cfg
        ch = str(chain or "").strip().lower()
        ca_raw = str(ca or "").strip()
        ca_l = ca_raw.lower()
        st = str(setup or "").strip().lower()
        conv = str(conviction_tier or "buy_05x").strip().lower()
        em = float(entry_mcap or 0.0)
        liq = float(liq_usd or 0.0)

        min_liq = float(cfg.get("meme_min_liq") or 25_000.0)
        high_liq = float(cfg.get("meme_high_liq") or 40_000.0)
        if not ca_raw or ch not in MEME_ALLOWED_CHAINS:
            return None, "", None
        if conv == "wait_dip" or st not in MEME_ALLOWED_SETUPS:
            return None, "", None
        if bool(cfg.get("meme_only_1x")) and conv != "buy_1x":
            return None, "", None
        is_l2_probe = bool(ch in MEME_L2_CHAINS and st in MEME_TIER1_SETUPS and 18_000.0 <= liq < min_liq and em >= 45_000.0)
        if em < 45_000.0 or (liq < min_liq and not is_l2_probe):
            return None, "", None
        if st in MEME_HIGH_LIQ_SETUPS and liq < high_liq and conv != "buy_1x":
            return None, "", None

        pf = self._ensure_daily_window("memes", now)
        if pf.get("daily_locked"):
            return None, "", None
        if self._open_count("memes") >= MAX_OPEN_BY_MARKET["memes"]:
            return None, "", None
        same_chain_open = sum(
            1
            for p in self.open_positions.values()
            if isinstance(p, dict) and p.get("market") == "memes" and str(p.get("chain") or "").lower() == ch
        )
        if same_chain_open >= 2:
            return None, "", None
        if any(
            isinstance(p, dict) and p.get("market") == "memes" and str(p.get("ca_low") or "") == ca_l
            for p in self.open_positions.values()
        ):
            return None, "", None
        self._prune_cooldowns(now)
        cd_key = f"m:{ch}:{ca_l}"
        if self._on_cooldown(cd_key, 6 * 3600.0, now):
            return None, "", None

        force_probe_throttle = False
        if st not in MEME_TIER1_SETUPS:
            s_rec = (pf.get("setup_stats") or {}).get(st) if isinstance(pf.get("setup_stats"), dict) else None
            if isinstance(s_rec, dict):
                s_n = int(s_rec.get("n") or 0)
                s_w = int(s_rec.get("wins") or 0)
                s_pnl = float(s_rec.get("pnl_usd") or 0.0)
                if s_n >= 6 and (s_w / s_n) < 0.20 and s_pnl < -3.0:
                    return None, "", None
                if s_n >= 4 and (s_w / s_n) < 0.25 and s_pnl < 0.0:
                    force_probe_throttle = True

        cash = float(pf.get("cash_usd") or 0.0)
        if cash < 2.50:
            return None, "", None
        eq = self.compute_equity("memes")
        is_full = (not is_l2_probe and not force_probe_throttle) and (
            conv == "buy_1x" or (st in ("pre_pump", "whale_solo", "core_whale", "ultra_solo", "clean_swing_solo") and liq >= 35_000.0)
        )
        if is_l2_probe:
            raw_stake = max(2.50, min(8.0, eq * 0.06))
            size_lbl = "0.4×"
        elif is_full:
            raw_stake = max(3.0, min(25.0, eq * float(cfg.get("meme_stake_pct_1x") or 0.15)))
            size_lbl = "1×"
        else:
            raw_stake = max(2.5, min(15.0, eq * float(cfg.get("meme_stake_pct_05x") or 0.08)))
            size_lbl = "0.5×"
        stake = round(min(raw_stake, cash), 2)
        if stake < 2.50:
            return None, "", None

        slip = _meme_slippage_rate(liq, panic=False)
        entry_fee = _meme_leg_fee(ch, stake)
        net_after_fee = max(0.0, stake - entry_fee)
        if net_after_fee <= 0.50:
            return None, "", None
        entry_fill_mc = em * (1.0 + slip)

        pos_id = _short_id("m", f"{ch}:{ca_l}:{int(now)}")
        sym = str(symbol or "TOKEN").strip().lstrip("$")[:24] or "TOKEN"
        pos: dict[str, Any] = {
            "id": pos_id,
            "market": "memes",
            "chain": ch,
            "ca": ca_raw,
            "ca_low": ca_l,
            "symbol": sym,
            "setup": st,
            "conviction": size_lbl,
            "lead": str(lead or "").strip().lstrip("@")[:24],
            "whales": max(1, int(whales or 1)),
            "signal_url": str(signal_url or "")[:200],
            "entry_mcap": round(em, 2),
            "entry_fill_mcap": round(entry_fill_mc, 2),
            "cur_mcap": round(em, 2),
            "peak_mcap": round(em, 2),
            "entry_liq": round(liq, 2),
            "cur_liq": round(liq, 2),
            "peak_liq": round(liq, 2),
            "initial_stake_usd": stake,
            "remaining_stake_usd": round(net_after_fee, 4),
            "remaining_frac": 1.0,
            "realized_pnl_usd": round(-entry_fee, 4),
            "total_fees_usd": round(entry_fee, 4),
            "slippage_usd": round(stake * slip / (1.0 + slip), 4),
            "tp1_taken": False,
            "tp1_hits": 0,
            "sl_hits": 0,
            "w5_hits": 0,
            "opened_at": round(now, 1),
        }
        pf["cash_usd"] = round(max(0.0, cash - stake), 4)
        pf["fees_paid_usd"] = round(float(pf.get("fees_paid_usd") or 0.0) + entry_fee, 4)
        pf["realized_pnl_usd"] = round(float(pf.get("realized_pnl_usd") or 0.0) - entry_fee, 4)
        pf["daily_pnl_usd"] = round(float(pf.get("daily_pnl_usd") or 0.0) - entry_fee, 4)
        self.open_positions[pos_id] = pos
        self.cooldowns[cd_key] = now
        self._bump(now)
        if self.is_shadow:
            return pos, "", None

        ch_tag = _CHAIN_TAGS.get(ch, ch.upper())
        slip_pct = slip * 100.0
        tp1_m_v = float(cfg.get("meme_tp1_mult") or 2.0)
        tp1_f_s = int(round(float(cfg.get("meme_tp1_frac") or 0.50) * 100.0))
        sl_r_v = float(cfg.get("meme_sl_ratio") or 0.78)
        sl_p_s = int(round((1.0 - sl_r_v) * 100.0))
        why_txt = str(entry_reason or "").strip() or f"{st} · {max(1, int(whales or 1))}w" + (f" · @{str(lead).strip().lstrip('@')[:16]}" if lead else "")
        txt = (
            f"🤖 <b>PAPER BUY · ${html.escape(sym)}</b> · <code>{ch_tag}</code> · <code>{html.escape(st)}</code> ({size_lbl})\n"
            f"<blockquote>"
            f"<b>Stake</b> <code>${stake:.2f}</code> · <b>Fill MC</b> <code>{format_usd(entry_fill_mc)}</code> (<code>+{slip_pct:.1f}%</code> slip, fee <code>${entry_fee:.2f}</code>)\n"
            f"<b>Targets</b> SL <code>{format_usd(entry_fill_mc * sl_r_v)}</code> (-{sl_p_s}%) · BE @ <code>{format_usd(entry_fill_mc * 1.35)}</code> · TP1 <code>{format_usd(entry_fill_mc * tp1_m_v)}</code> ({tp1_f_s}%)\n"
            f"<b>Why</b> <i>{html.escape(why_txt[:72])}</i> · <b>Liq</b> <code>{format_usd(liq)}</code> · <b>Cash</b> <code>${float(pf['cash_usd']):.2f}</code>"
            f"</blockquote>"
        )
        return pos, txt, _close_markup(pos)

    def _close_meme_leg(
        self,
        pos: dict[str, Any],
        *,
        frac_of_remaining: float,
        exit_mcap: float,
        cur_liq: float,
        reason: str,
        panic: bool,
        now: float,
        loud: bool,
    ) -> dict[str, Any]:
        ch = str(pos.get("chain") or "solana")
        slip = _meme_slippage_rate(cur_liq or float(pos.get("cur_liq") or 0.0), panic=panic)
        fill_mc = max(0.0, float(exit_mcap or 0.0) * (1.0 - slip))
        ent_fill = max(1.0, float(pos.get("entry_fill_mcap") or pos.get("entry_mcap") or 1.0))
        if cur_liq < 1500.0 and fill_mc > ent_fill * 0.15:
            fill_mc = ent_fill * 0.15
        mult = max(0.0, fill_mc / ent_fill)

        rem_basis = float(pos.get("remaining_stake_usd") or 0.0)
        leg_basis = rem_basis * max(0.0, min(1.0, frac_of_remaining))
        unslipped_mult = max(0.0, float(exit_mcap or 0.0) / ent_fill)
        gross_proceeds = leg_basis * mult
        exit_slip_usd = max(0.0, leg_basis * unslipped_mult - gross_proceeds)
        exit_fee = _meme_leg_fee(ch, gross_proceeds)
        net_proceeds = max(0.0, gross_proceeds - exit_fee)
        leg_pnl = net_proceeds - leg_basis

        pf = self._ensure_daily_window("memes", now)
        pf["cash_usd"] = round(float(pf.get("cash_usd") or 0.0) + net_proceeds, 4)
        pos["remaining_stake_usd"] = round(max(0.0, rem_basis - leg_basis), 4)
        pos["total_fees_usd"] = round(float(pos.get("total_fees_usd") or 0.0) + exit_fee, 4)
        pos["slippage_usd"] = round(float(pos.get("slippage_usd") or 0.0) + exit_slip_usd, 4)
        pos["realized_pnl_usd"] = round(float(pos.get("realized_pnl_usd") or 0.0) + leg_pnl, 4)

        is_full = frac_of_remaining >= 0.999
        final_pnl: float | None = None
        if is_full:
            pos["remaining_frac"] = 0.0
            final_pnl = float(pos["realized_pnl_usd"])
            self.open_positions.pop(str(pos["id"]), None)
            self._record_closed_trade(pos, pnl_usd=final_pnl, reason=reason, now=now)
        else:
            pos["remaining_frac"] = round(float(pos.get("remaining_frac") or 1.0) * (1.0 - frac_of_remaining), 4)
            pos["tp1_taken"] = True

        # Entry fee was already deducted from cash on open and booked into pos["realized_pnl_usd"].
        # Pass leg_pnl - entry_fee share if final? Better: track realized_pnl delta cleanly.
        locked = self._update_portfolio_metrics(
            "memes",
            pnl_delta=leg_pnl,
            fee_delta=exit_fee,
            setup=str(pos.get("setup") or ""),
            final_trade_pnl=final_pnl,
            now=now,
        )
        self._bump(now)

        sym = html.escape(str(pos.get("symbol") or "TOKEN"))
        ch_tag = _CHAIN_TAGS.get(ch, ch.upper())
        eq_now = self.compute_equity("memes")
        init_st = max(0.01, float(pos.get("initial_stake_usd") or 1.0))
        if is_full:
            tot_pnl = float(final_pnl or 0.0)
            tot_roi = (tot_pnl / init_st) * 100.0
            ico = "✅" if tot_pnl >= 0.0 else "🛑"
            txt = (
                f"{ico} <b>PAPER CLOSE · ${sym}</b> · <code>{ch_tag}</code> · <code>{html.escape(reason)}</code>\n"
                f"<blockquote>"
                f"<b>PnL</b> <code>{_fmt_signed_usd(tot_pnl)}</code> (<code>{tot_roi:+.1f}%</code>) · <b>Mult</b> <code>×{mult:.2f}</code>\n"
                f"<b>MC</b> <code>{format_usd(ent_fill)} → {format_usd(fill_mc)}</code> · <b>Memes Eq</b> <code>${eq_now:.2f}</code>"
                f"</blockquote>"
            )
            if locked:
                txt += "\n⚠️ <b>MEMES daily kill-switch (-15%) triggered — new entries paused until 00:00 UTC.</b>"
            return {"text": txt, "reply_markup": _portfolio_only_markup(), "loud": loud, "urgent": True}

        txt = (
            f"✅ <b>PAPER TP1 · ${sym}</b> · <code>{ch_tag}</code> · <b>50% out @ ×{mult:.2f}</b>\n"
            f"<blockquote>"
            f"<b>Locked</b> <code>{_fmt_signed_usd(leg_pnl)}</code> · <b>Returned</b> <code>${net_proceeds:.2f}</code>\n"
            f"<b>MC</b> <code>{format_usd(ent_fill)} → {format_usd(fill_mc)}</code> · <b>Memes Eq</b> <code>${eq_now:.2f}</code>"
            f"</blockquote>"
        )
        return {"text": txt, "reply_markup": _close_markup(pos), "loud": True, "urgent": True}

    def evaluate_meme_tick(
        self,
        *,
        ca: str,
        best_pair: dict[str, Any] | None = None,
        cur_mcap: float = 0.0,
        liq_usd: float = 0.0,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(
                now,
                "evaluate_meme_tick",
                ca=ca,
                best_pair=best_pair,
                cur_mcap=cur_mcap,
                liq_usd=liq_usd,
            )
        ca_l = str(ca or "").strip().lower()
        mc = float(cur_mcap or 0.0)
        liq = float(liq_usd or 0.0)
        if not ca_l or mc <= 0.0:
            return []
        matches = [
            p for p in list(self.open_positions.values())
            if isinstance(p, dict) and p.get("market") == "memes" and str(p.get("ca_low") or "") == ca_l
        ]
        manual_matches = [] if self.is_shadow else [
            p for p in list(self.manual_positions.values())
            if isinstance(p, dict) and str(p.get("ca_low") or "") == ca_l
        ]
        dip_watch = self.pending_dip_entries.get(ca_l)
        if not matches and not manual_matches and not isinstance(dip_watch, dict):
            return []
        cfg = self.strategy_cfg
        tp1_mult = float(cfg.get("meme_tp1_mult") or 2.0)
        tp1_frac = float(cfg.get("meme_tp1_frac") or 0.50)
        sl_ratio = float(cfg.get("meme_sl_ratio") or 0.78)
        w5_ratio = float(cfg.get("meme_weak5m_ratio") or 0.85)
        trail_trig = float(cfg.get("meme_trail_trigger") or 1.50)
        trail_ratio = float(cfg.get("meme_trail_ratio") or 0.78)
        mb_trail = float(cfg.get("meme_moonbag_trail") or 0.75)
        mb_floor = float(cfg.get("meme_moonbag_floor") or 1.05)
        out: list[dict[str, Any]] = []
        for pos in matches:
            pos["cur_mcap"] = round(mc, 2)
            pos["cur_liq"] = round(liq, 2)
            if mc > float(pos.get("peak_mcap") or 0.0):
                pos["peak_mcap"] = round(mc, 2)
            if liq > float(pos.get("peak_liq") or 0.0):
                pos["peak_liq"] = round(liq, 2)
            ent_fill = max(1.0, float(pos.get("entry_fill_mcap") or pos.get("entry_mcap") or 1.0))
            peak_mc = max(mc, float(pos.get("peak_mcap") or ent_fill))
            age_min = max(0.0, (now - float(pos.get("opened_at") or now)) / 60.0)
            tp1_taken = bool(pos.get("tp1_taken"))

            # 1. Rug (instant)
            if (liq > 0.0 and liq < 1500.0) or mc <= ent_fill * 0.12:
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="RUG", panic=True, now=now, loud=True))
                continue

            # 2. TP1 (2-tick confirm, body out)
            if not tp1_taken and mc >= ent_fill * tp1_mult:
                pos["tp1_hits"] = int(pos.get("tp1_hits") or 0) + 1
                if pos["tp1_hits"] >= 2:
                    tp1_lbl = "TP1_2X" if abs(tp1_mult - 2.0) < 0.05 else f"TP1_{tp1_mult:.2g}X"
                    out.append(self._close_meme_leg(pos, frac_of_remaining=tp1_frac, exit_mcap=mc, cur_liq=liq, reason=tp1_lbl, panic=False, now=now, loud=True))
                    continue
            elif not tp1_taken:
                pos["tp1_hits"] = 0

            # 3. 5m time-stop (immediate on deep <=0.80x dump; 2-tick confirm on mild wicks)
            if not tp1_taken and 5.0 <= age_min <= 15.0 and mc <= ent_fill * w5_ratio:
                if mc <= ent_fill * 0.80:
                    out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="WEAK_5M_STOP", panic=False, now=now, loud=False))
                    continue
                pos["w5_hits"] = int(pos.get("w5_hits") or 0) + 1
                if pos["w5_hits"] >= 2:
                    out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="WEAK_5M_STOP", panic=False, now=now, loud=False))
                    continue
            elif not tp1_taken:
                pos["w5_hits"] = 0

            # 4. Hard SL (2-tick confirm)
            if not tp1_taken and mc <= ent_fill * sl_ratio:
                pos["sl_hits"] = int(pos.get("sl_hits") or 0) + 1
                if pos["sl_hits"] >= 2:
                    out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="STOP_LOSS", panic=False, now=now, loud=True))
                    continue
            elif not tp1_taken:
                pos["sl_hits"] = 0

            # 5. Progressive profit protection: BE shield (1.35x -> 1.02x), Trailing peak floor, Moonbag trail
            if tp1_taken and mc <= max(peak_mc * mb_trail, ent_fill * mb_floor):
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="MOONBAG_TRAIL", panic=False, now=now, loud=False))
                continue
            if not tp1_taken and peak_mc >= ent_fill * trail_trig and mc <= max(peak_mc * trail_ratio, ent_fill * 1.12):
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="TRAILING_PEAK", panic=False, now=now, loud=False))
                continue
            if not tp1_taken and peak_mc >= ent_fill * 1.35 and mc <= ent_fill * 1.02:
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="BE_PROTECT", panic=False, now=now, loud=False))
                continue

            # 6. Max hold time-stop
            if (not tp1_taken and age_min >= 24 * 60.0 and mc < ent_fill * 1.25) or age_min >= 72 * 60.0:
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="TIME_STOP", panic=False, now=now, loud=False))
                continue
        # Also update manual sandbox positions (100% isolated from Champion & Arena)
        for mpos in manual_matches:
            mpos["cur_mcap"] = round(mc, 2)
            mpos["cur_liq"] = round(liq, 2)
            if mc > float(mpos.get("peak_mcap") or 0.0):
                mpos["peak_mcap"] = round(mc, 2)
            ent_fm = max(1.0, float(mpos.get("entry_fill_mcap") or mpos.get("entry_mcap") or 1.0))
            if (liq > 0.0 and liq < 1500.0) or mc <= ent_fm * 0.12:
                out.append(self._close_manual_meme_pos(mpos, exit_mcap=mc, cur_liq=liq, reason="RUG", panic=True, now=now))
                continue
            if mc <= ent_fm * sl_ratio:
                mpos["sl_hits"] = int(mpos.get("sl_hits") or 0) + 1
                mpos["tp1_hits"] = 0
                if mpos["sl_hits"] >= 2:
                    out.append(self._close_manual_meme_pos(mpos, exit_mcap=mc, cur_liq=liq, reason="STOP_LOSS", panic=False, now=now))
            elif mc >= ent_fm * tp1_mult:
                mpos["tp1_hits"] = int(mpos.get("tp1_hits") or 0) + 1
                mpos["sl_hits"] = 0
                if mpos["tp1_hits"] >= 2:
                    out.append(self._close_manual_meme_pos(mpos, exit_mcap=mc, cur_liq=liq, reason="TP_TARGET", panic=False, now=now))
            else:
                mpos["sl_hits"] = 0
                mpos["tp1_hits"] = 0
        if isinstance(dip_watch, dict):
            exp_ts = float(dip_watch.get("expires_at") or 0.0)
            sig_mc = float(dip_watch.get("signal_mcap") or 0.0)
            sig_liq = float(dip_watch.get("signal_liq") or 0.0)
            abort_mc = float(dip_watch.get("abort_mcap") or (sig_mc * 0.65))
            if now > exp_ts or sig_mc <= 0.0 or mc < abort_mc or (liq > 0.0 and sig_liq > 0.0 and liq < sig_liq * 0.75):
                self.pending_dip_entries.pop(ca_l, None)
                self._bump(now)
            else:
                prev_min = float(dip_watch.get("min_seen_mcap") or sig_mc)
                if mc < prev_min:
                    dip_watch["min_seen_mcap"] = round(mc, 2)
                    prev_min = mc
                    self._bump(now)
                if (
                    prev_min <= sig_mc * 0.90
                    and mc >= prev_min * 1.03
                    and mc <= sig_mc * 0.96
                    and (sig_liq <= 0.0 or liq >= sig_liq * 0.85)
                ):
                    dw_rec = self.pending_dip_entries.pop(ca_l, None)
                    self._bump(now)
                    if isinstance(dw_rec, dict):
                        dp_pos, dp_txt, dp_kb = self.open_meme_position(
                            chain=str(dw_rec.get("chain") or "solana"),
                            ca=str(dw_rec.get("ca") or ca_l),
                            symbol=str(dw_rec.get("symbol") or "TOKEN"),
                            setup=str(dw_rec.get("setup") or "pre_pump"),
                            entry_mcap=mc,
                            liq_usd=max(liq, sig_liq),
                            conviction_tier="buy_05x",
                            lead=str(dw_rec.get("lead") or ""),
                            whales=int(dw_rec.get("whales") or 1),
                            signal_url=str(dw_rec.get("signal_url") or ""),
                            entry_reason=f"dip fill (-{int(round((1.0 - mc / sig_mc) * 100.0))}% vs signal)",
                            now_ts=now,
                        )
                        if dp_pos is not None and dp_txt and not self.is_shadow:
                            fill_hdr = dp_txt.replace("PAPER BUY", "DIP FILL", 1)
                            out.append({"text": "🎯 " + fill_hdr.lstrip("🤖 "), "reply_markup": dp_kb, "loud": True, "urgent": True})
        return [] if self.is_shadow else out

    def handle_meme_event(
        self,
        *,
        ca: str,
        kind: str,
        detail: str = "",
        cur_mcap: float = 0.0,
        liq_usd: float = 0.0,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(
                now,
                "handle_meme_event",
                ca=ca,
                kind=kind,
                detail=detail,
                cur_mcap=cur_mcap,
                liq_usd=liq_usd,
            )
        ca_l = str(ca or "").strip().lower()
        ev_k = str(kind or "").strip().lower()
        matches = [
            p for p in list(self.open_positions.values())
            if isinstance(p, dict) and p.get("market") == "memes" and str(p.get("ca_low") or "") == ca_l
        ]
        manual_matches = [] if self.is_shadow else [
            p for p in list(self.manual_positions.values())
            if isinstance(p, dict) and str(p.get("ca_low") or "") == ca_l
        ]
        if not matches and not manual_matches:
            return []
        trail_trig = float(self.strategy_cfg.get("meme_trail_trigger") or 1.50)
        out: list[dict[str, Any]] = []
        for pos in matches:
            mc = float(cur_mcap or pos.get("cur_mcap") or pos.get("entry_mcap") or 0.0)
            liq = float(liq_usd or pos.get("cur_liq") or 0.0)
            ent_fill = max(1.0, float(pos.get("entry_fill_mcap") or pos.get("entry_mcap") or 1.0))
            peak_mc = max(mc, float(pos.get("peak_mcap") or ent_fill))
            tp1_taken = bool(pos.get("tp1_taken"))

            if ev_k in ("lp_drain", "dev_dump"):
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason=ev_k.upper(), panic=True, now=now, loud=True))
            elif ev_k == "weak_5m" and not tp1_taken:
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="WEAK_5M", panic=False, now=now, loud=False))
            elif ev_k == "fading_peak" and peak_mc >= ent_fill * trail_trig:
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="FADING_PEAK", panic=False, now=now, loud=True))
            elif ev_k == "lead_out" and (not tp1_taken or mc < peak_mc * 0.88):
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="LEAD_OUT", panic=False, now=now, loud=True))
        if ev_k in ("lp_drain", "dev_dump"):
            for mpos in manual_matches:
                mm_mc = float(cur_mcap or mpos.get("cur_mcap") or mpos.get("entry_mcap") or 0.0)
                mm_liq = float(liq_usd or mpos.get("cur_liq") or 0.0)
                out.append(self._close_manual_meme_pos(mpos, exit_mcap=mm_mc, cur_liq=mm_liq, reason=ev_k.upper(), panic=True, now=now))
        return [] if self.is_shadow else out

    # ── Hyperliquid entries & exits ───────────────────────────────────────────

    def open_hl_position(
        self,
        *,
        coin: str,
        side: str,
        entry_px: float,
        setup: str,
        notional_usd: float,
        whale_addr: str = "",
        whale_name: str = "",
        signal_url: str = "",
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(
                now,
                "open_hl_position",
                coin=coin,
                side=side,
                entry_px=entry_px,
                setup=setup,
                notional_usd=notional_usd,
                whale_addr=whale_addr,
                whale_name=whale_name,
                signal_url=signal_url,
            )
        if self.paused:
            return None, "", None
        cfg = self.strategy_cfg
        cn = _hl_api_coin(coin)
        disp_cn, hl_badge = _hl_display_coin(cn)
        sd = str(side or "").strip().upper()
        st = str(setup or "").strip().lower()
        ep = float(entry_px or 0.0)
        ntl_sig = float(notional_usd or 0.0)

        if not cn or sd not in ("LONG", "SHORT") or ep <= 0.0:
            return None, "", None
        if st not in HL_ALLOWED_SETUPS:
            return None, "", None
        if st == "whale_open" and (not bool(cfg.get("hl_allow_whale_open", True)) or ntl_sig < 300_000.0):
            return None, "", None
        if st == "whale_add" and (not bool(cfg.get("hl_allow_whale_open", True)) or ntl_sig < 250_000.0):
            return None, "", None
        if st == "whale_flip" and ntl_sig < 250_000.0:
            return None, "", None
        if st in HL_SOLO_FRESH_SETUPS and cn in HL_MAJOR_COINS:
            return None, "", None

        pf = self._ensure_daily_window("hyperliquid", now)
        if pf.get("daily_locked"):
            return None, "", None
        if self._open_count("hyperliquid") >= MAX_OPEN_BY_MARKET["hyperliquid"]:
            return None, "", None
        if ":" in cn:
            hip3_open = sum(
                1
                for p in self.open_positions.values()
                if isinstance(p, dict) and p.get("market") == "hyperliquid" and ":" in str(p.get("coin") or "")
            )
            if hip3_open >= 4:
                return None, "", None
        if any(
            isinstance(p, dict) and p.get("market") == "hyperliquid" and _hl_api_coin(str(p.get("coin") or "")) == cn
            for p in self.open_positions.values()
        ):
            return None, "", None

        self._prune_cooldowns(now)
        cd_key = f"hl:{cn}:{sd}"
        if self._on_cooldown(cd_key, 6 * 3600.0, now):
            return None, "", None

        cash = float(pf.get("cash_usd") or 0.0)
        if cash < 3.50:
            return None, "", None
        eq = self.compute_equity("hyperliquid")
        if st in ("whale_cluster", "fresh_cluster", "whale_flip") or ntl_sig >= 1_500_000.0:
            margin_pct = 0.12
        elif st in ("fresh_insider", "dormant_insider", "armed_fresh") or (st == "whale_open" and ntl_sig >= 500_000.0):
            margin_pct = 0.10
        else:
            margin_pct = 0.075
        margin = round(min(max(3.50, min(25.0, eq * margin_pct)), cash), 2)
        if margin < 3.50:
            return None, "", None

        lev = float(cfg.get("hl_lev") or 2.0)
        notional = round(margin * lev, 2)
        entry_fee = _hl_leg_fee(notional)
        slip = 0.001
        fill_px = ep * (1.0 + slip) if sd == "LONG" else ep * (1.0 - slip)

        pos_id = f"hl_{cn.replace(':', '_').lower()}_{sd.lower()}"
        pos: dict[str, Any] = {
            "id": pos_id,
            "market": "hyperliquid",
            "coin": cn,
            "symbol": disp_cn,
            "side": sd,
            "setup": st,
            "lev": lev,
            "entry_px": ep,
            "entry_fill_px": fill_px,
            "cur_px": ep,
            "peak_move_pct": 0.0,
            "whale_addr": str(whale_addr or "").strip().lower(),
            "whale_name": str(whale_name or "")[:24],
            "signal_url": str(signal_url or "")[:200],
            "initial_stake_usd": margin,
            "remaining_stake_usd": margin,
            "remaining_frac": 1.0,
            "realized_pnl_usd": round(-entry_fee, 4),
            "total_fees_usd": round(entry_fee, 4),
            "slippage_usd": round(notional * slip, 4),
            "tp1_taken": False,
            "opened_at": round(now, 1),
        }
        pf["cash_usd"] = round(max(0.0, cash - margin - entry_fee), 4)
        pf["fees_paid_usd"] = round(float(pf.get("fees_paid_usd") or 0.0) + entry_fee, 4)
        pf["realized_pnl_usd"] = round(float(pf.get("realized_pnl_usd") or 0.0) - entry_fee, 4)
        pf["daily_pnl_usd"] = round(float(pf.get("daily_pnl_usd") or 0.0) - entry_fee, 4)
        self.open_positions[pos_id] = pos
        self.cooldowns[cd_key] = now
        self._bump(now)
        if self.is_shadow:
            return pos, "", None

        ico = "🟢" if sd == "LONG" else "🔴"
        lev_lbl = f"{lev:g}×"
        sl_pct_v = float(cfg.get("hl_sl_pct") or -8.0)
        tp1_pct_v = float(cfg.get("hl_tp1_pct") or 12.0)
        sgn_hl = 1.0 if sd == "LONG" else -1.0
        sl_px_est = fill_px * (1.0 + sgn_hl * (sl_pct_v / 100.0))
        tp1_px_est = fill_px * (1.0 + sgn_hl * (tp1_pct_v / 100.0))
        sl_lbl = f"{sl_pct_v:g}%"
        tp1_lbl = f"+{tp1_pct_v:g}%"
        tp1_f_lbl = f"{int(round(float(cfg.get('hl_tp1_frac') or 0.50) * 100.0))}%"
        why_hl = f"{st} · sig {_fmt_price(ntl_sig) if ntl_sig < 1000 else format_usd(ntl_sig)}" + (f" · {whale_name}" if whale_name else "")
        txt = (
            f"🤖 <b>PAPER {sd} · ${html.escape(disp_cn)}</b> · <code>{hl_badge} {lev_lbl}</code> · <code>{html.escape(st)}</code>\n"
            f"<blockquote>"
            f"{ico} <b>Margin</b> <code>${margin:.2f}</code> (ntl <code>${notional:.2f}</code>) @ <code>{_fmt_price(fill_px)}</code>\n"
            f"<b>Targets</b> SL <code>{_fmt_price(sl_px_est)}</code> ({sl_lbl}) · BE @ +7% · TP1 <code>{_fmt_price(tp1_px_est)}</code> ({tp1_lbl}, {tp1_f_lbl})\n"
            f"<b>Why</b> <i>{html.escape(why_hl[:68])}</i> · <b>Fee</b> <code>${entry_fee:.3f}</code> · <b>Cash</b> <code>${float(pf['cash_usd']):.2f}</code>"
            f"</blockquote>"
        )
        return pos, txt, _close_markup(pos)

    def _close_hl_leg(
        self,
        pos: dict[str, Any],
        *,
        frac_of_remaining: float,
        exit_px: float,
        reason: str,
        now: float,
        loud: bool,
    ) -> dict[str, Any]:
        sd = str(pos.get("side") or "LONG").upper()
        lev = float(pos.get("lev") or 2.0)
        slip = 0.001
        fill_px = exit_px * (1.0 - slip) if sd == "LONG" else exit_px * (1.0 + slip)
        ent_fill = max(1e-12, float(pos.get("entry_fill_px") or pos.get("entry_px") or 1.0))
        sgn = 1.0 if sd == "LONG" else -1.0
        move_frac = ((fill_px - ent_fill) / ent_fill) * sgn

        rem_margin = float(pos.get("remaining_stake_usd") or 0.0)
        leg_margin = rem_margin * max(0.0, min(1.0, frac_of_remaining))
        leg_notional = leg_margin * lev
        gross_pnl = leg_notional * move_frac
        exit_slip_usd = leg_notional * slip
        exit_fee = _hl_leg_fee(leg_notional)
        net_pnl = gross_pnl - exit_fee
        returned = max(0.0, leg_margin + net_pnl)

        pf = self._ensure_daily_window("hyperliquid", now)
        pf["cash_usd"] = round(float(pf.get("cash_usd") or 0.0) + returned, 4)
        pos["remaining_stake_usd"] = round(max(0.0, rem_margin - leg_margin), 4)
        pos["total_fees_usd"] = round(float(pos.get("total_fees_usd") or 0.0) + exit_fee, 4)
        pos["slippage_usd"] = round(float(pos.get("slippage_usd") or 0.0) + exit_slip_usd, 4)
        pos["realized_pnl_usd"] = round(float(pos.get("realized_pnl_usd") or 0.0) + net_pnl, 4)

        is_full = frac_of_remaining >= 0.999
        final_pnl: float | None = None
        if is_full:
            pos["remaining_frac"] = 0.0
            final_pnl = float(pos["realized_pnl_usd"])
            self.open_positions.pop(str(pos["id"]), None)
            self._record_closed_trade(pos, pnl_usd=final_pnl, reason=reason, now=now)
        else:
            pos["remaining_frac"] = round(float(pos.get("remaining_frac") or 1.0) * (1.0 - frac_of_remaining), 4)
            pos["tp1_taken"] = True

        locked = self._update_portfolio_metrics(
            "hyperliquid",
            pnl_delta=net_pnl,
            fee_delta=exit_fee,
            setup=str(pos.get("setup") or ""),
            final_trade_pnl=final_pnl,
            now=now,
        )
        self._bump(now)

        disp_cn, hl_badge = _hl_display_coin(str(pos.get("coin") or ""))
        cn = html.escape(disp_cn)
        eq_now = self.compute_equity("hyperliquid")
        init_m = max(0.01, float(pos.get("initial_stake_usd") or 1.0))
        if is_full:
            tot_pnl = float(final_pnl or 0.0)
            tot_roe = (tot_pnl / init_m) * 100.0
            ico = "✅" if tot_pnl >= 0.0 else "🛑"
            txt = (
                f"{ico} <b>PAPER CLOSE · ${cn} {sd}</b> · <code>{hl_badge}</code> · <code>{html.escape(reason)}</code>\n"
                f"<blockquote>"
                f"<b>PnL</b> <code>{_fmt_signed_usd(tot_pnl)}</code> (<code>{tot_roe:+.1f}%</code> ROE) · <b>Move</b> <code>{move_frac * 100.0:+.1f}%</code>\n"
                f"<b>Px</b> <code>{_fmt_price(ent_fill)} → {_fmt_price(fill_px)}</code> · <b>HL Eq</b> <code>${eq_now:.2f}</code>"
                f"</blockquote>"
            )
            if locked:
                txt += "\n⚠️ <b>HL daily kill-switch (-15%) triggered — new entries paused until 00:00 UTC.</b>"
            return {"text": txt, "reply_markup": _portfolio_only_markup(), "loud": loud, "urgent": True}

        txt = (
            f"✅ <b>PAPER TP1 · ${cn} {sd}</b> · <code>{hl_badge}</code> · <b>50% out ({move_frac * 100.0:+.1f}%)</b>\n"
            f"<blockquote>"
            f"<b>Locked</b> <code>{_fmt_signed_usd(net_pnl)}</code> · <b>SL → BE (+0.5%)</b>\n"
            f"<b>Px</b> <code>{_fmt_price(ent_fill)} → {_fmt_price(fill_px)}</code> · <b>HL Eq</b> <code>${eq_now:.2f}</code>"
            f"</blockquote>"
        )
        return {"text": txt, "reply_markup": _close_markup(pos), "loud": True, "urgent": True}

    def evaluate_hl_ticks(
        self,
        mark_prices: dict[str, float],
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(now, "evaluate_hl_ticks", mark_prices=mark_prices)
        if not mark_prices:
            return []
        cfg = self.strategy_cfg
        hl_sl = float(cfg.get("hl_sl_pct") or -8.0)
        hl_tp1 = float(cfg.get("hl_tp1_pct") or 12.0)
        hl_tp1_f = float(cfg.get("hl_tp1_frac") or 0.50)
        hl_be = float(cfg.get("hl_be_pct") or 0.5)
        hl_tp2 = float(cfg.get("hl_tp2_pct") or 35.0)
        hl_tr_trig = float(cfg.get("hl_trail_trigger_pct") or 18.0)
        hl_tr_drop = float(cfg.get("hl_trail_drop_pct") or 5.0)
        norm_marks = {_hl_api_coin(k): float(v or 0.0) for k, v in mark_prices.items()}
        out: list[dict[str, Any]] = []
        for pos in list(self.open_positions.values()):
            if not isinstance(pos, dict) or pos.get("market") != "hyperliquid":
                continue
            cn = _hl_api_coin(str(pos.get("coin") or ""))
            mk = float(norm_marks.get(cn) or 0.0)
            if mk <= 0.0:
                continue
            pos["cur_px"] = mk
            ent_fill = max(1e-12, float(pos.get("entry_fill_px") or pos.get("entry_px") or 1.0))
            sgn = 1.0 if str(pos.get("side") or "LONG").upper() == "LONG" else -1.0
            move_pct = ((mk - ent_fill) / ent_fill) * sgn * 100.0
            if move_pct > float(pos.get("peak_move_pct") or 0.0):
                pos["peak_move_pct"] = round(move_pct, 3)
            peak_mv = float(pos.get("peak_move_pct") or 0.0)
            tp1_taken = bool(pos.get("tp1_taken"))
            age_hr = max(0.0, (now - float(pos.get("opened_at") or now)) / 3600.0)

            if not tp1_taken and move_pct <= hl_sl:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_SL", now=now, loud=True))
                continue
            if not tp1_taken and peak_mv >= 7.0 and move_pct <= hl_be:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_BE_PROTECT", now=now, loud=False))
                continue
            if tp1_taken and move_pct <= hl_be:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_BE_STOP", now=now, loud=False))
                continue
            if not tp1_taken and move_pct >= hl_tp1:
                out.append(self._close_hl_leg(pos, frac_of_remaining=hl_tp1_f, exit_px=mk, reason="HL_TP1", now=now, loud=True))
                continue
            if move_pct >= hl_tp2:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_TP2", now=now, loud=True))
                continue
            if peak_mv >= hl_tr_trig and move_pct <= peak_mv - hl_tr_drop:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_TRAIL", now=now, loud=False))
                continue
            if (
                (age_hr >= 18.0 and not tp1_taken and move_pct <= 0.0)
                or (age_hr >= 24.0 and not tp1_taken and move_pct <= 1.0)
                or (age_hr >= 48.0 and abs(move_pct) < 4.0)
            ):
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_TIME_STOP", now=now, loud=False))
                continue
        return [] if self.is_shadow else out

    def handle_hl_whale_close(
        self,
        *,
        addr: str,
        coin: str,
        exit_px: float = 0.0,
        reason: str = "WHALE_CLOSED",
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(
                now,
                "handle_hl_whale_close",
                addr=addr,
                coin=coin,
                exit_px=exit_px,
                reason=reason,
            )
        addr_l = str(addr or "").strip().lower()
        cn = _hl_api_coin(coin)
        out: list[dict[str, Any]] = []
        for pos in list(self.open_positions.values()):
            if not isinstance(pos, dict) or pos.get("market") != "hyperliquid":
                continue
            if _hl_api_coin(str(pos.get("coin") or "")) != cn:
                continue
            w_addr = str(pos.get("whale_addr") or "").lower()
            is_solo = "cluster" not in str(pos.get("setup") or "").lower()
            if (w_addr and addr_l and w_addr == addr_l) or (is_solo and not w_addr):
                px = float(exit_px or pos.get("cur_px") or pos.get("entry_px") or 0.0)
                if px > 0.0:
                    out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=px, reason=reason, now=now, loud=True))
        return [] if self.is_shadow else out

    # ── Polymarket entries & exits ────────────────────────────────────────────

    def open_pm_position(
        self,
        *,
        cond_id: str,
        token_id: str,
        outcome: str,
        entry_px: float,
        kind: str,
        bet_usd: float,
        title: str,
        slug: str = "",
        wallet: str = "",
        trader_name: str = "",
        signal_url: str = "",
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(
                now,
                "open_pm_position",
                cond_id=cond_id,
                token_id=token_id,
                outcome=outcome,
                entry_px=entry_px,
                kind=kind,
                bet_usd=bet_usd,
                title=title,
                slug=slug,
                wallet=wallet,
                trader_name=trader_name,
                signal_url=signal_url,
            )
        if self.paused:
            return None, "", None
        cfg = self.strategy_cfg
        cid = str(cond_id or "").strip()
        out_lbl = str(outcome or "Yes").strip()
        out_l = out_lbl.lower()
        knd = str(kind or "").strip().lower()
        ep = float(entry_px or 0.0)
        b_usd = float(bet_usd or 0.0)

        allowed_pm = {str(x).lower() for x in (cfg.get("pm_allowed_kinds") or PM_ALLOWED_KINDS)}
        min_odds = float(cfg.get("pm_min_odds") or 0.10)
        max_odds = float(cfg.get("pm_max_odds") or 0.85)
        if not cid or knd not in allowed_pm:
            return None, "", None
        if ep < min_odds or ep > max_odds:
            return None, "", None
        if knd in ("shark", "conviction") and b_usd < 10_000.0:
            return None, "", None
        if knd == "big_pos" and (b_usd < 15_000.0 or ep > 0.75):
            return None, "", None

        pf = self._ensure_daily_window("polymarket", now)
        if pf.get("daily_locked"):
            return None, "", None
        if self._open_count("polymarket") >= MAX_OPEN_BY_MARKET["polymarket"]:
            return None, "", None
        if any(
            isinstance(p, dict)
            and p.get("market") == "polymarket"
            and str(p.get("cond_id") or "") == cid
            for p in self.open_positions.values()
        ):
            return None, "", None

        self._prune_cooldowns(now)
        cd_key = f"pm:{cid}:{out_l}"
        if self._on_cooldown(cd_key, 12 * 3600.0, now):
            return None, "", None

        cash = float(pf.get("cash_usd") or 0.0)
        if cash < 3.0:
            return None, "", None
        eq = self.compute_equity("polymarket")
        if knd in ("resonance", "niche_sniper") and 0.20 <= ep <= 0.65:
            pm_pct = 0.18
        elif knd == "big_pos" or ep < 0.20 or ep > 0.70:
            pm_pct = 0.12
        else:
            pm_pct = 0.15
        stake = round(min(max(3.0, min(25.0, eq * pm_pct)), cash), 2)
        if stake < 3.0:
            return None, "", None

        fill_px = min(0.95, ep + 0.015)
        shares = stake / fill_px
        pos_id = _short_id("pm", f"{cid}:{out_l}:{int(now)}")
        clean_title = str(title or "Market").strip()[:80]
        pos: dict[str, Any] = {
            "id": pos_id,
            "market": "polymarket",
            "cond_id": cid,
            "token_id": str(token_id or ""),
            "outcome": out_lbl,
            "symbol": f"{out_lbl[:6].upper()} {clean_title[:16]}",
            "title": clean_title,
            "slug": str(slug or ""),
            "setup": knd,
            "wallet": str(wallet or "").strip().lower(),
            "trader_name": str(trader_name or "")[:24],
            "signal_url": str(signal_url or "")[:200],
            "entry_px": round(ep, 4),
            "entry_fill_px": round(fill_px, 4),
            "cur_px": round(ep, 4),
            "initial_stake_usd": stake,
            "remaining_stake_usd": stake,
            "remaining_shares": round(shares, 6),
            "remaining_frac": 1.0,
            "realized_pnl_usd": 0.0,
            "total_fees_usd": 0.0,
            "slippage_usd": round(stake * max(0.0, fill_px - ep) / max(fill_px, 0.01), 4),
            "opened_at": round(now, 1),
        }
        pf["cash_usd"] = round(max(0.0, cash - stake), 4)
        self.open_positions[pos_id] = pos
        self.cooldowns[cd_key] = now
        self._bump(now)
        if self.is_shadow:
            return pos, "", None

        tp_c_lbl = int(round(float(cfg.get("pm_tp_cents") or 0.15) * 100.0))
        sl_c_lbl = int(round(float(cfg.get("pm_sl_cents") or 0.12) * 100.0))
        txt = (
            f"🤖 <b>PAPER BET · {html.escape(out_lbl.upper())}</b> · <code>PM</code> · <code>{html.escape(knd)}</code>\n"
            f"<b>{html.escape(clean_title)}</b>\n"
            f"<blockquote>"
            f"<b>Stake</b> <code>${stake:.2f}</code> @ <code>{int(round(fill_px * 100.0))}¢</code> (<code>+1.5¢</code> spread) · <b>Shares</b> <code>{shares:.2f}</code>\n"
            f"<b>Cash</b> <code>${float(pf['cash_usd']):.2f}</code> · <i>Rules: TP +{tp_c_lbl}¢ · SL -{sl_c_lbl}¢ · SNIPER OUT</i>"
            f"</blockquote>"
        )
        return pos, txt, _close_markup(pos)

    def _close_pm_position(
        self,
        pos: dict[str, Any],
        *,
        exit_px: float,
        reason: str,
        resolved: bool,
        now: float,
        loud: bool,
    ) -> dict[str, Any]:
        if resolved:
            fill_px = 1.0 if exit_px >= 0.5 else 0.0
            exit_slip_usd = 0.0
        else:
            fill_px = max(0.01, min(0.99, float(exit_px or 0.0) - 0.015))
            exit_slip_usd = max(0.0, float(pos.get("remaining_shares") or 0.0) * max(0.0, float(exit_px or 0.0) - fill_px))
        shares = float(pos.get("remaining_shares") or 0.0)
        basis = float(pos.get("remaining_stake_usd") or 0.0)
        proceeds = max(0.0, shares * fill_px)
        pnl = proceeds - basis

        pf = self._ensure_daily_window("polymarket", now)
        pf["cash_usd"] = round(float(pf.get("cash_usd") or 0.0) + proceeds, 4)
        pos["remaining_shares"] = 0.0
        pos["remaining_stake_usd"] = 0.0
        pos["remaining_frac"] = 0.0
        pos["slippage_usd"] = round(float(pos.get("slippage_usd") or 0.0) + exit_slip_usd, 4)
        pos["realized_pnl_usd"] = round(pnl, 4)

        self.open_positions.pop(str(pos["id"]), None)
        self._record_closed_trade(pos, pnl_usd=pnl, reason=reason, now=now)
        locked = self._update_portfolio_metrics(
            "polymarket",
            pnl_delta=pnl,
            fee_delta=0.0,
            setup=str(pos.get("setup") or ""),
            final_trade_pnl=pnl,
            now=now,
        )
        self._bump(now)

        eq_now = self.compute_equity("polymarket")
        roi_pct = (pnl / max(0.01, basis)) * 100.0
        ent_c = int(round(float(pos.get("entry_fill_px") or 0.0) * 100.0))
        ex_c = int(round(fill_px * 100.0))
        ico = "✅" if pnl >= 0.0 else "🛑"
        txt = (
            f"{ico} <b>PAPER PM CLOSE · {html.escape(str(pos.get('outcome') or '').upper())}</b> · <code>{html.escape(reason)}</code>\n"
            f"<b>{html.escape(str(pos.get('title') or ''))}</b>\n"
            f"<blockquote>"
            f"<b>PnL</b> <code>{_fmt_signed_usd(pnl)}</code> (<code>{roi_pct:+.1f}%</code>) · <code>{ent_c}¢ → {ex_c}¢</code>\n"
            f"<b>PM Eq</b> <code>${eq_now:.2f}</code>"
            f"</blockquote>"
        )
        if locked:
            txt += "\n⚠️ <b>PM daily kill-switch (-15%) triggered — new entries paused until 00:00 UTC.</b>"
        return {"text": txt, "reply_markup": _portfolio_only_markup(), "loud": loud, "urgent": True}

    def evaluate_pm_tick(
        self,
        *,
        cond_id: str,
        outcome: str,
        cur_px: float,
        resolved_won: bool | None = None,
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(
                now,
                "evaluate_pm_tick",
                cond_id=cond_id,
                outcome=outcome,
                cur_px=cur_px,
                resolved_won=resolved_won,
            )
        cid = str(cond_id or "").strip()
        out_l = str(outcome or "").strip().lower()
        px = float(cur_px or 0.0)
        tp_c = float(self.strategy_cfg.get("pm_tp_cents") or 0.15)
        sl_c = float(self.strategy_cfg.get("pm_sl_cents") or 0.12)
        out: list[dict[str, Any]] = []
        for pos in list(self.open_positions.values()):
            if not isinstance(pos, dict) or pos.get("market") != "polymarket":
                continue
            if str(pos.get("cond_id") or "") != cid or str(pos.get("outcome") or "").lower() != out_l:
                continue
            if resolved_won is not None:
                res_px = 1.0 if resolved_won else 0.0
                res_lbl = "PM_WON" if resolved_won else "PM_LOST"
                out.append(self._close_pm_position(pos, exit_px=res_px, reason=res_lbl, resolved=True, now=now, loud=True))
                continue
            if px <= 0.0 or px >= 1.0:
                continue
            pos["cur_px"] = round(px, 4)
            ent_fill = float(pos.get("entry_fill_px") or pos.get("entry_px") or 0.5)
            if px >= ent_fill + tp_c or px >= 0.92:
                out.append(self._close_pm_position(pos, exit_px=px, reason="PM_TP", resolved=False, now=now, loud=True))
            elif px <= ent_fill - sl_c or px <= 0.04:
                out.append(self._close_pm_position(pos, exit_px=px, reason="PM_SL", resolved=False, now=now, loud=True))
        return [] if self.is_shadow else out

    def handle_pm_sniper_out(
        self,
        *,
        cond_id: str,
        outcome: str,
        sell_px: float,
        trader_name: str = "",
        now_ts: float | None = None,
    ) -> list[dict[str, Any]]:
        now = time.time() if now_ts is None else float(now_ts)
        if not self.is_shadow and self.challengers:
            self._fan_out_shadow(
                now,
                "handle_pm_sniper_out",
                cond_id=cond_id,
                outcome=outcome,
                sell_px=sell_px,
                trader_name=trader_name,
            )
        cid = str(cond_id or "").strip()
        out_l = str(outcome or "").strip().lower()
        out: list[dict[str, Any]] = []
        for pos in list(self.open_positions.values()):
            if not isinstance(pos, dict) or pos.get("market") != "polymarket":
                continue
            if str(pos.get("cond_id") or "") != cid or str(pos.get("outcome") or "").lower() != out_l:
                continue
            px = float(sell_px or pos.get("cur_px") or pos.get("entry_px") or 0.5)
            out.append(self._close_pm_position(pos, exit_px=px, reason="PM_SNIPER_OUT", resolved=False, now=now, loud=True))
        return [] if self.is_shadow else out

    # ── Controls & Persistence ────────────────────────────────────────────────

    def manual_close_position(
        self,
        pos_id: str,
        mark_val: float | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        now = time.time() if now_ts is None else float(now_ts)
        pos_man = self.manual_positions.get(str(pos_id or ""))
        if isinstance(pos_man, dict):
            mc_m = float(mark_val or pos_man.get("cur_mcap") or pos_man.get("entry_mcap") or 0.0)
            liq_m = float(pos_man.get("cur_liq") or pos_man.get("entry_liq") or 0.0)
            return self._close_manual_meme_pos(pos_man, exit_mcap=mc_m, cur_liq=liq_m, reason="MANUAL_CLOSE", panic=False, now=now)
        pos = self.open_positions.get(str(pos_id or ""))
        if not isinstance(pos, dict):
            return None
        mkt = str(pos.get("market") or "")
        if mkt == "memes":
            mc = float(mark_val or pos.get("cur_mcap") or pos.get("entry_mcap") or 0.0)
            liq = float(pos.get("cur_liq") or pos.get("entry_liq") or 0.0)
            return self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="MANUAL_CLOSE", panic=False, now=now, loud=True)
        if mkt == "hyperliquid":
            px = float(mark_val or pos.get("cur_px") or pos.get("entry_px") or 0.0)
            return self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=px, reason="MANUAL_CLOSE", now=now, loud=True)
        if mkt == "polymarket":
            px = float(mark_val or pos.get("cur_px") or pos.get("entry_px") or 0.5)
            return self._close_pm_position(pos, exit_px=px, reason="MANUAL_CLOSE", resolved=False, now=now, loud=True)
        return None

    def toggle_pause(self, now_ts: float | None = None) -> bool:
        now = time.time() if now_ts is None else float(now_ts)
        self.paused = not self.paused
        for child in self.challengers.values():
            child.paused = self.paused
            child._bump(now)
        self._bump(now)
        return self.paused

    def reset_all(self, initial_usd: float = PAPER_INITIAL_USD, now_ts: float | None = None) -> None:
        now = time.time() if now_ts is None else float(now_ts)
        init = round(max(1.0, float(initial_usd or PAPER_INITIAL_USD)), 2)
        self.initial_usd = init
        self.paused = False
        now_day = _utc_day(now)
        self.portfolios = {m: _new_portfolio(init, now_day) for m in PAPER_MARKETS}
        self.open_positions = {}
        self.closed_trades = []
        self.manual_positions = {}
        self.manual_closed_trades = []
        self.pending_dip_entries = {}
        self.cooldowns = {}
        self.last_brief_eq = {}
        self.arena_ready_notified = False
        for child in self.challengers.values():
            child.reset_all(init, now_ts=now)
        self._bump(now)

    def total_equity(self) -> float:
        return round(sum(self.compute_equity(m) for m in PAPER_MARKETS), 2)

    def total_initial(self) -> float:
        return round(
            sum(
                float((self.portfolios.get(m) or {}).get("initial_usd") or self.initial_usd)
                for m in PAPER_MARKETS
            ),
            2,
        )

    def _total_wl_open(self) -> tuple[int, int, int]:
        wins = sum(int((self.portfolios.get(m) or {}).get("wins") or 0) for m in PAPER_MARKETS)
        losses = sum(int((self.portfolios.get(m) or {}).get("losses") or 0) for m in PAPER_MARKETS)
        n_open = len(self.open_positions)
        return wins, losses, n_open

    def export_state(self) -> dict[str, Any]:
        self._prune_cooldowns(time.time())
        payload: dict[str, Any] = {
            "version": self.version,
            "profile_id": self.profile_id,
            "label": self.label,
            "state_ver": int(self.state_ver),
            "updated_ts": round(float(self.updated_ts), 3),
            "paused": bool(self.paused),
            "welcomed": bool(self.welcomed),
            "last_brief_day": str(self.last_brief_day or ""),
            "last_brief_eq": dict(self.last_brief_eq),
            "arena_ready_notified": bool(self.arena_ready_notified),
            "initial_usd": float(self.initial_usd),
            "portfolios": self.portfolios,
            "open_positions": self.open_positions,
            "closed_trades": self.closed_trades[-self._closed_cap :],
            "manual_positions": self.manual_positions,
            "manual_closed_trades": self.manual_closed_trades[-80:],
            "pending_dip_entries": self.pending_dip_entries,
            "cooldowns": self.cooldowns,
        }
        if not self.is_shadow and self.challengers:
            payload["arena"] = {cid: ch.export_state() for cid, ch in self.challengers.items()}
        return payload

    def merge_state(self, cloud: dict[str, Any], *, force: bool = False) -> bool:
        if not isinstance(cloud, dict) or not isinstance(cloud.get("portfolios"), dict):
            return False
        c_ver = int(cloud.get("state_ver") or 0)
        c_ts = float(cloud.get("updated_ts") or 0.0)
        if not force and (c_ver, c_ts) <= (int(self.state_ver), float(self.updated_ts)):
            return False
        self.version = int(cloud.get("version") or 1)
        self.state_ver = c_ver
        self.updated_ts = c_ts
        self.paused = bool(cloud.get("paused"))
        self.welcomed = bool(cloud.get("welcomed"))
        self.last_brief_day = str(cloud.get("last_brief_day") or "")
        raw_lbe = cloud.get("last_brief_eq")
        self.last_brief_eq = {str(k): float(v) for k, v in raw_lbe.items()} if isinstance(raw_lbe, dict) else {}
        self.arena_ready_notified = bool(cloud.get("arena_ready_notified"))
        self.initial_usd = round(max(1.0, float(cloud.get("initial_usd") or PAPER_INITIAL_USD)), 2)
        now_day = _utc_day(time.time())
        pfs: dict[str, dict[str, Any]] = {}
        for m in PAPER_MARKETS:
            raw_pf = cloud["portfolios"].get(m)
            if isinstance(raw_pf, dict):
                base_pf = _new_portfolio(self.initial_usd, now_day)
                base_pf.update(raw_pf)
                pfs[m] = base_pf
            else:
                pfs[m] = _new_portfolio(self.initial_usd, now_day)
        self.portfolios = pfs
        raw_op = cloud.get("open_positions")
        self.open_positions = dict(raw_op) if isinstance(raw_op, dict) else {}
        raw_ct = cloud.get("closed_trades")
        self.closed_trades = list(raw_ct)[-self._closed_cap :] if isinstance(raw_ct, list) else []
        raw_mp = cloud.get("manual_positions")
        self.manual_positions = dict(raw_mp) if isinstance(raw_mp, dict) else {}
        raw_mct = cloud.get("manual_closed_trades")
        self.manual_closed_trades = list(raw_mct)[-80:] if isinstance(raw_mct, list) else []
        raw_pde = cloud.get("pending_dip_entries")
        self.pending_dip_entries = dict(raw_pde) if isinstance(raw_pde, dict) else {}
        raw_cd = cloud.get("cooldowns")
        self.cooldowns = {str(k): float(v) for k, v in raw_cd.items()} if isinstance(raw_cd, dict) else {}
        if not self.is_shadow and isinstance(cloud.get("arena"), dict):
            for cid, ch_snap in cloud["arena"].items():
                child = self.challengers.get(str(cid))
                if child is not None and isinstance(ch_snap, dict):
                    child.merge_state(ch_snap, force=True)
        return True

    def format_dashboard_html(self, now_ts: float | None = None) -> str:
        status_lbl = "⏸ PAUSED" if self.paused else "🟢 ACTIVE"
        lines: list[str] = [
            f"📊 <b>PAPER AUTO-TRADER</b> · <code>${self.initial_usd:.0f} × 3</code> · {status_lbl}",
        ]
        tot_init = 0.0
        tot_eq = 0.0
        for m in PAPER_MARKETS:
            pf = self.portfolios.get(m) or _new_portfolio(self.initial_usd)
            init_u = float(pf.get("initial_usd") or self.initial_usd)
            eq_u = self.compute_equity(m)
            pnl_u = eq_u - init_u
            pnl_pct = (pnl_u / max(1.0, init_u)) * 100.0
            wins = int(pf.get("wins") or 0)
            losses = int(pf.get("losses") or 0)
            n_tr = wins + losses
            wr = (wins / n_tr * 100.0) if n_tr > 0 else 0.0
            gw = float(pf.get("gross_win_usd") or 0.0)
            gl = float(pf.get("gross_loss_usd") or 0.0)
            pf_str = f"{gw / gl:.2f}" if gl > 0.0 else ("∞" if gw > 0.0 else "—")
            fees = float(pf.get("fees_paid_usd") or 0.0)
            n_open = self._open_count(m)
            lock_s = " · 🛑 DAY LOCK" if pf.get("daily_locked") else ""
            tot_init += init_u
            tot_eq += eq_u
            lines.append(
                f"<blockquote>"
                f"<b>{_MARKET_LABELS.get(m, m.upper())}</b> · <code>${eq_u:.2f}</code> (<b>{_fmt_signed_usd(pnl_u)}</b> / <code>{pnl_pct:+.1f}%</code>){lock_s}\n"
                f"<code>{wins}W/{losses}L</code> (<code>{wr:.0f}%</code> WR) · PF <code>{pf_str}</code> · Fees <code>${fees:.2f}</code> · Open <code>{n_open}</code>"
                f"</blockquote>"
            )
        tot_pnl = tot_eq - tot_init
        tot_pct = (tot_pnl / max(1.0, tot_init)) * 100.0
        lines.append(
            f"<b>TOTAL</b> <code>${tot_init:.0f} → ${tot_eq:.2f}</code> (<b>{_fmt_signed_usd(tot_pnl)}</b> / <code>{tot_pct:+.1f}%</code>)"
        )
        if self.open_positions:
            op_lines = []
            for p in list(self.open_positions.values())[:6]:
                if not isinstance(p, dict):
                    continue
                mkt = _MARKET_LABELS.get(str(p.get("market") or ""), "?")
                sym = html.escape(str(p.get("symbol") or "TOKEN")[:16])
                val = self._position_current_value(p)
                bas = max(0.01, float(p.get("remaining_stake_usd") or p.get("initial_stake_usd") or 1.0))
                upct = ((val - bas) / bas) * 100.0
                op_lines.append(f"• <code>{mkt}</code> <b>{sym}</b> <code>${val:.2f}</code> ({upct:+.1f}%)")
            lines.append("<b>Open</b>\n" + "\n".join(op_lines))
        if self.manual_positions:
            mp_lines = []
            for p in list(self.manual_positions.values())[:4]:
                if not isinstance(p, dict):
                    continue
                ch_tag = _CHAIN_TAGS.get(str(p.get("chain") or "").lower(), str(p.get("chain") or "?").upper()[:6])
                sym = html.escape(str(p.get("symbol") or "TOKEN")[:16])
                val = self._position_current_value(p)
                bas = max(0.01, float(p.get("remaining_stake_usd") or p.get("initial_stake_usd") or 1.0))
                upct = ((val - bas) / bas) * 100.0
                mp_lines.append(f"• <code>{html.escape(ch_tag)}</code> <b>{sym}</b> <code>${val:.2f}</code> ({upct:+.1f}%)")
            if mp_lines:
                lines.append("<b>Manual Sandbox</b>\n" + "\n".join(mp_lines))
        if self.pending_dip_entries:
            dw_names = [
                f"${html.escape(str(dw.get('symbol') or 'TOKEN')[:12])}"
                for dw in list(self.pending_dip_entries.values())[:4]
                if isinstance(dw, dict)
            ]
            if dw_names:
                lines.append("⏳ <b>Watching dips:</b> " + ", ".join(dw_names))
        if not self.is_shadow and self.challengers:
            cw, cl, co = self._total_wl_open()
            arena_lines = [
                f"• <b>Champ</b> <code>${tot_eq:.2f}</code> ({_fmt_signed_usd(tot_pnl)}) · <code>{cw}W/{cl}L</code> · Open <code>{co}</code>"
            ]
            for cid, ch in self.challengers.items():
                ce = ch.total_equity()
                cp = ce - ch.total_initial()
                w, l, o = ch._total_wl_open()
                short_lbl = html.escape(str(ch.label or cid)[:14])
                arena_lines.append(
                    f"• <b>{short_lbl}</b> <code>${ce:.2f}</code> ({_fmt_signed_usd(cp)}) · <code>{w}W/{l}L</code> · Open <code>{o}</code>"
                )
            lines.append("⚔️ <b>ARENA</b>\n" + "\n".join(arena_lines))
        lines.append("<i>DM tip: type <code>portfolio</code> or <code>status</code> anytime (0 KV writes).</i>")
        return "\n".join(lines)

    def format_trades_html(self, limit: int = 12) -> str:
        lines: list[str] = [f"📜 <b>RECENT PAPER TRADES</b> · <code>last {limit}</code>"]
        combined = [t for t in (self.closed_trades + self.manual_closed_trades) if isinstance(t, dict)]
        combined.sort(key=lambda t: float(t.get("closed_at") or 0.0))
        items = list(reversed(combined[-max(1, int(limit)) :]))
        if not items:
            lines.append("<blockquote>No closed paper trades yet — waiting for live signals.</blockquote>")
        else:
            rows: list[str] = []
            for tr in items:
                if not isinstance(tr, dict):
                    continue
                t_s = datetime.fromtimestamp(float(tr.get("closed_at") or 0.0), tz=timezone.utc).strftime("%m-%d %H:%M")
                mkt = _MARKET_LABELS.get(str(tr.get("market") or ""), "?")
                sym = html.escape(str(tr.get("symbol") or "TOKEN")[:14])
                pnl = float(tr.get("pnl_usd") or 0.0)
                roi = float(tr.get("roi_pct") or 0.0)
                rsn = html.escape(str(tr.get("reason") or "CLOSE")[:14])
                ico = "🟢" if pnl >= 0.0 else "🔴"
                man_tag = " <code>[M]</code>" if str(tr.get("setup") or "").lower() == "manual_dm" else ""
                jup_s = f" · Jup {float(tr['jup_rt_pct']):.1f}%" if tr.get("jup_rt_pct") is not None else ""
                rows.append(
                    f"{ico} <code>{t_s}</code> <code>{mkt}</code> <b>{sym}</b>{man_tag} · <code>{_fmt_signed_usd(pnl)}</code> (<code>{roi:+.0f}%</code>) · <i>{rsn}</i>{jup_s}"
                )
            lines.append("<blockquote>" + "\n".join(rows) + "</blockquote>")
        return "\n".join(lines)

    def _auto_closed_count(self) -> int:
        return sum(1 for t in self.closed_trades if isinstance(t, dict) and str(t.get("setup") or "").lower() != "manual_dm")

    def format_arena_html(self, min_target: int = 30) -> str:
        lines: list[str] = [f"⚔️ <b>SHADOW ARENA</b> · <code>{self.initial_usd:.0f} × 3</code>"]
        profiles: list[tuple[str, PaperTraderEngine]] = [(self.label or "Champion", self)]
        for cid, ch in self.challengers.items():
            profiles.append((ch.label or cid, ch))
        auto_counts: list[int] = []
        for lbl, eng in profiles:
            ac = eng._auto_closed_count()
            auto_counts.append(ac)
            tot_eq = eng.total_equity()
            tot_pnl = tot_eq - eng.total_initial()
            w, l, o = eng._total_wl_open()
            m_parts = [f"M ${eng.compute_equity('memes'):.1f}", f"HL ${eng.compute_equity('hyperliquid'):.1f}", f"PM ${eng.compute_equity('polymarket'):.1f}"]
            lines.append(
                f"<blockquote>"
                f"<b>{html.escape(str(lbl)[:20])}</b> · <code>${tot_eq:.2f}</code> (<b>{_fmt_signed_usd(tot_pnl)}</b>)\n"
                f"{' · '.join(m_parts)}\n"
                f"<code>{w}W/{l}L</code> · auto <code>{ac}</code> · Open <code>{o}</code>"
                f"</blockquote>"
            )
        prog = min(auto_counts) if auto_counts else 0
        lines.append(f"<b>Tribunal Progress:</b> <code>{prog}/{min_target}</code> auto-trades per profile")
        return "\n".join(lines)

    def should_send_morning_brief(self, now_ts: float | None = None, target_msk_hour: int = 9, max_msk_hour: int = 12) -> bool:
        if not self.welcomed:
            return False
        now = time.time() if now_ts is None else float(now_ts)
        msk_ts = now + 3 * 3600.0
        dt_msk = datetime.fromtimestamp(msk_ts, tz=timezone.utc)
        if not (int(target_msk_hour) <= dt_msk.hour <= int(max_msk_hour)):
            return False
        return dt_msk.strftime("%Y-%m-%d") != str(self.last_brief_day or "")

    def mark_morning_brief_sent(self, now_ts: float | None = None) -> None:
        now = time.time() if now_ts is None else float(now_ts)
        dt_msk = datetime.fromtimestamp(now + 3 * 3600.0, tz=timezone.utc)
        self.last_brief_day = dt_msk.strftime("%Y-%m-%d")
        self.last_brief_eq = {
            **{m: self.compute_equity(m) for m in PAPER_MARKETS},
            "total": self.total_equity(),
        }
        self._bump(now)

    def build_morning_brief_html(
        self,
        stream_health: dict[str, Any] | None = None,
        now_ts: float | None = None,
    ) -> str:
        prev = self.last_brief_eq or {}
        lines: list[str] = ["🌅 <b>HEX // MORNING BRIEF</b>"]
        eq_rows: list[str] = []
        tot_fees = 0.0
        for m in PAPER_MARKETS:
            eq = self.compute_equity(m)
            base = float(prev.get(m) or self.initial_usd)
            delta = eq - base
            tot_fees += float((self.portfolios.get(m) or {}).get("fees_paid_usd") or 0.0)
            eq_rows.append(f"• <b>{_MARKET_LABELS[m]}</b> <code>${eq:.2f}</code> ({_fmt_signed_usd(delta)} / 24h)")
        tot_eq = self.total_equity()
        tot_base = float(prev.get("total") or self.total_initial())
        eq_rows.append(f"<b>TOTAL</b> <code>${tot_eq:.2f}</code> (<b>{_fmt_signed_usd(tot_eq - tot_base)}</b>) · Fees <code>${tot_fees:.2f}</code>")
        lines.append("<blockquote>" + "\n".join(eq_rows) + "</blockquote>")

        if self.challengers:
            standings = [(self.label or "Champ", tot_eq, self._auto_closed_count())]
            for cid, ch in self.challengers.items():
                standings.append((ch.label or cid, ch.total_equity(), ch._auto_closed_count()))
            standings.sort(key=lambda x: -x[1])
            leader_lbl, leader_eq, _ = standings[0]
            prog = min(x[2] for x in standings)
            lines.append(
                f"⚔️ <b>Arena Leader:</b> {html.escape(str(leader_lbl))} (<code>${leader_eq:.2f}</code>) · Tribunal <code>{prog}/30</code>"
            )
        if isinstance(stream_health, dict) and stream_health:
            st_bits = []
            for sname, srec in sorted(stream_health.items()):
                if str(sname) == "fomo_ws" or not isinstance(srec, dict):
                    continue
                ico = "🟢" if srec.get("connected") else "🔴"
                st_bits.append(f"{ico}{html.escape(str(sname).replace('evm_wss:', '').upper())}")
            if st_bits:
                lines.append("<b>Streams:</b> " + " ".join(st_bits))
        return "\n".join(lines)

    def check_arena_ready_alert(self, min_trades: int = 30, now_ts: float | None = None) -> str | None:
        if self.arena_ready_notified or not self.challengers:
            return None
        counts = [self._auto_closed_count()] + [ch._auto_closed_count() for ch in self.challengers.values()]
        if all(c >= int(min_trades) for c in counts):
            self.arena_ready_notified = True
            self._bump(time.time() if now_ts is None else float(now_ts))
            return (
                f"⚖️ <b>ARENA READY FOR TRIBUNAL</b>\n"
                f"<blockquote>All profiles reached <b>{min(counts)}/{min_trades}</b> closed auto-trades. "
                f"Run <code>Quant Lab + 4-Agent Tribunal</code> to crown the winner!</blockquote>"
            )
        return None

    def build_dashboard_keyboard(self, confirm_reset: bool = False, active_tab: str = "overview") -> dict[str, Any]:
        if confirm_reset:
            return {
                "inline_keyboard": [
                    [
                        {"text": "⚠️ Confirm Reset $50", "callback_data": "pp:reset_yes"},
                        {"text": "↩️ Cancel", "callback_data": "pp:reset_cancel"},
                    ]
                ]
            }
        tab = active_tab if active_tab in ("overview", "trades", "arena") else "overview"
        toggle_lbl = "▶️ Resume" if self.paused else "⏸ Pause"
        return {
            "inline_keyboard": [
                [
                    {"text": ("• " if tab == "overview" else "") + "📊 Overview", "callback_data": "pp:tab:overview"},
                    {"text": ("• " if tab == "trades" else "") + "📜 Trades", "callback_data": "pp:tab:trades"},
                    {"text": ("• " if tab == "arena" else "") + "⚔️ Arena", "callback_data": "pp:tab:arena"},
                ],
                [
                    {"text": "🔄 Refresh", "callback_data": f"pp:refresh:{tab}"},
                    {"text": toggle_lbl, "callback_data": "pp:toggle"},
                    {"text": "🗑 Reset $50", "callback_data": "pp:reset"},
                ],
            ]
        }
