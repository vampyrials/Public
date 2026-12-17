from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import time
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import httpx

logger = logging.getLogger("dexscreener-bot")

HL_TOPIC_SLOT = "hyperliquid"
HL_TOPIC_TITLE = "📈 HYPERLIQUID"
PM_TOPIC_SLOT = "polymarket"
PM_TOPIC_TITLE = "🎯 POLYMARKET"

HL_INFO_URL = "https://api.hyperliquid.xyz/info"
HL_LEADERBOARD_URL = "https://stats-data.hyperliquid.xyz/Mainnet/leaderboard"
PM_MARKETS_URL = "https://gamma-api.polymarket.com/markets"

HL_WHALES_INTERVAL_SEC = 90.0
HL_MARKET_INTERVAL_SEC = 300.0
PM_POLL_INTERVAL_SEC = 180.0
HL_LEADERBOARD_TTL_SEC = 12 * 3600.0

HL_WHALE_MIN_ACCOUNT_USD = 250_000.0
HL_WHALE_MIN_MONTH_PNL_USD = 50_000.0
HL_WHALE_MIN_MONTH_ROI = 0.05
HL_WHALE_LIMIT = 25
HL_POS_MIN_USD = 250_000.0
HL_POS_COOLDOWN_SEC = 4 * 3600.0
HL_CONFLUENCE_WINDOW_SEC = 2 * 3600.0

HL_MARKET_MIN_VOL24_USD = 20_000_000.0
HL_MARKET_MIN_OI_USD = 10_000_000.0
HL_EXTREME_FUNDING_APR = 80.0
HL_FUNDING_COOLDOWN_SEC = 8 * 3600.0
HL_OI_SURGE_RATIO = 1.25
HL_OI_SURGE_MIN_DELTA_USD = 10_000_000.0
HL_OI_COOLDOWN_SEC = 6 * 3600.0

PM_MIN_LIQ_USD = 25_000.0
PM_MIN_VOL24_USD = 50_000.0
PM_MIN_PROB_DELTA = 0.12
PM_COOLDOWN_SEC = 4 * 3600.0
PM_REFIRE_DELTA = 0.15

_VALID_EVM_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
_SPORTS_SLUG_PREFIXES = (
    "nba-",
    "nfl-",
    "nhl-",
    "mlb-",
    "epl-",
    "ucl-",
    "atp-",
    "wta-",
    "cs2-",
    "lol-",
    "dota-",
    "val-",
    "ufc-",
    "ncaa-",
    "f1-",
    "mls-",
    "serie-a-",
    "la-liga-",
    "bundesliga-",
    "ligue-1-",
)

SendAlertFn = Callable[..., Awaitable[Any]]


def _fmt_usd(val: float) -> str:
    sign = "-" if val < 0 else ""
    av = abs(float(val or 0.0))
    if av >= 1_000_000_000:
        return f"{sign}${av / 1_000_000_000:.2f}B"
    if av >= 1_000_000:
        return f"{sign}${av / 1_000_000:.2f}M"
    if av >= 1_000:
        return f"{sign}${av / 1_000:.1f}K"
    return f"{sign}${av:.0f}"


def _fmt_price(px: float) -> str:
    p = float(px or 0.0)
    if p <= 0:
        return "—"
    if p >= 1_000:
        return f"${p:,.0f}"
    if p >= 1.0:
        return f"${p:,.2f}"
    if p >= 0.01:
        return f"${p:.4f}"
    return f"${p:.6f}"


def _short_addr(addr: str) -> str:
    s = str(addr or "").strip()
    if len(s) >= 12:
        return f"{s[:6]}…{s[-4:]}"
    return s


def _prob_bar(prob: float, up: bool = True, width: int = 10) -> str:
    p = max(0.0, min(1.0, float(prob or 0.0)))
    filled = max(0, min(width, round(p * width)))
    char = "🟩" if up else "🟥"
    return (char * filled) + ("⬜" * (width - filled))


def _pm_category_badge(question: str, slug: str) -> str:
    hay = f"{question} {slug}".lower()
    if any(k in hay for k in ("bitcoin", "btc", "ethereum", "eth", "solana", "sol", "crypto", "token", "coinbase", "binance", "etf", "hyperliquid", "polymarket")):
        return "🪙 CRYPTO"
    if any(k in hay for k in ("fed", "fomc", "rate", "bps", "inflation", "cpi", "gdp", "recession", "tariff", "treasury", "oil", "gold")):
        return "🏛 MACRO"
    if any(k in hay for k in ("openai", "gpt", "claude", "gemini", "ai", "nvidia", "apple", "tesla", "spacex")):
        return "🤖 TECH"
    return "🌍 WORLD"


def _parse_json_list(val: Any) -> list[Any]:
    if isinstance(val, list):
        return val
    if isinstance(val, str):
        s = val.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            return parsed if isinstance(parsed, list) else []
        except Exception:
            return []
    return []


def _is_sports_market(market: dict[str, Any]) -> bool:
    if market.get("sportsMarketType"):
        return True
    slug = str(market.get("slug") or "").strip().lower()
    if slug.startswith(_SPORTS_SLUG_PREFIXES):
        return True
    evs = market.get("events") or []
    if isinstance(evs, list) and evs and isinstance(evs[0], dict):
        ev_slug = str(evs[0].get("slug") or "").strip().lower()
        if ev_slug.startswith(_SPORTS_SLUG_PREFIXES):
            return True
    return False


def _save_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp_path.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp_path, path)


def _format_end_date(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return "—"
    return s[:10] if len(s) >= 10 else s


class MacroRadarsEngine:
    """
    Autonomous $0-cost Hyperliquid Whale + Extremes Radar and Polymarket Odds Shock Radar.
    Posts directly to dedicated HEX // 00 forum topics with zero cold-start spam.
    """

    def __init__(self, state_path: Path) -> None:
        self.state_path = state_path
        self.hl_whales: list[dict[str, Any]] = []
        self.hl_leaderboard_ts: float = 0.0
        self.hl_whale_positions: dict[str, dict[str, dict[str, Any]]] = {}
        self.hl_recent_opens: dict[str, list[dict[str, Any]]] = {}
        self.hl_oi_snapshots: dict[str, dict[str, Any]] = {}
        self.pm_snapshots: dict[str, dict[str, Any]] = {}
        self.cooldowns: dict[str, float] = {}
        self.pm_last_alert_prob: dict[str, float] = {}

        self._dirty: bool = False
        self._last_save_mono: float = 0.0
        self._last_hl_whales_mono: float = 0.0
        self._last_hl_market_mono: float = 0.0
        self._last_pm_mono: float = 0.0
        self._busy_hl_whales: bool = False
        self._busy_hl_market: bool = False
        self._busy_pm: bool = False

        self.load()

    def load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            self.hl_whales = [w for w in (raw.get("hl_whales") or []) if isinstance(w, dict) and w.get("addr")]
            self.hl_leaderboard_ts = float(raw.get("hl_leaderboard_ts") or 0.0)
            if isinstance(raw.get("hl_whale_positions"), dict):
                self.hl_whale_positions = raw["hl_whale_positions"]
            if isinstance(raw.get("hl_recent_opens"), dict):
                self.hl_recent_opens = raw["hl_recent_opens"]
            if isinstance(raw.get("hl_oi_snapshots"), dict):
                self.hl_oi_snapshots = raw["hl_oi_snapshots"]
            if isinstance(raw.get("pm_snapshots"), dict):
                self.pm_snapshots = raw["pm_snapshots"]
            if isinstance(raw.get("cooldowns"), dict):
                self.cooldowns = {str(k): float(v) for k, v in raw["cooldowns"].items()}
            if isinstance(raw.get("pm_last_alert_prob"), dict):
                self.pm_last_alert_prob = {str(k): float(v) for k, v in raw["pm_last_alert_prob"].items()}
        except Exception as exc:
            logger.warning("Не удалось загрузить %s: %s", self.state_path.name, exc)

    def _prune_state(self, now: float) -> None:
        # Cooldowns >48h
        stale_cd = [k for k, ts in self.cooldowns.items() if (now - float(ts)) > 48 * 3600.0]
        for k in stale_cd:
            self.cooldowns.pop(k, None)

        # Recent opens >2h
        for key in list(self.hl_recent_opens.keys()):
            entries = [e for e in (self.hl_recent_opens.get(key) or []) if (now - float(e.get("ts") or 0)) <= HL_CONFLUENCE_WINDOW_SEC]
            if entries:
                self.hl_recent_opens[key] = entries
            else:
                self.hl_recent_opens.pop(key, None)

        # Prune old PM snapshots (>6h) and cap at 400
        stale_pm = [mid for mid, rec in self.pm_snapshots.items() if (now - float(rec.get("ts") or 0)) > 6 * 3600.0]
        for mid in stale_pm:
            self.pm_snapshots.pop(mid, None)
            self.pm_last_alert_prob.pop(mid, None)
        if len(self.pm_snapshots) > 400:
            ordered = sorted(self.pm_snapshots.items(), key=lambda kv: float(kv[1].get("ts") or 0), reverse=True)
            keep_ids = {k for k, _ in ordered[:400]}
            self.pm_snapshots = {k: v for k, v in ordered[:400]}
            self.pm_last_alert_prob = {k: v for k, v in self.pm_last_alert_prob.items() if k in keep_ids}

    def save(self, force: bool = False) -> None:
        now_m = time.monotonic()
        if not force and not self._dirty:
            return
        if not force and (now_m - self._last_save_mono) < 4.0:
            self._dirty = True
            return
        self._prune_state(time.time())
        payload = {
            "hl_whales": self.hl_whales,
            "hl_leaderboard_ts": self.hl_leaderboard_ts,
            "hl_whale_positions": self.hl_whale_positions,
            "hl_recent_opens": self.hl_recent_opens,
            "hl_oi_snapshots": self.hl_oi_snapshots,
            "pm_snapshots": self.pm_snapshots,
            "cooldowns": self.cooldowns,
            "pm_last_alert_prob": self.pm_last_alert_prob,
        }
        try:
            _save_json_atomic(self.state_path, payload)
            self._dirty = False
            self._last_save_mono = now_m
        except Exception as exc:
            logger.warning("Не удалось сохранить %s: %s", self.state_path.name, exc)

    def flush_if_dirty(self) -> None:
        if self._dirty:
            self.save(force=False)

    def _on_cooldown(self, key: str, ttl_sec: float, now: float) -> bool:
        last = float(self.cooldowns.get(key) or 0.0)
        return last > 0.0 and (now - last) < ttl_sec

    async def _ensure_slot_topic(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        slot: str,
        title: str,
    ) -> bool:
        if not group_ui or not getattr(group_ui, "group_chat_id", ""):
            return True
        topics = getattr(group_ui, "topics", None) or {}
        if slot in topics and topics[slot]:
            return True
        tid = await group_ui.ensure_topic(client, cfg.telegram_bot_token, slot, title)
        if tid:
            try:
                await group_ui.sync_to_github(client)
            except Exception as exc:
                logger.debug("Ошибка sync_to_github после создания топика %s: %s", slot, exc)
            return True
        return False

    async def ensure_topics(self, client: httpx.AsyncClient, cfg: Any, group_ui: Any) -> None:
        await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
        await self._ensure_slot_topic(client, cfg, group_ui, PM_TOPIC_SLOT, PM_TOPIC_TITLE)

    async def _refresh_hl_leaderboard(self, client: httpx.AsyncClient) -> bool:
        try:
            resp = await client.get(HL_LEADERBOARD_URL, timeout=25.0)
            if resp.status_code != 200:
                logger.warning("HL leaderboard HTTP %s", resp.status_code)
                return False
            rows = (resp.json() or {}).get("leaderboardRows") or []
            candidates: list[dict[str, Any]] = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                addr = str(row.get("ethAddress") or "").strip().lower()
                if not _VALID_EVM_RE.match(addr):
                    continue
                try:
                    av = float(row.get("accountValue") or 0.0)
                except (TypeError, ValueError):
                    continue
                if av < HL_WHALE_MIN_ACCOUNT_USD:
                    continue
                wp_map: dict[str, dict[str, float]] = {}
                for item in (row.get("windowPerformances") or []):
                    if isinstance(item, list) and len(item) >= 2 and isinstance(item[1], dict):
                        win_name = str(item[0])
                        m = item[1]
                        try:
                            wp_map[win_name] = {
                                "pnl": float(m.get("pnl") or 0.0),
                                "roi": float(m.get("roi") or 0.0),
                                "vlm": float(m.get("vlm") or 0.0),
                            }
                        except (TypeError, ValueError):
                            continue
                month = wp_map.get("month") or {}
                week = wp_map.get("week") or {}
                m_pnl = float(month.get("pnl") or 0.0)
                m_roi = float(month.get("roi") or 0.0)
                w_pnl = float(week.get("pnl") or 0.0)
                if m_pnl < HL_WHALE_MIN_MONTH_PNL_USD or w_pnl <= 0.0 or m_roi < HL_WHALE_MIN_MONTH_ROI:
                    continue
                raw_name = row.get("displayName")
                name = str(raw_name).strip()[:32] if raw_name else ""
                candidates.append(
                    {
                        "addr": addr,
                        "name": name,
                        "account_value": round(av, 2),
                        "month_pnl": round(m_pnl, 2),
                        "month_roi": round(m_roi, 4),
                        "week_pnl": round(w_pnl, 2),
                    }
                )
            if not candidates:
                return False
            candidates.sort(key=lambda x: x["month_pnl"], reverse=True)
            self.hl_whales = candidates[:HL_WHALE_LIMIT]
            self.hl_leaderboard_ts = time.time()
            self._dirty = True
            self.save(force=True)
            logger.info("📈 HL Leaderboard обновлён: %d активных китов", len(self.hl_whales))
            return True
        except Exception as exc:
            logger.warning("Ошибка обновления HL Leaderboard: %s", exc)
            return False

    async def _poll_hl_whales(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        now = time.time()
        if not self.hl_whales or (now - self.hl_leaderboard_ts) >= HL_LEADERBOARD_TTL_SEC:
            await self._refresh_hl_leaderboard(client)
        if not self.hl_whales:
            return

        sem = asyncio.Semaphore(5)

        async def _fetch_whale(whale: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
            addr = whale["addr"]
            async with sem:
                try:
                    r = await client.post(
                        HL_INFO_URL,
                        json={"type": "clearinghouseState", "user": addr},
                        timeout=10.0,
                    )
                    if r.status_code == 200:
                        data = r.json()
                        return whale, data if isinstance(data, dict) else None
                except Exception:
                    pass
                return whale, None

        results = await asyncio.gather(*(_fetch_whale(w) for w in self.hl_whales))
        active_addrs = {w["addr"] for w in self.hl_whales}
        for stale_addr in [a for a in self.hl_whale_positions if a not in active_addrs]:
            self.hl_whale_positions.pop(stale_addr, None)
            self._dirty = True

        alerts_sent = 0
        for whale, st in results:
            if not st:
                continue
            addr = whale["addr"]
            try:
                margin_av = float((st.get("marginSummary") or {}).get("accountValue") or whale.get("account_value") or 0.0)
            except (TypeError, ValueError):
                margin_av = float(whale.get("account_value") or 0.0)

            curr_positions: dict[str, dict[str, Any]] = {}
            for ap in (st.get("assetPositions") or []):
                if not isinstance(ap, dict):
                    continue
                pos = ap.get("position")
                if not isinstance(pos, dict):
                    continue
                coin = str(pos.get("coin") or "").strip().upper()
                try:
                    szi = float(pos.get("szi") or 0.0)
                except (TypeError, ValueError):
                    continue
                if not coin or szi == 0.0:
                    continue
                side = "LONG" if szi > 0.0 else "SHORT"
                try:
                    notional = abs(float(pos.get("positionValue") or 0.0))
                    entry_px = float(pos.get("entryPx") or 0.0)
                    upnl = float(pos.get("unrealizedPnl") or 0.0)
                except (TypeError, ValueError):
                    continue
                liq_raw = pos.get("liquidationPx")
                try:
                    liq_px = float(liq_raw) if liq_raw not in (None, "") else 0.0
                except (TypeError, ValueError):
                    liq_px = 0.0
                lev_dict = pos.get("leverage") if isinstance(pos.get("leverage"), dict) else {}
                try:
                    lev_val = int(float(lev_dict.get("value") or 0))
                except (TypeError, ValueError):
                    lev_val = 0
                lev_type = str(lev_dict.get("type") or "").lower()

                curr_positions[coin] = {
                    "side": side,
                    "notional": round(notional, 2),
                    "entry_px": entry_px,
                    "upnl": round(upnl, 2),
                    "liq_px": liq_px,
                    "lev": lev_val,
                    "lev_type": lev_type,
                    "ts": now,
                }

            # Cold-start baseline: seed silently without blasting old positions
            if addr not in self.hl_whale_positions:
                self.hl_whale_positions[addr] = curr_positions
                self._dirty = True
                continue

            prev_positions = self.hl_whale_positions.get(addr) or {}
            whale_label = whale.get("name") or _short_addr(addr)
            safe_whale = html.escape(whale_label)

            for coin, cur in curr_positions.items():
                notional = float(cur["notional"])
                if notional < HL_POS_MIN_USD:
                    continue
                side = cur["side"]
                prev = prev_positions.get(coin)
                action_tag = ""
                if prev is None:
                    action_tag = "NEW"
                elif prev.get("side") != side:
                    action_tag = "FLIP"
                else:
                    prev_ntl = float(prev.get("notional") or 0.0)
                    if prev_ntl > 0 and notional >= prev_ntl * 1.5 and (notional - prev_ntl) >= HL_POS_MIN_USD:
                        action_tag = "ADD"

                if not action_tag:
                    continue

                # Record in 2h confluence buffer
                conf_key = f"{coin}:{side}"
                entries = [
                    e for e in (self.hl_recent_opens.get(conf_key) or [])
                    if (now - float(e.get("ts") or 0.0)) <= HL_CONFLUENCE_WINDOW_SEC and e.get("addr") != addr
                ]
                entries.append(
                    {
                        "addr": addr,
                        "name": whale_label,
                        "notional": notional,
                        "entry_px": cur["entry_px"],
                        "lev": cur["lev"],
                        "ts": now,
                    }
                )
                self.hl_recent_opens[conf_key] = entries
                self._dirty = True

                if alerts_sent >= 3:
                    continue

                topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                if not topic_ok:
                    continue

                safe_coin = html.escape(coin)
                trade_url = f"https://app.hyperliquid.xyz/trade/{quote(coin, safe='')}"
                scan_url = f"https://hypurrscan.io/address/{quote(addr, safe='')}"

                # 2+ distinct whales same coin + same direction -> CONFLUENCE card
                if len(entries) >= 2 and not self._on_cooldown(f"hl_conf:{conf_key}", HL_POS_COOLDOWN_SEC, now):
                    self.cooldowns[f"hl_conf:{conf_key}"] = now
                    total_ntl = sum(float(e.get("notional") or 0.0) for e in entries)
                    side_icon = "🟢" if side == "LONG" else "🔴"
                    lines = [
                        f"🔥 <b>HL WHALE CONFLUENCE · {side_icon} {side} ${safe_coin}</b>",
                        "",
                        "<blockquote>"
                        f"<b>Whales (2h):</b> {len(entries)} wallets · Total <b>{_fmt_usd(total_ntl)}</b>\n"
                        + "\n".join(
                            f"• <b>{html.escape(str(e['name']))}</b>: {_fmt_usd(float(e['notional']))} @ {_fmt_price(float(e['entry_px']))}"
                            for e in entries[-4:]
                        )
                        + "</blockquote>",
                    ]
                    kb = {"inline_keyboard": [[{"text": f"Trade {coin} on HL", "url": trade_url}, {"text": "HypurrScan", "url": scan_url}]]}
                    await send_fn(client, cfg, HL_TOPIC_SLOT, "\n".join(lines), reply_markup=kb)
                    alerts_sent += 1
                    continue

                pos_cd_key = f"hl_pos:{addr}:{coin}:{side}"
                if self._on_cooldown(pos_cd_key, HL_POS_COOLDOWN_SEC, now):
                    continue
                self.cooldowns[pos_cd_key] = now

                side_icon = "🟢" if side == "LONG" else "🔴"
                tag_suffix = f" ({action_tag})" if action_tag != "NEW" else ""
                lev_str = f"{cur['lev']}x" if cur["lev"] > 0 else "—"
                if cur["lev_type"]:
                    lev_str = f"{lev_str} {html.escape(cur['lev_type'])}"
                liq_str = _fmt_price(cur["liq_px"]) if cur["liq_px"] > 0 else "—"
                roi_pct = float(whale.get("month_roi") or 0.0) * 100.0

                text = (
                    f"{side_icon} <b>HL WHALE {side}{tag_suffix} · ${safe_coin}</b>\n\n"
                    "<blockquote>"
                    f"<b>Size:</b> {_fmt_usd(notional)} ({lev_str})\n"
                    f"<b>Entry:</b> {_fmt_price(cur['entry_px'])} · <b>Liq:</b> {liq_str}\n"
                    f"<b>Whale:</b> <a href=\"{scan_url}\">{safe_whale}</a>\n"
                    f"<b>30d PnL:</b> +{_fmt_usd(float(whale.get('month_pnl') or 0.0))} ({roi_pct:+.0f}% ROI) · <b>Acct:</b> {_fmt_usd(margin_av)}"
                    "</blockquote>"
                )
                kb = {"inline_keyboard": [[{"text": f"Trade {coin} on HL", "url": trade_url}, {"text": "HypurrScan", "url": scan_url}]]}
                await send_fn(client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb)
                alerts_sent += 1

            if curr_positions != prev_positions:
                self.hl_whale_positions[addr] = curr_positions
                self._dirty = True

        self.flush_if_dirty()

    async def _poll_hl_market(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        resp = await client.post(
            HL_INFO_URL,
            json={"type": "metaAndAssetCtxs"},
            timeout=12.0,
        )
        if resp.status_code != 200:
            logger.warning("HL metaAndAssetCtxs HTTP %s", resp.status_code)
            return
        data = resp.json()
        if not isinstance(data, list) or len(data) < 2 or not isinstance(data[0], dict) or not isinstance(data[1], list):
            return

        universe = data[0].get("universe") or []
        ctxs = data[1]
        now = time.time()
        alerts_sent = 0

        for u, ctx in zip(universe, ctxs):
            if not isinstance(u, dict) or not isinstance(ctx, dict):
                continue
            coin = str(u.get("name") or "").strip().upper()
            if not coin:
                continue
            try:
                mark_px = float(ctx.get("markPx") or 0.0)
                prev_px = float(ctx.get("prevDayPx") or 0.0)
                vol24 = float(ctx.get("dayNtlVlm") or 0.0)
                oi_coins = float(ctx.get("openInterest") or 0.0)
                funding_hr = float(ctx.get("funding") or 0.0)
            except (TypeError, ValueError):
                continue

            oi_usd = oi_coins * mark_px
            if mark_px <= 0.0 or vol24 < HL_MARKET_MIN_VOL24_USD or oi_usd < HL_MARKET_MIN_OI_USD:
                continue

            funding_apr = funding_hr * 24.0 * 365.0 * 100.0
            chg24 = ((mark_px - prev_px) / prev_px * 100.0) if prev_px > 0.0 else 0.0
            safe_coin = html.escape(coin)
            trade_url = f"https://app.hyperliquid.xyz/trade/{quote(coin, safe='')}"
            kb = {"inline_keyboard": [[{"text": f"Trade {coin} on HL", "url": trade_url}]]}

            # 1. Extreme Funding / Squeeze Radar
            if abs(funding_apr) >= HL_EXTREME_FUNDING_APR and alerts_sent < 3:
                f_dir = "pos" if funding_apr > 0 else "neg"
                cd_key = f"hl_fund:{coin}:{f_dir}"
                if not self._on_cooldown(cd_key, HL_FUNDING_COOLDOWN_SEC, now):
                    topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                    if topic_ok:
                        self.cooldowns[cd_key] = now
                        self._dirty = True
                        if funding_apr > 0:
                            hdr = f"⚡ <b>HL EXTREME FUNDING · ${safe_coin}</b>"
                            bias = "Crowded Longs · Flush Risk"
                        else:
                            hdr = f"🧲 <b>HL SQUEEZE SETUP · ${safe_coin}</b>"
                            bias = "Crowded Shorts · Squeeze Setup"
                        text = (
                            f"{hdr}\n\n"
                            "<blockquote>"
                            f"<b>Bias:</b> {bias}\n"
                            f"<b>Funding:</b> {funding_hr * 100:+.4f}%/h (<b>{funding_apr:+.0f}% APR</b>)\n"
                            f"<b>Price:</b> {_fmt_price(mark_px)} ({chg24:+.1f}% 24h) · <b>OI:</b> {_fmt_usd(oi_usd)}\n"
                            f"<b>24h Vol:</b> {_fmt_usd(vol24)}"
                            "</blockquote>"
                        )
                        await send_fn(client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb)
                        alerts_sent += 1

            # 2. OI Surge Radar (15m..90m window against snapshot anchor)
            snap = self.hl_oi_snapshots.get(coin)
            if not snap:
                self.hl_oi_snapshots[coin] = {"oi_usd": round(oi_usd, 2), "mark_px": mark_px, "ts": now}
                self._dirty = True
                continue

            snap_ts = float(snap.get("ts") or 0.0)
            snap_oi = float(snap.get("oi_usd") or 0.0)
            age = now - snap_ts
            if 900.0 <= age <= 5400.0 and snap_oi > 0.0:
                oi_delta = oi_usd - snap_oi
                if oi_usd >= snap_oi * HL_OI_SURGE_RATIO and oi_delta >= HL_OI_SURGE_MIN_DELTA_USD and alerts_sent < 3:
                    cd_key = f"hl_oi:{coin}"
                    if not self._on_cooldown(cd_key, HL_OI_COOLDOWN_SEC, now):
                        topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, HL_TOPIC_SLOT, HL_TOPIC_TITLE)
                        if topic_ok:
                            self.cooldowns[cd_key] = now
                            oi_pct = (oi_delta / snap_oi) * 100.0
                            mins = max(1, int(round(age / 60.0)))
                            snap_px = float(snap.get("mark_px") or 0.0)
                            px_move = ((mark_px - snap_px) / snap_px * 100.0) if snap_px > 0 else chg24
                            text = (
                                f"📈 <b>HL OI SURGE · ${safe_coin} (+{oi_pct:.0f}% / {mins}m)</b>\n\n"
                                "<blockquote>"
                                f"<b>OI:</b> {_fmt_usd(snap_oi)} → <b>{_fmt_usd(oi_usd)}</b> (+{_fmt_usd(oi_delta)})\n"
                                f"<b>Price:</b> {_fmt_price(mark_px)} ({px_move:+.1f}%)\n"
                                f"<b>Funding:</b> {funding_apr:+.0f}% APR · <b>24h Vol:</b> {_fmt_usd(vol24)}"
                                "</blockquote>"
                            )
                            await send_fn(client, cfg, HL_TOPIC_SLOT, text, reply_markup=kb)
                            alerts_sent += 1
                            # Reset anchor right after alerting
                            self.hl_oi_snapshots[coin] = {"oi_usd": round(oi_usd, 2), "mark_px": mark_px, "ts": now}
                            self._dirty = True
                            continue

            if age >= 3600.0 or age < 0.0:
                self.hl_oi_snapshots[coin] = {"oi_usd": round(oi_usd, 2), "mark_px": mark_px, "ts": now}
                self._dirty = True

        self.flush_if_dirty()

    async def _poll_polymarket(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        resp = await client.get(
            PM_MARKETS_URL,
            params={
                "active": "true",
                "closed": "false",
                "order": "volume24hr",
                "ascending": "false",
                "limit": 120,
            },
            timeout=15.0,
        )
        if resp.status_code != 200:
            logger.warning("Polymarket Gamma HTTP %s", resp.status_code)
            return
        markets = resp.json()
        if not isinstance(markets, list):
            return

        now = time.time()
        alerts_sent = 0

        for m in markets:
            if not isinstance(m, dict):
                continue
            mid = str(m.get("id") or "").strip()
            if not mid:
                continue
            if _is_sports_market(m):
                continue
            try:
                liq = float(m.get("liquidityNum") or 0.0)
                vol24 = float(m.get("volume24hr") or 0.0)
            except (TypeError, ValueError):
                continue
            if liq < PM_MIN_LIQ_USD or vol24 < PM_MIN_VOL24_USD:
                continue

            outcomes = _parse_json_list(m.get("outcomes"))
            prices = _parse_json_list(m.get("outcomePrices"))
            if len(prices) < 2:
                continue
            try:
                p0 = float(prices[0])
            except (TypeError, ValueError):
                continue
            if not (0.0 <= p0 <= 1.0):
                continue
            outcome_label = str(outcomes[0] if outcomes else "Yes").strip() or "Yes"

            prev_rec = self.pm_snapshots.get(mid)
            if prev_rec is None:
                # Cold-start baseline: seed silently
                self.pm_snapshots[mid] = {"p": round(p0, 4), "ts": now, "hist": [[round(now, 1), round(p0, 4)]]}
                self._dirty = True
                continue

            hist = [
                [float(pt[0]), float(pt[1])]
                for pt in (prev_rec.get("hist") or [])
                if isinstance(pt, list) and len(pt) >= 2 and (now - float(pt[0])) <= 4200.0
            ]
            if not hist or (now - hist[-1][0]) >= 120.0:
                hist.append([round(now, 1), round(p0, 4)])
                if len(hist) > 30:
                    hist = hist[-30:]

            self.pm_snapshots[mid] = {"p": round(p0, 4), "ts": now, "hist": hist}
            self._dirty = True

            # Find strongest shift within <= 65 min
            best_delta = 0.0
            best_ref_p = p0
            best_age = 0.0
            for pt_ts, pt_p in hist:
                age = now - pt_ts
                if 120.0 <= age <= 3900.0:
                    d = p0 - pt_p
                    if abs(d) > abs(best_delta):
                        best_delta = d
                        best_ref_p = pt_p
                        best_age = age

            if abs(best_delta) < PM_MIN_PROB_DELTA:
                continue
            if not ((0.05 <= p0 <= 0.95) or (0.05 <= best_ref_p <= 0.95)):
                continue

            cd_key = f"pm:{mid}"
            last_alert_p = self.pm_last_alert_prob.get(mid)
            if self._on_cooldown(cd_key, PM_COOLDOWN_SEC, now):
                if last_alert_p is None or abs(p0 - last_alert_p) < PM_REFIRE_DELTA:
                    continue

            if alerts_sent >= 3:
                continue

            evs = m.get("events") or []
            ev_slug = ""
            if isinstance(evs, list) and evs and isinstance(evs[0], dict):
                ev_slug = str(evs[0].get("slug") or "").strip()
            slug = ev_slug or str(m.get("slug") or "").strip()
            if not slug:
                continue

            topic_ok = await self._ensure_slot_topic(client, cfg, group_ui, PM_TOPIC_SLOT, PM_TOPIC_TITLE)
            if not topic_ok:
                continue

            self.cooldowns[cd_key] = now
            self.pm_last_alert_prob[mid] = round(p0, 4)
            self._dirty = True

            question = str(m.get("question") or slug).strip()
            badge = _pm_category_badge(question, slug)
            up = best_delta > 0
            arrow = "📈" if up else "📉"
            old_pct = best_ref_p * 100.0
            new_pct = p0 * 100.0
            diff_pp = best_delta * 100.0
            mins = max(1, int(round(best_age / 60.0)))
            bar = _prob_bar(p0, up=up)
            pm_url = f"https://polymarket.com/event/{quote(slug, safe='')}"

            safe_q = html.escape(question[:180])
            safe_out = html.escape(outcome_label[:32])
            safe_end = html.escape(_format_end_date(m.get("endDate")))

            text = (
                f"{arrow} <b>POLYMARKET SHOCK · {badge}</b>\n"
                f"<b>{safe_q}</b>\n\n"
                f"{bar} <b>{new_pct:.0f}%</b> ({diff_pp:+.0f}pp / {mins}m)\n\n"
                "<blockquote>"
                f"<b>{safe_out}:</b> {old_pct:.0f}% → <b>{new_pct:.0f}%</b>\n"
                f"<b>Vol 24h:</b> {_fmt_usd(vol24)} · <b>Liq:</b> {_fmt_usd(liq)} · <b>Ends:</b> {safe_end}"
                "</blockquote>"
            )
            kb = {"inline_keyboard": [[{"text": "Open Polymarket", "url": pm_url}]]}
            await send_fn(client, cfg, PM_TOPIC_SLOT, text, reply_markup=kb)
            alerts_sent += 1

        self.flush_if_dirty()

    async def poll_once(
        self,
        client: httpx.AsyncClient,
        cfg: Any,
        group_ui: Any,
        send_fn: SendAlertFn,
    ) -> None:
        now_m = time.monotonic()

        if not self._busy_hl_whales and (now_m - self._last_hl_whales_mono) >= HL_WHALES_INTERVAL_SEC:
            self._busy_hl_whales = True
            self._last_hl_whales_mono = now_m
            try:
                await self._poll_hl_whales(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка HL Whale Radar: %s", exc)
            finally:
                self._busy_hl_whales = False

        if not self._busy_hl_market and (now_m - self._last_hl_market_mono) >= HL_MARKET_INTERVAL_SEC:
            self._busy_hl_market = True
            self._last_hl_market_mono = now_m
            try:
                await self._poll_hl_market(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка HL Market Radar: %s", exc)
            finally:
                self._busy_hl_market = False

        if not self._busy_pm and (now_m - self._last_pm_mono) >= PM_POLL_INTERVAL_SEC:
            self._busy_pm = True
            self._last_pm_mono = now_m
            try:
                await self._poll_polymarket(client, cfg, group_ui, send_fn)
            except Exception as exc:
                logger.warning("Ошибка Polymarket Radar: %s", exc)
            finally:
                self._busy_pm = False

        self.flush_if_dirty()
