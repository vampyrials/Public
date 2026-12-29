from __future__ import annotations

import hashlib
import json
import logging
import time
from typing import Any

import httpx

logger = logging.getLogger("hex-oracle")


class CloudBridge:
    """
    Асинхронный мост между Python-воркером (GitHub Actions) и Cloudflare Edge Worker + D1:
    - отправляет свежие сигналы, кэш карточек, снапшоты [Холдеры]/[Поток], лидерборд китов, Shadow/Devs и heartbeat;
    - забирает с Edge ручные муты (с веб-терминала или мгновенных кнопок Telegram) и очередь тяжёлых команд (/check и т.д.).
    """

    def __init__(self, base_url: str, secret: str) -> None:
        self.base_url = (base_url or "").strip().rstrip("/")
        self.secret = (secret or "").strip()
        self.last_sync_mono: float = 0.0
        self.last_state_pull_mono: float = 0.0
        self.last_dedup_push_mono: float = 0.0
        self.last_recent_cards: list[dict[str, Any]] = []
        self._known_cloud_muted_tokens: set[str] = set()
        self._known_cloud_muted_traders: set[str] = set()
        self._state_bootstrapped: bool = False
        self._kv_key_hashes: dict[str, str] = {}
        self._row_hashes: dict[str, dict[str, str]] = {}
        self._dedup_bootstrapped: bool = False
        self._quota_backoff_until: float = 0.0

    @property
    def is_enabled(self) -> bool:
        return bool(self.base_url and self.secret)

    def _headers(self) -> dict[str, str]:
        return {
            "X-API-Key": self.secret,
            "Content-Type": "application/json",
            "User-Agent": "hex-oracle-bot/8.0",
        }

    @staticmethod
    def _row_key(slice_name: str, item: Any) -> str | None:
        if not isinstance(item, dict):
            return None
        if slice_name == "signals":
            return str(item.get("ca") or "").lower() or None
        if slice_name == "cards":
            return str(item.get("card_key") or "") or None
        if slice_name == "snapshots":
            return str(item.get("ca") or "").lower() or None
        if slice_name == "traders":
            return str(item.get("handle") or "").lower() or None
        if slice_name == "alpha":
            return f"{item.get('kind')}:{str(item.get('address') or '').lower()}"
        if slice_name == "outcomes":
            return f"{str(item.get('ca') or '').lower()}:{int(item.get('closed_at') or 0)}:{int(bool(item.get('alerted')))}"
        return None

    async def push_sync(
        self,
        client: httpx.AsyncClient,
        *,
        heartbeat: dict[str, Any] | None = None,
        signals: list[dict[str, Any]] | None = None,
        cards: list[dict[str, Any]] | None = None,
        snapshots: list[dict[str, Any]] | None = None,
        traders: list[dict[str, Any]] | None = None,
        alpha: list[dict[str, Any]] | None = None,
        outcomes: list[dict[str, Any]] | None = None,
        kv: dict[str, Any] | None = None,
    ) -> bool:
        if not self.is_enabled:
            return False
        d1_backoff = time.monotonic() < self._quota_backoff_until
        if d1_backoff:
            # During D1 daily write backoff, still allow hot `kv` keys (including heartbeat) to sync into EDGE_KV.
            if heartbeat is not None:
                kv = dict(kv or {})
                kv.setdefault("bot_heartbeat", heartbeat)
            if not kv:
                return False
            heartbeat = None
            signals = None
            cards = None
            snapshots = None
            traders = None
            alpha = None
            outcomes = None
        payload: dict[str, Any] = {}
        if heartbeat is not None:
            payload["heartbeat"] = heartbeat
        pending_row_hashes: dict[str, dict[str, str]] = {}
        for name, val in (
            ("signals", signals),
            ("cards", cards),
            ("snapshots", snapshots),
            ("traders", traders),
            ("alpha", alpha),
            ("outcomes", outcomes),
        ):
            if not val:
                continue
            prev_map = self._row_hashes.get(name, {})
            changed_rows: list[Any] = []
            new_hashes: dict[str, str] = {}
            for item in val:
                rk = self._row_key(name, item)
                if not rk:
                    changed_rows.append(item)
                    continue
                try:
                    raw_r = json.dumps(item, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                    dg = hashlib.sha256(raw_r.encode("utf-8")).hexdigest()
                except Exception:
                    changed_rows.append(item)
                    continue
                if prev_map.get(rk) == dg:
                    continue
                changed_rows.append(item)
                new_hashes[rk] = dg
            if changed_rows:
                payload[name] = changed_rows
                pending_row_hashes[name] = new_hashes
        pending_kv_hashes: dict[str, str] = {}
        if kv:
            changed_kv: dict[str, Any] = {}
            for kk, vv in kv.items():
                try:
                    raw_k = json.dumps(vv, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
                    dg_k = hashlib.sha256(raw_k.encode("utf-8")).hexdigest()
                except Exception:
                    changed_kv[kk] = vv
                    continue
                if self._kv_key_hashes.get(kk) == dg_k:
                    continue
                changed_kv[kk] = vv
                pending_kv_hashes[kk] = dg_k
            if changed_kv:
                payload["kv"] = changed_kv
        if not payload:
            return True
        try:
            r = await client.post(
                f"{self.base_url}/api/sync",
                json=payload,
                headers=self._headers(),
                timeout=10.0,
            )
            if r.status_code == 200:
                data = r.json() if r.content else {}
                if isinstance(data, dict) and data.get("kv_synced"):
                    for kk, dg_k in pending_kv_hashes.items():
                        self._kv_key_hashes[kk] = dg_k
                        if len(self._kv_key_hashes) > 200:
                            for old_hk in list(self._kv_key_hashes.keys())[:50]:
                                self._kv_key_hashes.pop(old_hk, None)
                if isinstance(data, dict) and data.get("quota_exceeded"):
                    self._quota_backoff_until = time.monotonic() + 600.0
                    logger.info("CloudBridge D1 daily write cap reached — backing off 10m")
                    return bool(data.get("kv_synced"))
                for s_name, h_map in pending_row_hashes.items():
                    dst = self._row_hashes.setdefault(s_name, {})
                    dst.update(h_map)
                    if len(dst) > 1500:
                        for old_k in list(dst.keys())[:400]:
                            dst.pop(old_k, None)
                if isinstance(data, dict) and (bool(data.get("kv_synced")) or int(data.get("applied") or 0) > 0):
                    for kk, dg_k in pending_kv_hashes.items():
                        if kk in (payload.get("kv") or {}):
                            self._kv_key_hashes[kk] = dg_k
                        if len(self._kv_key_hashes) > 200:
                            for old_hk in list(self._kv_key_hashes.keys())[:50]:
                                self._kv_key_hashes.pop(old_hk, None)
                if heartbeat is not None:
                    self.last_sync_mono = time.monotonic()
                return True
            logger.warning("CloudBridge push_sync HTTP %d: %s", r.status_code, (r.text or "")[:160])
        except Exception as exc:
            logger.debug("CloudBridge push_sync error: %s", exc)
        return False

    async def push_private_sync(
        self,
        client: httpx.AsyncClient,
        *,
        private_insiders: list[dict[str, Any]] | None = None,
        co_buy_graph: list[dict[str, Any]] | None = None,
        dev_insider_graph: list[dict[str, Any]] | None = None,
        pre_dexpaid_graph: list[dict[str, Any]] | None = None,
        funding_hops: list[dict[str, Any]] | None = None,
        trader_rep_summary: dict[str, Any] | None = None,
        trader_rep_events: list[dict[str, Any]] | None = None,
        pinned_vips: list[str] | None = None,
        live_traders_board: dict[str, Any] | None = None,
        trader_dossiers: dict[str, Any] | None = None,
        last_private_csv_ts: float | None = None,
        replace_private_insiders: bool = False,
        replace_funding_hops: bool = False,
    ) -> bool:
        if not self.is_enabled:
            return False
        d1_backoff = time.monotonic() < self._quota_backoff_until
        if d1_backoff:
            # During D1 daily write backoff, all private graphs + board/dossiers/VIPs still sync safely into EDGE_KV.
            trader_rep_events = None
            last_private_csv_ts = None
        payload: dict[str, Any] = {}
        if private_insiders is not None:
            payload["private_insiders"] = private_insiders
        if co_buy_graph is not None:
            payload["co_buy_graph"] = co_buy_graph
        if dev_insider_graph is not None:
            payload["dev_insider_graph"] = dev_insider_graph
        if pre_dexpaid_graph is not None:
            payload["pre_dexpaid_graph"] = pre_dexpaid_graph
        if funding_hops is not None:
            payload["funding_hops"] = funding_hops
        if trader_rep_summary is not None:
            payload["trader_rep_summary"] = trader_rep_summary
        if trader_rep_events is not None:
            payload["trader_rep_events"] = trader_rep_events
        if pinned_vips is not None:
            payload["pinned_vips"] = pinned_vips
        if live_traders_board is not None:
            payload["live_traders_board"] = live_traders_board
        if trader_dossiers is not None:
            payload["trader_dossiers"] = trader_dossiers
        if last_private_csv_ts is not None:
            payload["last_private_csv_ts"] = float(last_private_csv_ts)
        if replace_private_insiders:
            payload["replace_private_insiders"] = True
        if replace_funding_hops:
            payload["replace_funding_hops"] = True
        if not payload:
            return True
        try:
            r = await client.post(
                f"{self.base_url}/api/private/sync",
                json=payload,
                headers=self._headers(),
                timeout=10.0,
            )
            if r.status_code == 200:
                data = r.json() if r.content else {}
                if isinstance(data, dict) and data.get("quota_exceeded"):
                    self._quota_backoff_until = time.monotonic() + 600.0
                    logger.info("CloudBridge D1 daily write cap reached (private sync) — backing off 10m")
                    return bool(data.get("kv_synced"))
                return bool(isinstance(data, dict) and data.get("ok"))
            logger.debug("CloudBridge push_private_sync HTTP %d", r.status_code)
        except Exception as exc:
            logger.debug("CloudBridge push_private_sync error: %s", exc)
        return False

    async def pull_private_state(self, client: httpx.AsyncClient) -> dict[str, Any] | None:
        if not self.is_enabled:
            return None
        try:
            r = await client.get(
                f"{self.base_url}/api/private/state",
                headers=self._headers(),
                timeout=8.0,
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok"):
                    return data
        except Exception as exc:
            logger.debug("CloudBridge pull_private_state error: %s", exc)
        return None

    async def pull_state(self, client: httpx.AsyncClient) -> dict[str, Any] | None:
        if not self.is_enabled:
            return None
        try:
            r = await client.get(
                f"{self.base_url}/api/state",
                headers=self._headers(),
                timeout=8.0,
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok"):
                    self.last_state_pull_mono = time.monotonic()
                    return data
        except Exception as exc:
            logger.debug("CloudBridge pull_state error: %s", exc)
        return None

    async def pull_user_positions(self, client: httpx.AsyncClient) -> dict[str, dict[str, Any]] | None:
        """Pulls open Personal Position Guard entries from Cloudflare Edge KV."""
        if not self.is_enabled:
            return None
        try:
            r = await client.get(
                f"{self.base_url}/api/positions",
                headers=self._headers(),
                timeout=8.0,
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok") and isinstance(data.get("open"), dict):
                    return data["open"]
        except Exception as exc:
            logger.debug("CloudBridge pull_user_positions error: %s", exc)
        return None

    async def push_user_position_updates(
        self,
        client: httpx.AsyncClient,
        updates: dict[str, dict[str, Any]],
    ) -> bool:
        """Persists changed guard flags/peaks onto still-open positions without resurrecting closed ones."""
        if not self.is_enabled or not updates:
            return False
        try:
            r = await client.post(
                f"{self.base_url}/api/positions/update",
                json={"updates": updates},
                headers=self._headers(),
                timeout=8.0,
            )
            if r.status_code == 200:
                data = r.json() if r.content else {}
                return bool(isinstance(data, dict) and data.get("ok"))
        except Exception as exc:
            logger.debug("CloudBridge push_user_position_updates error: %s", exc)
        return False

    async def fetch_card(
        self,
        client: httpx.AsyncClient,
        card_key: str,
    ) -> dict[str, Any] | None:
        """Hydrates a single cached alert_cards row from Cloudflare D1 after restart."""
        if not self.is_enabled or not card_key:
            return None
        try:
            r = await client.get(
                f"{self.base_url}/api/card",
                params={"card_key": str(card_key)},
                headers=self._headers(),
                timeout=5.0,
            )
            if r.status_code == 200:
                data = r.json()
                card = data.get("card") if isinstance(data, dict) else None
                if isinstance(card, dict) and card.get("overview_html"):
                    return card
        except Exception as exc:
            logger.debug("CloudBridge fetch_card error: %s", exc)
        return None

    async def fetch_learning_summary(
        self,
        client: httpx.AsyncClient,
        days: int = 7,
    ) -> dict[str, Any] | None:
        """Читает сводку самообучения за N дней из вечной таблицы trade_outcomes в Cloudflare D1."""
        if not self.is_enabled:
            return None
        try:
            r = await client.get(
                f"{self.base_url}/api/learning/summary",
                params={"days": int(days)},
                headers=self._headers(),
                timeout=8.0,
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and data.get("ok"):
                    return data
        except Exception as exc:
            logger.debug("CloudBridge fetch_learning_summary error: %s", exc)
        return None

    async def sync_edge_mutes_into_local(
        self,
        client: httpx.AsyncClient,
        fomo_radar: Any,
        group_ui: Any,
        callouts_engine: Any = None,
        macro_radars: Any = None,
        watchdog_state: dict[str, Any] | None = None,
        on_learning_ledger: Any = None,
        on_apex_seen: Any = None,
        on_pre_chart: Any = None,
        on_paper_trader: Any = None,
        on_digest_day: Any = None,
    ) -> bool:
        """Синхронизирует Edge-муты (из веб-терминала и мгновенных кнопок) с локальным состоянием бота."""
        state = await self.pull_state(client)
        if not state:
            return False
        rc = state.get("recent_cards")
        if isinstance(rc, list):
            self.last_recent_cards = rc
        now_ts = time.time()
        changed = False

        cloud_mt = state.get("muted_tokens") if isinstance(state.get("muted_tokens"), dict) else {}
        active_cloud_tokens = {
            str(k).lower(): float(v)
            for k, v in cloud_mt.items()
            if (now_ts - float(v or 0.0)) <= 86400.0
        }
        if fomo_radar is not None:
            for ca, ts in active_cloud_tokens.items():
                if ca not in fomo_radar.muted_tokens:
                    fomo_radar.muted_tokens[ca] = ts
                    changed = True
            if self._state_bootstrapped:
                for removed_ca in self._known_cloud_muted_tokens - set(active_cloud_tokens.keys()):
                    if removed_ca in fomo_radar.muted_tokens:
                        fomo_radar.muted_tokens.pop(removed_ca, None)
                        changed = True
            if changed:
                fomo_radar.save_state()
        self._known_cloud_muted_tokens = set(active_cloud_tokens.keys())

        cloud_tr = state.get("muted_traders") if isinstance(state.get("muted_traders"), dict) else {}
        active_cloud_traders = {str(k).strip().lower().lstrip("@") for k in cloud_tr.keys() if k}
        tr_changed = False
        if group_ui is not None:
            for h in active_cloud_traders:
                if not group_ui.is_trader_muted(h):
                    group_ui.muted_traders.add(h)
                    tr_changed = True
            if self._state_bootstrapped:
                for removed_h in self._known_cloud_muted_traders - active_cloud_traders:
                    if removed_h in group_ui.muted_traders:
                        group_ui.muted_traders.discard(removed_h)
                        tr_changed = True
            if tr_changed:
                group_ui.save()
        self._known_cloud_muted_traders = active_cloud_traders
        cloud_pv = state.get("pinned_vips")
        if callouts_engine is not None and isinstance(cloud_pv, list) and len(cloud_pv) > 0:
            callouts_engine.set_pinned_vips(cloud_pv)
        cloud_ds = state.get("dedup_state")
        if not self._dedup_bootstrapped and isinstance(cloud_ds, dict):
            if macro_radars is not None and isinstance(cloud_ds.get("macro"), dict) and hasattr(macro_radars, "merge_dedup_state"):
                macro_radars.merge_dedup_state(cloud_ds["macro"])
            if fomo_radar is not None and isinstance(cloud_ds.get("fomo"), dict) and hasattr(fomo_radar, "merge_dedup_state"):
                fomo_radar.merge_dedup_state(cloud_ds["fomo"])
            if callouts_engine is not None and isinstance(cloud_ds.get("callouts"), dict) and hasattr(callouts_engine, "merge_dedup_state"):
                callouts_engine.merge_dedup_state(cloud_ds["callouts"])
            if watchdog_state is not None and isinstance(cloud_ds.get("watchdog"), dict):
                # Legacy FOMO watchdog keys intentionally ignored (FOMO API removed in v8)
                pass
            # Merge only when the cloud payload actually carries a ledger; a missing key must not wipe local memory.
            if callable(on_learning_ledger) and isinstance(cloud_ds.get("learning_ledger"), dict):
                try:
                    on_learning_ledger(cloud_ds["learning_ledger"])
                except Exception:
                    pass
            if callable(on_apex_seen) and isinstance(cloud_ds.get("apex_seen"), dict):
                try:
                    on_apex_seen(cloud_ds["apex_seen"])
                except Exception:
                    pass
            if callable(on_pre_chart) and isinstance(cloud_ds.get("pre_chart"), dict):
                try:
                    on_pre_chart(cloud_ds["pre_chart"])
                except Exception:
                    pass
            if callable(on_paper_trader) and isinstance(cloud_ds.get("paper_trader"), dict):
                try:
                    on_paper_trader(cloud_ds["paper_trader"])
                except Exception:
                    pass
            if callable(on_digest_day) and cloud_ds.get("last_digest_day"):
                try:
                    on_digest_day(str(cloud_ds["last_digest_day"]))
                except Exception:
                    pass
            self._dedup_bootstrapped = True
            logger.info("🛡 Dedup state restored from EDGE_KV across HL/PM/Pulse/FOMO/Callouts")
        self._state_bootstrapped = True
        return changed or tr_changed

    async def poll_commands(self, client: httpx.AsyncClient) -> list[dict[str, Any]]:
        if not self.is_enabled:
            return []
        try:
            r = await client.get(
                f"{self.base_url}/api/commands",
                headers=self._headers(),
                timeout=8.0,
            )
            if r.status_code == 200:
                data = r.json()
                if isinstance(data, dict) and isinstance(data.get("commands"), list):
                    return data["commands"]
        except Exception as exc:
            logger.debug("CloudBridge poll_commands error: %s", exc)
        return []

    async def ack_commands(self, client: httpx.AsyncClient, ids: list[int]) -> None:
        if not self.is_enabled or not ids:
            return
        try:
            await client.post(
                f"{self.base_url}/api/commands/ack",
                json={"ids": [int(i) for i in ids]},
                headers=self._headers(),
                timeout=8.0,
            )
        except Exception as exc:
            logger.debug("CloudBridge ack_commands error: %s", exc)


def build_full_sync_payload(
    *,
    fomo_radar: Any,
    trader_stats: Any,
    alpha_hunter: Any,
    fomo_dir: Any,
    group_ui: Any,
    stats: Any,
    vip_set: set[str],
    muted_set: set[str],
) -> dict[str, Any]:
    """Собирает компактный полный снимок состояния бота для синхронизации в Cloudflare D1."""
    now_ts = int(time.time())
    heartbeat = {
        "last_block": getattr(fomo_radar, "last_block", None) if fomo_radar else None,
        "cycles": int(getattr(stats, "cycles", 0) or 0),
        "alerts_sent": int(getattr(stats, "alerts_sent", 0) or 0),
        "paused": bool(getattr(stats, "paused", False)),
        "fomo_db_count": len(fomo_dir.by_handle) if fomo_dir is not None else 0,
        "ts": now_ts,
    }

    # 1. Signals (объединяем tracked_alerts + active_trades + recent_closed)
    sig_map: dict[str, dict[str, Any]] = {}
    if trader_stats is not None:
        for item in (trader_stats.recent_closed or [])[-60:]:
            ca = str(item.get("token_address") or "").lower()
            if not ca or not item.get("alerted"):
                continue
            em = float(item.get("entry_mcap") or item.get("alert_mcap") or 0.0)
            pm = float(item.get("peak_mcap") or em)
            lm = float(item.get("last_mcap") or pm)
            buyers = list(item.get("buyers") or item.get("handles") or [])
            ch_it = str(item.get("chain_id") or "").strip().lower()
            default_topic = "solana" if ch_it == "solana" else ("xlayer_ink" if ch_it in ("xlayer", "x-layer", "ink") else "multichain")
            sig_map[ca] = {
                "ca": ca,
                "symbol": str(item.get("symbol") or "TOKEN"),
                "tier": "",
                "topic": default_topic,
                "entry_mcap": em,
                "cur_mcap": lm,
                "peak_mcap": pm,
                "liq_usd": float(item.get("last_liq") or item.get("alert_liq") or 0.0),
                "vol_h1": 0.0,
                "buys_pct": None,
                "sec_text": "",
                "whales": buyers[:8],
                "buyers_count": max(1, len(buyers)),
                "pool_address": "",
                "is_rug": bool(item.get("is_rug")),
                "is_muted": bool(fomo_radar and fomo_radar.is_token_muted(ca)),
                "alerted_at": int(float(item.get("alert_ts") or item.get("alerted_at") or item.get("closed_at") or now_ts)),
            }
        for tr in (trader_stats.active_trades or {}).values():
            ca = str(tr.get("token_address") or "").lower()
            if not ca or not tr.get("alerted"):
                continue
            entries = tr.get("entries") or {}
            handles = list(entries.keys())
            em = float(tr.get("alert_mcap") or 0.0)
            if em <= 0 and entries:
                ems = [float(e.get("entry_mcap") or 0.0) for e in entries.values() if float(e.get("entry_mcap") or 0.0) > 0]
                em = min(ems) if ems else 0.0
            pm = float(tr.get("peak_mcap") or em)
            lm = float(tr.get("last_mcap") or pm)
            last_liq = float(tr.get("last_liq") or tr.get("alert_liq") or 0.0)
            is_rug_val = (
                trader_stats._is_rug_or_dump(
                    em,
                    pm,
                    lm,
                    last_liq,
                    checked=bool(tr.get("checked_once")) or (last_liq > 0.0),
                )
                if em > 0.0
                else False
            )
            ch_tr = str(tr.get("chain_id") or "").strip().lower()
            default_tr_topic = "solana" if ch_tr == "solana" else ("xlayer_ink" if ch_tr in ("xlayer", "x-layer", "ink") else "multichain")
            sig_map[ca] = {
                "ca": ca,
                "symbol": str(tr.get("symbol") or "TOKEN"),
                "tier": "",
                "topic": default_tr_topic,
                "entry_mcap": em,
                "cur_mcap": lm,
                "peak_mcap": pm,
                "liq_usd": last_liq,
                "vol_h1": 0.0,
                "buys_pct": None,
                "sec_text": "",
                "whales": handles[:8],
                "buyers_count": max(1, len(handles)),
                "pool_address": "",
                "is_rug": bool(tr.get("is_rug")) or is_rug_val,
                "is_muted": bool(fomo_radar and fomo_radar.is_token_muted(ca)),
                "alerted_at": int(float(tr.get("alert_ts") or tr.get("alerted_at") or now_ts)),
            }

    if fomo_radar is not None:
        topics_map = group_ui.topics if group_ui is not None else {}
        rev_topics = {int(v): k for k, v in topics_map.items() if v is not None}
        for ca, rec in (fomo_radar.tracked_alerts or {}).items():
            ca_l = str(ca).lower()
            buyers = fomo_radar.token_buyers.get(ca_l) or {}
            ranked_w = [h for h, _ in sorted(buyers.items(), key=lambda x: x[1], reverse=True)]
            topic = "multichain"
            for t in rec.get("targets") or []:
                if len(t) >= 3 and t[2] is not None and int(t[2]) in rev_topics:
                    cand = rev_topics[int(t[2])]
                    if cand in ("multichain", "solana", "combo", "xlayer_ink"):
                        topic = cand
            prev = sig_map.get(ca_l) or {}
            em = float(rec.get("entry_mcap") or prev.get("entry_mcap") or 0.0)
            sig_map[ca_l] = {
                "ca": ca_l,
                "symbol": str(rec.get("symbol") or prev.get("symbol") or "TOKEN"),
                "tier": "",
                "topic": topic,
                "entry_mcap": em,
                "cur_mcap": float(prev.get("cur_mcap") or em),
                "peak_mcap": float(prev.get("peak_mcap") or em),
                "liq_usd": float(prev.get("liq_usd") or 0.0),
                "vol_h1": float(prev.get("vol_h1") or 0.0),
                "buys_pct": prev.get("buys_pct"),
                "sec_text": str(rec.get("sec_text") or prev.get("sec_text") or ""),
                "whales": ranked_w[:8] or prev.get("whales") or [],
                "buyers_count": max(len(buyers), int(prev.get("buyers_count") or 1)),
                "pool_address": str(rec.get("pool_address") or ""),
                "is_rug": bool(prev.get("is_rug")),
                "is_muted": bool(fomo_radar.is_token_muted(ca_l)),
                "alerted_at": int(float(rec.get("alerted_at_ts") or prev.get("alerted_at") or now_ts)),
            }

    signals = sorted(sig_map.values(), key=lambda x: x["alerted_at"], reverse=True)[:80]

    # 2. Traders leaderboard
    traders: list[dict[str, Any]] = []
    if trader_stats is not None:
        raw_tr = getattr(trader_stats, "traders", {}) or {}
        for h_low, st in raw_tr.items():
            if not isinstance(st, dict):
                continue
            handle = str(st.get("handle") or h_low)
            calls = int(st.get("total_calls") or 0)
            if calls <= 0:
                continue
            wins_2x = int(st.get("wins_2x") or 0)
            avg_mult = float(st.get("sum_peak_mult") or 0.0) / calls if calls > 0 else 0.0
            avg_buy, _ = trader_stats.get_avg_buy_usd(handle)
            tier = trader_stats.get_tier(handle, vip_set, muted_set)
            f_item = fomo_dir.by_handle.get(handle.lower()) if fomo_dir is not None else None
            is_m = bool(group_ui and group_ui.is_trader_muted(handle))
            traders.append(
                {
                    "handle": handle,
                    "evm": str((f_item or {}).get("evm") or ""),
                    "followers": int((f_item or {}).get("followers") or 0),
                    "tier": tier,
                    "calls": calls,
                    "wins_2x": wins_2x,
                    "avg_mult": round(avg_mult, 2),
                    "avg_buy_usd": round(avg_buy, 1),
                    "pnl_30d": float((f_item or {}).get("pnl_30d") or (f_item or {}).get("pnl_7d") or 0.0),
                    "is_muted": is_m,
                }
            )
    traders.sort(key=lambda x: (x["calls"], x["avg_mult"]), reverse=True)
    traders = traders[:150]

    # 3. AlphaHunter (Shadow Smart + Winner Devs)
    alpha: list[dict[str, Any]] = []
    if alpha_hunter is not None:
        for w_addr, meta in (alpha_hunter.shadow_wallets or {}).items():
            if not isinstance(meta, dict):
                continue
            wins = meta.get("wins") or []
            toks = [str(x.get("symbol") or "") for x in wins if isinstance(x, dict) and x.get("symbol")]
            pk = max((float(x.get("peak_mcap") or 0.0) for x in wins if isinstance(x, dict)), default=0.0)
            alpha.append(
                {
                    "kind": "shadow",
                    "address": str(w_addr).lower(),
                    "label": f"{len(wins)} hits",
                    "hits": len(wins),
                    "tokens": toks[-8:],
                    "peak_mcap": pk,
                }
            )
        for d_addr, meta in (alpha_hunter.winner_devs or {}).items():
            if not isinstance(meta, dict):
                continue
            sym = str(meta.get("symbol") or "TOKEN")
            pk = float(meta.get("peak_mcap") or 0.0)
            alpha.append(
                {
                    "kind": "winner_dev",
                    "address": str(d_addr).lower(),
                    "label": f"${sym}",
                    "hits": 1,
                    "tokens": [sym],
                    "peak_mcap": pk,
                }
            )
        for r_addr, r_meta in (getattr(alpha_hunter, "rugger_devs", None) or {}).items():
            if not isinstance(r_meta, dict):
                continue
            rugs_list = r_meta.get("rugs") or []
            syms = [str(x.get("symbol") or "?") for x in rugs_list[-6:] if isinstance(x, dict)]
            cnt = int(r_meta.get("count") or len(rugs_list))
            alpha.append(
                {
                    "kind": "rugger_dev",
                    "address": str(r_addr).lower(),
                    "label": f"{cnt} rugs",
                    "hits": cnt,
                    "tokens": syms,
                    "peak_mcap": 0.0,
                }
            )

    # 3b. Вечный архив закрытых сделок (идемпотентный upsert в D1 trade_outcomes — защита от 48ч амнезии и сбоев сети)
    outcomes: list[dict[str, Any]] = []
    if trader_stats is not None:
        raw_closed = list(getattr(trader_stats, "recent_closed", [])[-80:])
        for item in raw_closed:
            if not isinstance(item, dict) or not item.get("token_address"):
                continue
            ca_l = str(item["token_address"]).lower()
            rec_tr = (fomo_radar.tracked_alerts.get(ca_l) if fomo_radar is not None else None) or {}
            outcomes.append(
                {
                    "ca": ca_l,
                    "symbol": str(item.get("symbol") or "TOKEN"),
                    "alerted": bool(item.get("alerted")),
                    "entry_mcap": float(item.get("entry_mcap") or 0.0),
                    "peak_mcap": float(item.get("peak_mcap") or 0.0),
                    "last_mcap": float(item.get("last_mcap") or 0.0),
                    "last_liq": float(item.get("last_liq") or 0.0),
                    "peak_mult": float(item.get("peak_mult") or 0.0),
                    "is_rug": bool(item.get("is_rug")),
                    "buyers": list(item.get("buyers") or [])[:15],
                    "creator_wallet": str(item.get("creator_wallet") or rec_tr.get("creator_wallet") or "").lower(),
                    "bundle_pct": float(item.get("bundle_pct") or 0.0),
                    "closed_at": int(item.get("closed_at") or time.time()),
                }
            )

    # 4. Recent alert cards (для мгновенных вкладок на Edge)
    cards: list[dict[str, Any]] = []
    if fomo_radar is not None:
        ca_by_card: dict[str, tuple[str, int | None, float]] = {}
        for ca, rec in (fomo_radar.tracked_alerts or {}).items():
            em = float(rec.get("entry_mcap") or 0.0)
            for t in rec.get("targets") or []:
                if len(t) >= 2:
                    ck = f"{t[0]}:{int(t[1])}"
                    th = int(t[2]) if len(t) >= 3 and t[2] is not None else None
                    ca_by_card[ck] = (str(ca).lower(), th, em)
        for ck, entry in list((fomo_radar.alert_cache or {}).items())[-40:]:
            if not isinstance(entry, dict) or not entry.get("html"):
                continue
            if ck not in ca_by_card:
                continue
            ca_l, th, em = ca_by_card[ck]
            parts = ck.split(":", 1)
            if len(parts) != 2:
                continue
            cards.append(
                {
                    "card_key": ck,
                    "ca": ca_l,
                    "chat_id": parts[0],
                    "msg_id": int(parts[1]),
                    "thread_id": th,
                    "is_photo": bool(entry.get("is_photo", False)),
                    "entry_mcap": em,
                    "overview_html": str(entry["html"]),
                    "markup": entry.get("markup"),
                    "active_tab": "overview",
                }
            )

    return {
        "heartbeat": heartbeat,
        "signals": signals,
        "cards": cards,
        "traders": traders,
        "alpha": alpha,
        "outcomes": outcomes,
    }
