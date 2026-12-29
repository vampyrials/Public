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
    "hyperliquid": 3,
    "polymarket": 4,
}
DAILY_LOSS_LIMIT_PCT = 15.0

MEME_ALLOWED_SETUPS: set[str] = {
    "pre_pump",
    "ultra_solo",
    "core_whale",
    "smart_dip_reclaim",
    "midcap_accum",
    "clean_swing_solo",
    "shadow_swing_combo",
    "volume_breakout",
    "whale_solo",
    "god",
    "vip2",
    "combo",
}
MEME_HIGH_LIQ_SETUPS: set[str] = {"combo", "god", "pinned_vip_solo"}
MEME_ALLOWED_CHAINS: set[str] = {"solana", "base", "bsc"}

HL_ALLOWED_SETUPS: set[str] = {
    "fresh_cluster",
    "fresh_insider",
    "armed_fresh",
    "dormant_insider",
    "whale_cluster",
    "whale_open",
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
}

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
    slug = "sol" if ch == "solana" else ("eth" if ch == "ethereum" else ch)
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
    if ch == "base":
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


def _close_markup(pos: dict[str, Any]) -> dict[str, Any]:
    pos_id = str(pos.get("id") or "")
    mkt = str(pos.get("market") or "")
    row: list[dict[str, str]] = []
    if mkt == "memes":
        row.append({"text": "⚡ GMGN", "url": _gmgn_token_url(str(pos.get("chain") or "solana"), str(pos.get("ca") or ""))})
    elif mkt == "hyperliquid":
        coin = str(pos.get("coin") or "").upper()
        row.append({"text": "HL", "url": f"https://app.hyperliquid.xyz/trade/{quote(coin, safe='')}"})
    elif mkt == "polymarket":
        slug = str(pos.get("slug") or "").strip()
        if slug:
            row.append({"text": "Market", "url": f"https://polymarket.com/event/{quote(slug, safe='')}"})
    if pos_id:
        row.append({"text": "✂️ Close", "callback_data": f"pp:close:{pos_id}"})
    row.append({"text": "📊 Portfolio", "callback_data": "pp:dash"})
    return {"inline_keyboard": [row]}


def _portfolio_only_markup() -> dict[str, Any]:
    return {"inline_keyboard": [[{"text": "📊 Portfolio", "callback_data": "pp:dash"}]]}


class PaperTraderEngine:
    """Autonomous dry-run execution & risk engine ($50 x 3: Memes, HL, PM)."""

    def __init__(self, initial_usd: float = PAPER_INITIAL_USD) -> None:
        self.version = 1
        self.initial_usd = round(max(1.0, float(initial_usd or PAPER_INITIAL_USD)), 2)
        self.state_ver = 0
        self.updated_ts = 0.0
        self.paused = False
        self.welcomed = False
        now_day = _utc_day(time.time())
        self.portfolios: dict[str, dict[str, Any]] = {
            m: _new_portfolio(self.initial_usd, now_day) for m in PAPER_MARKETS
        }
        self.open_positions: dict[str, dict[str, Any]] = {}
        self.closed_trades: list[dict[str, Any]] = []
        self.cooldowns: dict[str, float] = {}

    def _bump(self, now_ts: float) -> None:
        self.state_ver += 1
        self.updated_ts = round(float(now_ts), 3)

    def mark_welcomed(self, now_ts: float | None = None) -> None:
        if not self.welcomed:
            self.welcomed = True
            self._bump(time.time() if now_ts is None else now_ts)

    def _prune_cooldowns(self, now: float) -> None:
        cutoff = now - 24 * 3600.0
        kept = [(k, float(v)) for k, v in self.cooldowns.items() if float(v or 0.0) >= cutoff]
        if len(kept) > 100:
            kept.sort(key=lambda kv: kv[1], reverse=True)
            kept = kept[:100]
        self.cooldowns = dict(kept)

    def _on_cooldown(self, key: str, ttl_sec: float, now: float) -> bool:
        last = float(self.cooldowns.get(key) or 0.0)
        return last > 0.0 and (now - last) < ttl_sec

    def _open_count(self, market: str) -> int:
        return sum(1 for p in self.open_positions.values() if isinstance(p, dict) and p.get("market") == market)

    def has_open_memes(self) -> bool:
        return self._open_count("memes") > 0

    def get_open_meme_targets(self) -> list[tuple[str, str, str]]:
        out: list[tuple[str, str, str]] = []
        seen: set[str] = set()
        for p in self.open_positions.values():
            if not isinstance(p, dict) or p.get("market") != "memes":
                continue
            ca_raw = str(p.get("ca") or "").strip()
            ca_l = ca_raw.lower()
            if not ca_l or ca_l in seen:
                continue
            seen.add(ca_l)
            ch = str(p.get("chain") or "solana").lower()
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
        self.closed_trades.append(
            {
                "id": str(pos.get("id") or ""),
                "market": mkt,
                "symbol": str(pos.get("symbol") or "TOKEN")[:24],
                "setup": str(pos.get("setup") or "")[:24],
                "chain_or_side": ch_or_side,
                "stake_usd": round(init_stake, 2),
                "pnl_usd": round(pnl_usd, 3),
                "roi_pct": round(roi_pct, 1),
                "fees_usd": round(float(pos.get("total_fees_usd") or 0.0), 3),
                "reason": str(reason or "CLOSE")[:24],
                "opened_at": round(float(pos.get("opened_at") or now), 1),
                "closed_at": round(float(now), 1),
            }
        )
        if len(self.closed_trades) > 120:
            self.closed_trades = self.closed_trades[-120:]

    # ── Meme entries ──────────────────────────────────────────────────────────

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
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        now = time.time() if now_ts is None else float(now_ts)
        if self.paused:
            return None, "", None
        ch = str(chain or "").strip().lower()
        ca_raw = str(ca or "").strip()
        ca_l = ca_raw.lower()
        st = str(setup or "").strip().lower()
        conv = str(conviction_tier or "buy_05x").strip().lower()
        em = float(entry_mcap or 0.0)
        liq = float(liq_usd or 0.0)

        if not ca_raw or ch not in MEME_ALLOWED_CHAINS:
            return None, "", None
        if conv == "wait_dip" or st not in MEME_ALLOWED_SETUPS:
            return None, "", None
        if em < 45_000.0 or liq < 25_000.0:
            return None, "", None
        if st in MEME_HIGH_LIQ_SETUPS and liq < 40_000.0 and conv != "buy_1x":
            return None, "", None

        pf = self._ensure_daily_window("memes", now)
        if pf.get("daily_locked"):
            return None, "", None
        if self._open_count("memes") >= MAX_OPEN_BY_MARKET["memes"]:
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

        cash = float(pf.get("cash_usd") or 0.0)
        if cash < 2.50:
            return None, "", None
        eq = self.compute_equity("memes")
        is_full = conv == "buy_1x" or (st in ("pre_pump", "ultra_solo", "core_whale") and liq >= 35_000.0)
        if is_full:
            raw_stake = max(3.0, min(25.0, eq * 0.15))
            size_lbl = "1×"
        else:
            raw_stake = max(2.5, min(15.0, eq * 0.08))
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
        pf["cash_usd"] = round(max(0.0, cash - stake), 4)
        pf["fees_paid_usd"] = round(float(pf.get("fees_paid_usd") or 0.0) + entry_fee, 4)
        pf["realized_pnl_usd"] = round(float(pf.get("realized_pnl_usd") or 0.0) - entry_fee, 4)
        pf["daily_pnl_usd"] = round(float(pf.get("daily_pnl_usd") or 0.0) - entry_fee, 4)
        self.open_positions[pos_id] = pos
        self.cooldowns[cd_key] = now
        self._bump(now)

        ch_tag = _CHAIN_TAGS.get(ch, ch.upper())
        slip_pct = slip * 100.0
        txt = (
            f"🤖 <b>PAPER BUY · ${html.escape(sym)}</b> · <code>{ch_tag}</code> · <code>{html.escape(st)}</code> ({size_lbl})\n"
            f"<blockquote>"
            f"<b>Stake</b> <code>${stake:.2f}</code> · <b>Fill MC</b> <code>{format_usd(entry_fill_mc)}</code> (<code>+{slip_pct:.1f}%</code> slip, fee <code>${entry_fee:.2f}</code>)\n"
            f"<b>Liq</b> <code>{format_usd(liq)}</code> · <b>Cash</b> <code>${float(pf['cash_usd']):.2f}</code>\n"
            f"↳ <i>Rules: 5m -15% · SL -22% · TP1 ×2.0 (50%) · Trail -22% · Lead/LP exit</i>"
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
        gross_proceeds = leg_basis * mult
        exit_fee = _meme_leg_fee(ch, gross_proceeds)
        net_proceeds = max(0.0, gross_proceeds - exit_fee)
        leg_pnl = net_proceeds - leg_basis

        pf = self._ensure_daily_window("memes", now)
        pf["cash_usd"] = round(float(pf.get("cash_usd") or 0.0) + net_proceeds, 4)
        pos["remaining_stake_usd"] = round(max(0.0, rem_basis - leg_basis), 4)
        pos["total_fees_usd"] = round(float(pos.get("total_fees_usd") or 0.0) + exit_fee, 4)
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
        ca_l = str(ca or "").strip().lower()
        mc = float(cur_mcap or 0.0)
        liq = float(liq_usd or 0.0)
        if not ca_l or mc <= 0.0:
            return []
        matches = [
            p for p in list(self.open_positions.values())
            if isinstance(p, dict) and p.get("market") == "memes" and str(p.get("ca_low") or "") == ca_l
        ]
        if not matches:
            return []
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

            # 2. TP1 x2.0 (2-tick confirm, 50% body out)
            if not tp1_taken and mc >= ent_fill * 2.0:
                pos["tp1_hits"] = int(pos.get("tp1_hits") or 0) + 1
                if pos["tp1_hits"] >= 2:
                    out.append(self._close_meme_leg(pos, frac_of_remaining=0.5, exit_mcap=mc, cur_liq=liq, reason="TP1_2X", panic=False, now=now, loud=True))
                    continue
            elif not tp1_taken:
                pos["tp1_hits"] = 0

            # 3. 5m time-stop
            if not tp1_taken and 5.0 <= age_min <= 15.0 and mc <= ent_fill * 0.85:
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="WEAK_5M_STOP", panic=False, now=now, loud=False))
                continue

            # 4. Hard SL -22% (2-tick confirm)
            if not tp1_taken and mc <= ent_fill * 0.78:
                pos["sl_hits"] = int(pos.get("sl_hits") or 0) + 1
                if pos["sl_hits"] >= 2:
                    out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="STOP_LOSS", panic=False, now=now, loud=True))
                    continue
            elif not tp1_taken:
                pos["sl_hits"] = 0

            # 5. Trailing peak / moonbag trail
            if tp1_taken and mc <= max(peak_mc * 0.75, ent_fill * 1.05):
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="MOONBAG_TRAIL", panic=False, now=now, loud=False))
                continue
            if not tp1_taken and peak_mc >= ent_fill * 1.50 and mc <= peak_mc * 0.78:
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="TRAILING_PEAK", panic=False, now=now, loud=False))
                continue

            # 6. Max hold time-stop
            if (not tp1_taken and age_min >= 24 * 60.0 and mc < ent_fill * 1.25) or age_min >= 72 * 60.0:
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="TIME_STOP", panic=False, now=now, loud=False))
                continue
        return out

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
        ca_l = str(ca or "").strip().lower()
        ev_k = str(kind or "").strip().lower()
        matches = [
            p for p in list(self.open_positions.values())
            if isinstance(p, dict) and p.get("market") == "memes" and str(p.get("ca_low") or "") == ca_l
        ]
        if not matches:
            return []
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
            elif ev_k == "fading_peak" and peak_mc >= ent_fill * 1.50:
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="FADING_PEAK", panic=False, now=now, loud=True))
            elif ev_k == "lead_out" and (not tp1_taken or mc < peak_mc * 0.88):
                out.append(self._close_meme_leg(pos, frac_of_remaining=1.0, exit_mcap=mc, cur_liq=liq, reason="LEAD_OUT", panic=False, now=now, loud=True))
        return out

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
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        now = time.time() if now_ts is None else float(now_ts)
        if self.paused:
            return None, "", None
        cn = str(coin or "").strip().upper()
        sd = str(side or "").strip().upper()
        st = str(setup or "").strip().lower()
        ep = float(entry_px or 0.0)
        ntl_sig = float(notional_usd or 0.0)

        if not cn or sd not in ("LONG", "SHORT") or ep <= 0.0:
            return None, "", None
        if st not in HL_ALLOWED_SETUPS:
            return None, "", None
        if st == "whale_open" and ntl_sig < 500_000.0:
            return None, "", None
        if st in HL_SOLO_FRESH_SETUPS and cn in HL_MAJOR_COINS:
            return None, "", None

        pf = self._ensure_daily_window("hyperliquid", now)
        if pf.get("daily_locked"):
            return None, "", None
        if self._open_count("hyperliquid") >= MAX_OPEN_BY_MARKET["hyperliquid"]:
            return None, "", None
        if any(
            isinstance(p, dict) and p.get("market") == "hyperliquid" and str(p.get("coin") or "").upper() == cn
            for p in self.open_positions.values()
        ):
            return None, "", None

        self._prune_cooldowns(now)
        cd_key = f"hl:{cn}:{sd}"
        if self._on_cooldown(cd_key, 6 * 3600.0, now):
            return None, "", None

        cash = float(pf.get("cash_usd") or 0.0)
        if cash < 5.0:
            return None, "", None
        eq = self.compute_equity("hyperliquid")
        margin = round(min(max(5.0, min(40.0, eq * 0.20)), cash), 2)
        if margin < 5.0:
            return None, "", None

        lev = 2.0
        notional = round(margin * lev, 2)
        entry_fee = _hl_leg_fee(notional)
        slip = 0.001
        fill_px = ep * (1.0 + slip) if sd == "LONG" else ep * (1.0 - slip)

        pos_id = f"hl_{cn.lower()}_{sd.lower()}"
        pos: dict[str, Any] = {
            "id": pos_id,
            "market": "hyperliquid",
            "coin": cn,
            "symbol": cn,
            "side": sd,
            "setup": st,
            "lev": lev,
            "entry_px": ep,
            "entry_fill_px": fill_px,
            "cur_px": ep,
            "peak_move_pct": 0.0,
            "whale_addr": str(whale_addr or "").strip().lower(),
            "whale_name": str(whale_name or "")[:24],
            "initial_stake_usd": margin,
            "remaining_stake_usd": margin,
            "remaining_frac": 1.0,
            "realized_pnl_usd": round(-entry_fee, 4),
            "total_fees_usd": round(entry_fee, 4),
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

        ico = "🟢" if sd == "LONG" else "🔴"
        txt = (
            f"🤖 <b>PAPER {sd} · ${html.escape(cn)}</b> · <code>HL 2×</code> · <code>{html.escape(st)}</code>\n"
            f"<blockquote>"
            f"{ico} <b>Margin</b> <code>${margin:.2f}</code> (ntl <code>${notional:.2f}</code>) @ <code>{_fmt_price(fill_px)}</code>\n"
            f"<b>Fee</b> <code>${entry_fee:.3f}</code> · <b>Cash</b> <code>${float(pf['cash_usd']):.2f}</code>\n"
            f"↳ <i>Rules: SL -8% · TP1 +12% (50%, BE +0.5%) · TP2 +35% · Trail -5%</i>"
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
        exit_fee = _hl_leg_fee(leg_notional)
        net_pnl = gross_pnl - exit_fee
        returned = max(0.0, leg_margin + net_pnl)

        pf = self._ensure_daily_window("hyperliquid", now)
        pf["cash_usd"] = round(float(pf.get("cash_usd") or 0.0) + returned, 4)
        pos["remaining_stake_usd"] = round(max(0.0, rem_margin - leg_margin), 4)
        pos["total_fees_usd"] = round(float(pos.get("total_fees_usd") or 0.0) + exit_fee, 4)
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

        cn = html.escape(str(pos.get("coin") or ""))
        eq_now = self.compute_equity("hyperliquid")
        init_m = max(0.01, float(pos.get("initial_stake_usd") or 1.0))
        if is_full:
            tot_pnl = float(final_pnl or 0.0)
            tot_roe = (tot_pnl / init_m) * 100.0
            ico = "✅" if tot_pnl >= 0.0 else "🛑"
            txt = (
                f"{ico} <b>PAPER CLOSE · ${cn} {sd}</b> · <code>HL</code> · <code>{html.escape(reason)}</code>\n"
                f"<blockquote>"
                f"<b>PnL</b> <code>{_fmt_signed_usd(tot_pnl)}</code> (<code>{tot_roe:+.1f}%</code> ROE) · <b>Move</b> <code>{move_frac * 100.0:+.1f}%</code>\n"
                f"<b>Px</b> <code>{_fmt_price(ent_fill)} → {_fmt_price(fill_px)}</code> · <b>HL Eq</b> <code>${eq_now:.2f}</code>"
                f"</blockquote>"
            )
            if locked:
                txt += "\n⚠️ <b>HL daily kill-switch (-15%) triggered — new entries paused until 00:00 UTC.</b>"
            return {"text": txt, "reply_markup": _portfolio_only_markup(), "loud": loud, "urgent": True}

        txt = (
            f"✅ <b>PAPER TP1 · ${cn} {sd}</b> · <code>HL</code> · <b>50% out ({move_frac * 100.0:+.1f}%)</b>\n"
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
        if not mark_prices:
            return []
        out: list[dict[str, Any]] = []
        for pos in list(self.open_positions.values()):
            if not isinstance(pos, dict) or pos.get("market") != "hyperliquid":
                continue
            cn = str(pos.get("coin") or "").upper()
            mk = float(mark_prices.get(cn) or 0.0)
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

            if not tp1_taken and move_pct <= -8.0:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_SL", now=now, loud=True))
                continue
            if tp1_taken and move_pct <= 0.5:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_BE_STOP", now=now, loud=False))
                continue
            if not tp1_taken and move_pct >= 12.0:
                out.append(self._close_hl_leg(pos, frac_of_remaining=0.5, exit_px=mk, reason="HL_TP1", now=now, loud=True))
                continue
            if move_pct >= 35.0:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_TP2", now=now, loud=True))
                continue
            if peak_mv >= 18.0 and move_pct <= peak_mv - 5.0:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_TRAIL", now=now, loud=False))
                continue
            if age_hr >= 48.0 and abs(move_pct) < 4.0:
                out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=mk, reason="HL_TIME_STOP", now=now, loud=False))
                continue
        return out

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
        addr_l = str(addr or "").strip().lower()
        cn = str(coin or "").strip().upper()
        out: list[dict[str, Any]] = []
        for pos in list(self.open_positions.values()):
            if not isinstance(pos, dict) or pos.get("market") != "hyperliquid":
                continue
            if str(pos.get("coin") or "").upper() != cn:
                continue
            w_addr = str(pos.get("whale_addr") or "").lower()
            is_solo = "cluster" not in str(pos.get("setup") or "").lower()
            if (w_addr and addr_l and w_addr == addr_l) or (is_solo and not w_addr):
                px = float(exit_px or pos.get("cur_px") or pos.get("entry_px") or 0.0)
                if px > 0.0:
                    out.append(self._close_hl_leg(pos, frac_of_remaining=1.0, exit_px=px, reason=reason, now=now, loud=True))
        return out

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
        now_ts: float | None = None,
    ) -> tuple[dict[str, Any] | None, str, dict[str, Any] | None]:
        now = time.time() if now_ts is None else float(now_ts)
        if self.paused:
            return None, "", None
        cid = str(cond_id or "").strip()
        out_lbl = str(outcome or "Yes").strip()
        out_l = out_lbl.lower()
        knd = str(kind or "").strip().lower()
        ep = float(entry_px or 0.0)
        b_usd = float(bet_usd or 0.0)

        if not cid or knd not in PM_ALLOWED_KINDS:
            return None, "", None
        if ep < 0.10 or ep > 0.85:
            return None, "", None
        if knd in ("shark", "conviction") and b_usd < 15_000.0:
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
            and str(p.get("outcome") or "").lower() == out_l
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
        stake = round(min(max(3.0, min(25.0, eq * 0.16)), cash), 2)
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
            "entry_px": round(ep, 4),
            "entry_fill_px": round(fill_px, 4),
            "cur_px": round(ep, 4),
            "initial_stake_usd": stake,
            "remaining_stake_usd": stake,
            "remaining_shares": round(shares, 6),
            "remaining_frac": 1.0,
            "realized_pnl_usd": 0.0,
            "total_fees_usd": 0.0,
            "opened_at": round(now, 1),
        }
        pf["cash_usd"] = round(max(0.0, cash - stake), 4)
        self.open_positions[pos_id] = pos
        self.cooldowns[cd_key] = now
        self._bump(now)

        txt = (
            f"🤖 <b>PAPER BET · {html.escape(out_lbl.upper())}</b> · <code>PM</code> · <code>{html.escape(knd)}</code>\n"
            f"<b>{html.escape(clean_title)}</b>\n"
            f"<blockquote>"
            f"<b>Stake</b> <code>${stake:.2f}</code> @ <code>{int(round(fill_px * 100.0))}¢</code> (<code>+1.5¢</code> spread) · <b>Shares</b> <code>{shares:.2f}</code>\n"
            f"<b>Cash</b> <code>${float(pf['cash_usd']):.2f}</code> · <i>Rules: TP +15¢ · SL -12¢ · SNIPER OUT</i>"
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
        else:
            fill_px = max(0.01, min(0.99, float(exit_px or 0.0) - 0.015))
        shares = float(pos.get("remaining_shares") or 0.0)
        basis = float(pos.get("remaining_stake_usd") or 0.0)
        proceeds = max(0.0, shares * fill_px)
        pnl = proceeds - basis

        pf = self._ensure_daily_window("polymarket", now)
        pf["cash_usd"] = round(float(pf.get("cash_usd") or 0.0) + proceeds, 4)
        pos["remaining_shares"] = 0.0
        pos["remaining_stake_usd"] = 0.0
        pos["remaining_frac"] = 0.0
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
        cid = str(cond_id or "").strip()
        out_l = str(outcome or "").strip().lower()
        px = float(cur_px or 0.0)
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
            if px >= ent_fill + 0.15 or px >= 0.92:
                out.append(self._close_pm_position(pos, exit_px=px, reason="PM_TP", resolved=False, now=now, loud=True))
            elif px <= ent_fill - 0.12 or px <= 0.04:
                out.append(self._close_pm_position(pos, exit_px=px, reason="PM_SL", resolved=False, now=now, loud=True))
        return out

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
        return out

    # ── Controls & Persistence ────────────────────────────────────────────────

    def manual_close_position(
        self,
        pos_id: str,
        mark_val: float | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        now = time.time() if now_ts is None else float(now_ts)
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
        self.paused = not self.paused
        self._bump(time.time() if now_ts is None else now_ts)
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
        self.cooldowns = {}
        self._bump(now)

    def export_state(self) -> dict[str, Any]:
        self._prune_cooldowns(time.time())
        return {
            "version": self.version,
            "state_ver": int(self.state_ver),
            "updated_ts": round(float(self.updated_ts), 3),
            "paused": bool(self.paused),
            "welcomed": bool(self.welcomed),
            "initial_usd": float(self.initial_usd),
            "portfolios": self.portfolios,
            "open_positions": self.open_positions,
            "closed_trades": self.closed_trades[-120:],
            "cooldowns": self.cooldowns,
        }

    def merge_state(self, cloud: dict[str, Any]) -> bool:
        if not isinstance(cloud, dict) or not isinstance(cloud.get("portfolios"), dict):
            return False
        c_ver = int(cloud.get("state_ver") or 0)
        c_ts = float(cloud.get("updated_ts") or 0.0)
        if (c_ver, c_ts) <= (int(self.state_ver), float(self.updated_ts)):
            return False
        self.version = int(cloud.get("version") or 1)
        self.state_ver = c_ver
        self.updated_ts = c_ts
        self.paused = bool(cloud.get("paused"))
        self.welcomed = bool(cloud.get("welcomed"))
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
        self.closed_trades = list(raw_ct)[-120:] if isinstance(raw_ct, list) else []
        raw_cd = cloud.get("cooldowns")
        self.cooldowns = {str(k): float(v) for k, v in raw_cd.items()} if isinstance(raw_cd, dict) else {}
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
        lines.append("<i>DM tip: type <code>portfolio</code> anytime for instant stats.</i>")
        return "\n".join(lines)

    def build_dashboard_keyboard(self, confirm_reset: bool = False) -> dict[str, Any]:
        if confirm_reset:
            return {
                "inline_keyboard": [
                    [
                        {"text": "⚠️ Confirm Reset $50", "callback_data": "pp:reset_yes"},
                        {"text": "↩️ Cancel", "callback_data": "pp:reset_cancel"},
                    ]
                ]
            }
        toggle_lbl = "▶️ Resume" if self.paused else "⏸ Pause"
        return {
            "inline_keyboard": [
                [
                    {"text": "🔄 Refresh", "callback_data": "pp:refresh"},
                    {"text": toggle_lbl, "callback_data": "pp:toggle"},
                    {"text": "🗑 Reset $50", "callback_data": "pp:reset"},
                ]
            ]
        }
