from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import html
import logging
import time
from typing import Any
import weakref

import httpx

logger = logging.getLogger("dexscreener-bot")

_GT_NET_MAP: dict[str, str] = {
    "solana": "solana",
    "base": "base",
    "bsc": "bsc",
    "ethereum": "eth",
    "eth": "eth",
}

_EXPLORER_BASE: dict[str, str] = {
    "solana": "https://solscan.io",
    "base": "https://basescan.org",
    "bsc": "https://bscscan.com",
    "ethereum": "https://etherscan.io",
    "eth": "https://etherscan.io",
}

_TRADES_CACHE: dict[str, tuple[float, list[dict[str, Any]]]] = {}
_TRADES_SEMS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore] = (
    weakref.WeakKeyDictionary()
)


def _get_trades_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _TRADES_SEMS.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(2)
        _TRADES_SEMS[loop] = sem
    return sem


def _fmt_usd(val: float) -> str:
    abs_v = abs(float(val or 0.0))
    if abs_v >= 1_000_000.0:
        return f"${abs_v / 1_000_000.0:.1f}M"
    if abs_v >= 1_000.0:
        return f"${abs_v / 1_000.0:.1f}K"
    return f"${abs_v:.0f}"


def _short_addr(addr: str) -> str:
    s = str(addr or "").strip()
    if len(s) > 10:
        return f"{s[:4]}..{s[-4:]}"
    return s


def _explorer_url(chain: str, addr: str, kind: str = "token") -> str:
    ch = str(chain or "").strip().lower()
    base = _EXPLORER_BASE.get(ch, "https://solscan.io")
    a = str(addr or "").strip()
    if ch == "solana":
        seg = "token" if kind == "token" else "account"
    else:
        seg = "token" if kind == "token" else "address"
    return f"{base}/{seg}/{a}"


def _parse_trade_ts(raw_ts: Any) -> float:
    if isinstance(raw_ts, (int, float)):
        v = float(raw_ts)
        return v / 1000.0 if v > 1e12 else v
    s = str(raw_ts or "").strip()
    if not s:
        return 0.0
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        try:
            v = float(s)
            return v / 1000.0 if v > 1e12 else v
        except ValueError:
            return 0.0


async def fetch_pool_trades_cached(
    client: httpx.AsyncClient,
    chain: str,
    pool_address: str,
    *,
    ttl_sec: float = 30.0,
    min_usd: float = 100.0,
) -> list[dict[str, Any]]:
    ch = str(chain or "").strip().lower()
    net = _GT_NET_MAP.get(ch)
    pool_raw = str(pool_address or "").strip()
    if not net or not pool_raw:
        return []
    pool_req = pool_raw if net == "solana" else pool_raw.lower()
    min_usd_int = max(0, int(min_usd))
    cache_key = f"{net}:{pool_req}:{min_usd_int}"

    now = time.time()
    cached = _TRADES_CACHE.get(cache_key)
    if cached and (now - cached[0]) < ttl_sec:
        return list(cached[1])

    sem = _get_trades_semaphore()
    async with sem:
        now = time.time()
        cached = _TRADES_CACHE.get(cache_key)
        if cached and (now - cached[0]) < ttl_sec:
            return list(cached[1])

        url = (
            f"https://api.geckoterminal.com/api/v2/networks/{net}/pools/{pool_req}/trades"
            f"?trade_volume_in_usd_greater_than={min_usd_int}"
        )
        try:
            resp = await client.get(
                url,
                headers={"Accept": "application/json", "User-Agent": "hex-oracle/12.0"},
                timeout=6.0,
            )
            if resp.status_code != 200:
                return []
            payload = resp.json()
        except Exception as exc:
            logger.debug("GeckoTerminal trades fetch failed (%s %s): %s", net, pool_req[:10], type(exc).__name__)
            return []

        rows = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            return []

        out: list[dict[str, Any]] = []
        for item in rows:
            if not isinstance(item, dict):
                continue
            attrs = item.get("attributes")
            if not isinstance(attrs, dict):
                continue
            kind = str(attrs.get("kind") or "").strip().lower()
            if kind not in ("buy", "sell"):
                continue
            wallet = str(attrs.get("tx_from_address") or "").strip()
            if not wallet:
                continue
            try:
                usd = float(attrs.get("volume_in_usd") or 0.0)
            except (TypeError, ValueError):
                continue
            ts = _parse_trade_ts(attrs.get("block_timestamp"))
            if usd <= 0.0 or ts <= 0.0:
                continue
            tx = str(attrs.get("tx_hash") or "").strip()
            out.append({
                "kind": kind,
                "wallet": wallet,
                "usd": usd,
                "ts": ts,
                "tx": tx,
            })

        if len(_TRADES_CACHE) > 500:
            cutoff = now - max(ttl_sec, 60.0)
            for k in [ck for ck, (cts, _) in _TRADES_CACHE.items() if cts < cutoff][:200]:
                _TRADES_CACHE.pop(k, None)
            if len(_TRADES_CACHE) > 500:
                for k in list(_TRADES_CACHE.keys())[:100]:
                    _TRADES_CACHE.pop(k, None)

        _TRADES_CACHE[cache_key] = (time.time(), out)
        return list(out)


def _densest_window(buys: list[dict[str, Any]], max_span_sec: float) -> list[dict[str, Any]]:
    if not buys:
        return []
    ordered = sorted(buys, key=lambda r: float(r.get("ts") or 0.0))
    best_slice: list[dict[str, Any]] = []
    best_score: tuple[int, float] = (0, 0.0)
    left = 0
    for right in range(len(ordered)):
        r_ts = float(ordered[right]["ts"])
        while left <= right and (r_ts - float(ordered[left]["ts"])) > max_span_sec:
            left += 1
        cur = ordered[left : right + 1]
        uniq = {str(x["wallet"]).lower() for x in cur}
        tot = sum(float(x["usd"]) for x in cur)
        score = (len(uniq), tot)
        if score > best_score:
            best_score = score
            best_slice = cur
    return best_slice


async def _evm_get_tx_count(
    client: httpx.AsyncClient,
    rpc_url: str,
    wallet_addr: str,
) -> int | None:
    try:
        resp = await client.post(
            rpc_url,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_getTransactionCount",
                "params": [wallet_addr, "latest"],
            },
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=4.0,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        res = payload.get("result") if isinstance(payload, dict) and not payload.get("error") else None
        if isinstance(res, str) and res.startswith("0x") and len(res) > 2:
            return int(res, 16)
    except Exception:
        return None
    return None


class BackstageRadar:
    def __init__(self) -> None:
        self.mc_hist: dict[str, list[tuple[float, float]]] = {}
        self.anatomy_last_ts: dict[str, float] = {}
        self.anatomy_count: dict[str, int] = {}
        self.cluster_last_check_ts: dict[str, float] = {}
        self.cluster_last_alert_ts: dict[str, float] = {}
        self.funder_cache: dict[str, tuple[float, str]] = {}

    def record_mcap_sample(self, ca_low: str, mcap: float, now_ts: float | None = None) -> None:
        key = str(ca_low or "").strip().lower()
        val = float(mcap or 0.0)
        if not key or val <= 0.0:
            return
        ts = time.time() if now_ts is None else float(now_ts)
        if key not in self.mc_hist and len(self.mc_hist) >= 400:
            oldest_k = min(self.mc_hist.keys(), key=lambda k: self.mc_hist[k][-1][0] if self.mc_hist[k] else 0.0)
            self.mc_hist.pop(oldest_k, None)
            self.anatomy_last_ts.pop(oldest_k, None)
            self.anatomy_count.pop(oldest_k, None)
            self.cluster_last_check_ts.pop(oldest_k, None)
            self.cluster_last_alert_ts.pop(oldest_k, None)
        cutoff = ts - 1080.0
        hist = [(t, m) for t, m in self.mc_hist.get(key, []) if t >= cutoff and m > 0.0]
        hist.append((ts, val))
        if len(hist) > 40:
            hist = hist[-40:]
        self.mc_hist[key] = hist

    def mark_anatomy_sent(self, ca_low: str, now_ts: float | None = None) -> None:
        key = str(ca_low or "").strip().lower()
        if not key:
            return
        ts = time.time() if now_ts is None else float(now_ts)
        self.anatomy_last_ts[key] = ts
        self.anatomy_count[key] = self.anatomy_count.get(key, 0) + 1

    def detect_sharp_move(
        self,
        ca_low: str,
        cur_mcap: float,
        entry_mcap: float,
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        key = str(ca_low or "").strip().lower()
        cur = float(cur_mcap or 0.0)
        entry = float(entry_mcap or 0.0)
        if not key or cur <= 0.0 or entry <= 0.0:
            return None
        ts = time.time() if now_ts is None else float(now_ts)
        if self.anatomy_count.get(key, 0) >= 3:
            return None
        last_ts = self.anatomy_last_ts.get(key, 0.0)
        if last_ts > 0.0 and (ts - last_ts) < 720.0:
            return None

        hist = self.mc_hist.get(key) or []
        window = [(t, m) for t, m in hist if (ts - 900.0) < t < (ts - 45.0) and m > 0.0]
        if not window:
            return None

        high_t, window_high = max(window, key=lambda x: x[1])
        low_t, window_low = min(window, key=lambda x: x[1])

        if window_high >= entry * 0.70 and cur <= window_high * 0.74:
            pct = round(((cur - window_high) / window_high) * 100.0, 1)
            window_min = max(1, int(round((ts - high_t) / 60.0)))
            return {"kind": "dump", "pct": pct, "ref_mcap": window_high, "window_min": window_min}

        if cur >= window_low * 1.32:
            pct = round(((cur - window_low) / window_low) * 100.0, 1)
            window_min = max(1, int(round((ts - low_t) / 60.0)))
            return {"kind": "impulse", "pct": pct, "ref_mcap": window_low, "window_min": window_min}

        return None

    def analyze_candle_trades(
        self,
        trades: list[dict[str, Any]],
        move_kind: str,
        *,
        known_smart: dict[str, str],
        creator_wallet: str = "",
        now_ts: float | None = None,
        window_sec: float = 900.0,
    ) -> dict[str, Any] | None:
        ts = time.time() if now_ts is None else float(now_ts)
        kind_m = str(move_kind or "").strip().lower()
        smart_map = {
            str(k).strip().lower(): str(v).strip()
            for k, v in (known_smart or {}).items()
            if str(k).strip()
        }
        cw_clean = str(creator_wallet or "").strip()
        if cw_clean:
            smart_map.setdefault(cw_clean.lower(), "Dev")

        min_ts = ts - float(window_sec)
        max_ts = ts + 30.0

        total_buy_usd = 0.0
        total_sell_usd = 0.0
        buyers: set[str] = set()
        sellers: set[str] = set()
        sell_by_wallet: dict[str, float] = {}
        recent_3m_buy_usd = 0.0
        recent_3m_sell_usd = 0.0
        dip_buy_by_wallet: dict[str, float] = {}
        smart_buy_usd = 0.0
        smart_sell_usd = 0.0
        smart_buyers: list[str] = []
        smart_buyers_seen: set[str] = set()
        smart_sellers: list[str] = []
        smart_sellers_seen: set[str] = set()

        for tr in trades or []:
            if not isinstance(tr, dict):
                continue
            tr_ts = float(tr.get("ts") or 0.0)
            if tr_ts < min_ts or tr_ts > max_ts:
                continue
            side = str(tr.get("kind") or "").strip().lower()
            w_raw = str(tr.get("wallet") or "").strip()
            usd = float(tr.get("usd") or 0.0)
            if side not in ("buy", "sell") or not w_raw or usd <= 0.0:
                continue
            w_low = w_raw.lower()
            age = ts - tr_ts
            label = smart_map.get(w_low)

            if side == "buy":
                total_buy_usd += usd
                buyers.add(w_low)
                if age <= 180.0:
                    recent_3m_buy_usd += usd
                if age <= 240.0:
                    dip_buy_by_wallet[w_low] = dip_buy_by_wallet.get(w_low, 0.0) + usd
                if label is not None:
                    smart_buy_usd += usd
                    lbl = label or _short_addr(w_raw)
                    if lbl not in smart_buyers_seen:
                        smart_buyers_seen.add(lbl)
                        smart_buyers.append(lbl)
            else:
                total_sell_usd += usd
                sellers.add(w_low)
                sell_by_wallet[w_low] = sell_by_wallet.get(w_low, 0.0) + usd
                if age <= 180.0:
                    recent_3m_sell_usd += usd
                if label is not None:
                    smart_sell_usd += usd
                    lbl = label or _short_addr(w_raw)
                    if lbl not in smart_sellers_seen:
                        smart_sellers_seen.add(lbl)
                        smart_sellers.append(lbl)

        total_vol = total_buy_usd + total_sell_usd
        buy_ratio = (total_buy_usd / total_vol) if total_vol > 0.0 else 0.0
        top2_sell_sum = sum(sorted(sell_by_wallet.values(), reverse=True)[:2])
        top2_sell_share = (top2_sell_sum / total_sell_usd) if total_sell_usd > 0.0 else 0.0
        large_dip_buyers = sum(1 for v in dip_buy_by_wallet.values() if v >= 500.0)

        metrics: dict[str, Any] = {
            "total_buy_usd": round(total_buy_usd, 1),
            "total_sell_usd": round(total_sell_usd, 1),
            "buy_ratio": round(buy_ratio, 3),
            "unique_buyers": len(buyers),
            "unique_sellers": len(sellers),
            "top2_sell_share": round(top2_sell_share, 3),
            "smart_buy_usd": round(smart_buy_usd, 1),
            "smart_sell_usd": round(smart_sell_usd, 1),
            "smart_buyers": smart_buyers,
            "smart_sellers": smart_sellers,
            "recent_3m_buy_usd": round(recent_3m_buy_usd, 1),
            "recent_3m_sell_usd": round(recent_3m_sell_usd, 1),
            "large_dip_buyers": large_dip_buyers,
        }

        if kind_m == "dump":
            if total_sell_usd >= 2000.0 and (
                smart_sell_usd >= total_sell_usd * 0.30
                or smart_sell_usd >= 1200.0
                or top2_sell_share >= 0.55
            ):
                return {"verdict": "insider_dump", **metrics}
            if top2_sell_share < 0.45 and (
                smart_buy_usd >= 800.0
                or (
                    large_dip_buyers >= 2
                    and recent_3m_buy_usd >= max(1500.0, recent_3m_sell_usd * 0.90)
                )
            ):
                return {"verdict": "dip_absorbed", **metrics}
            return None

        if kind_m == "impulse":
            if buy_ratio >= 0.62 and (
                smart_buy_usd >= 800.0
                or (len(buyers) >= 7 and total_buy_usd >= 5000.0)
            ):
                return {"verdict": "smart_impulse", **metrics}
            return None

        return None

    async def check_midchart_cluster(
        self,
        client: httpx.AsyncClient,
        chain: str,
        ca: str,
        pool_address: str,
        *,
        exclude_wallets: set[str],
        known_insider_funders: set[str],
        helius_api_key: str = "",
        evm_rpc_url: str = "",
        now_ts: float | None = None,
    ) -> dict[str, Any] | None:
        ts = time.time() if now_ts is None else float(now_ts)
        ch = str(chain or "").strip().lower()
        if ch == "eth":
            ch = "ethereum"
        ca_low = str(ca or "").strip().lower()
        if not ca_low or not pool_address:
            return None

        last_chk = self.cluster_last_check_ts.get(ca_low, 0.0)
        if last_chk > 0.0 and (ts - last_chk) < 240.0:
            return None
        last_alert = self.cluster_last_alert_ts.get(ca_low, 0.0)
        if last_alert > 0.0 and (ts - last_alert) < 1800.0:
            return None

        if ch == "solana":
            from solana_explorer import (
                KNOWN_CEX_AND_ROUTERS,
                get_solana_first_funder,
                has_helius_budget,
            )

            if not str(helius_api_key or "").strip() or not has_helius_budget(16):
                return None
        elif ch in ("base", "bsc", "ethereum"):
            if not str(evm_rpc_url or "").strip():
                return None
        else:
            return None

        if len(self.cluster_last_check_ts) > 400:
            for old_ck in sorted(self.cluster_last_check_ts, key=self.cluster_last_check_ts.get)[:100]:
                self.cluster_last_check_ts.pop(old_ck, None)
                self.cluster_last_alert_ts.pop(old_ck, None)
        self.cluster_last_check_ts[ca_low] = ts
        trades = await fetch_pool_trades_cached(client, ch, pool_address, min_usd=100.0)
        if not trades:
            return None

        excl = {str(w).strip().lower() for w in (exclude_wallets or set()) if str(w).strip()}
        buys = [
            tr
            for tr in trades
            if tr.get("kind") == "buy"
            and float(tr.get("usd") or 0.0) >= 250.0
            and (ts - 720.0) <= float(tr.get("ts") or 0.0) <= (ts + 30.0)
            and str(tr.get("wallet") or "").strip().lower() not in excl
        ]
        win_span = 180.0 if ch == "solana" else 120.0
        win_buys = _densest_window(buys, win_span)
        if not win_buys:
            return None

        by_wallet: dict[str, tuple[str, float]] = {}
        for tr in win_buys:
            w_orig = str(tr["wallet"]).strip()
            w_low = w_orig.lower()
            prev_orig, prev_usd = by_wallet.get(w_low, (w_orig, 0.0))
            by_wallet[w_low] = (prev_orig, prev_usd + float(tr["usd"]))

        known_funders_low = {
            str(f).strip().lower() for f in (known_insider_funders or set()) if str(f).strip()
        }
        min_unique = 2 if (ch == "solana" and known_funders_low) else 3
        if len(by_wallet) < min_unique:
            return None

        candidates = sorted(by_wallet.items(), key=lambda kv: kv[1][1], reverse=True)[:6]

        if ch == "solana":
            if len(self.funder_cache) > 1000:
                cutoff = ts - 3600.0
                for fk in [k for k, (fts, _) in self.funder_cache.items() if fts < cutoff][:300]:
                    self.funder_cache.pop(fk, None)

            funder_groups: dict[str, tuple[str, list[tuple[str, float]]]] = {}
            for w_low, (w_orig, w_usd) in candidates:
                cached = self.funder_cache.get(w_low)
                if cached and (ts - cached[0]) < 3600.0:
                    funder = cached[1]
                else:
                    if not has_helius_budget(3):
                        break
                    funder = await get_solana_first_funder(client, w_orig, helius_api_key)
                    self.funder_cache[w_low] = (ts, funder or "")
                if not funder or funder in KNOWN_CEX_AND_ROUTERS or funder.lower() == w_low:
                    continue
                f_low = funder.lower()
                if f_low not in funder_groups:
                    funder_groups[f_low] = (funder, [])
                funder_groups[f_low][1].append((w_orig, w_usd))

            best_known: tuple[str, list[tuple[str, float]], float] | None = None
            best_new: tuple[str, list[tuple[str, float]], float] | None = None
            for f_low, (f_orig, items) in funder_groups.items():
                total = sum(u for _, u in items)
                if f_low in known_funders_low and len(items) >= 2:
                    if best_known is None or (len(items), total) > (len(best_known[1]), best_known[2]):
                        best_known = (f_orig, items, total)
                elif len(items) >= 3 and total >= 1200.0:
                    if best_new is None or (len(items), total) > (len(best_new[1]), best_new[2]):
                        best_new = (f_orig, items, total)

            if best_known is not None:
                f_orig, items, total = best_known
                self.cluster_last_alert_ts[ca_low] = ts
                return {
                    "kind": "funder_cluster",
                    "funder": f_orig,
                    "wallets": [w for w, _ in items],
                    "total_usd": round(total, 1),
                    "matched_known": True,
                }
            if best_new is not None:
                f_orig, items, total = best_new
                self.cluster_last_alert_ts[ca_low] = ts
                return {
                    "kind": "funder_cluster",
                    "funder": f_orig,
                    "wallets": [w for w, _ in items],
                    "total_usd": round(total, 1),
                    "matched_known": False,
                }
            return None

        # EVM fresh wallet cluster: single JSON-RPC batch (eth_getTransactionCount + eth_getCode EOA check)
        batch_payload: list[dict[str, Any]] = []
        for idx, (_, (w_orig, _)) in enumerate(candidates):
            batch_payload.append({"jsonrpc": "2.0", "id": idx * 2 + 1, "method": "eth_getTransactionCount", "params": [w_orig, "latest"]})
            batch_payload.append({"jsonrpc": "2.0", "id": idx * 2 + 2, "method": "eth_getCode", "params": [w_orig, "latest"]})
        nonces_by_id: dict[int, int | None] = {}
        codes_by_id: dict[int, str] = {}
        try:
            resp_b = await client.post(
                evm_rpc_url,
                json=batch_payload,
                headers={"Content-Type": "application/json"},
                timeout=6.0,
            )
            if resp_b.status_code == 200:
                body_b = resp_b.json()
                if isinstance(body_b, list):
                    for item in body_b:
                        if not isinstance(item, dict) or item.get("error"):
                            continue
                        rid = int(item.get("id") or 0)
                        res_v = item.get("result")
                        if rid % 2 == 1:
                            try:
                                nonces_by_id[rid] = int(str(res_v), 16) if isinstance(res_v, str) and res_v.startswith("0x") else None
                            except ValueError:
                                nonces_by_id[rid] = None
                        else:
                            codes_by_id[rid] = str(res_v or "").strip().lower()
        except Exception:
            return None
        fresh_items: list[tuple[str, float, int]] = []
        for idx, (_, (w_orig, w_usd)) in enumerate(candidates):
            nonce = nonces_by_id.get(idx * 2 + 1)
            code = codes_by_id.get(idx * 2 + 2, "")
            # Reject smart contracts / routers / AA wallets (must be pure EOA)
            if code not in ("", "0x"):
                continue
            if nonce is not None and 0 <= nonce <= 15:
                fresh_items.append((w_orig, w_usd, nonce))

        total_fresh = sum(u for _, u, _ in fresh_items)
        if len(fresh_items) >= 3 and total_fresh >= 1500.0:
            self.cluster_last_alert_ts[ca_low] = ts
            return {
                "kind": "fresh_cluster",
                "wallets": [w for w, _, _ in fresh_items],
                "total_usd": round(total_fresh, 1),
                "max_nonce": max(n for _, _, n in fresh_items),
            }
        return None


def format_backstage_reply_html(
    kind: str,
    sym: str,
    chain: str,
    ca: str,
    cur_mcap: float,
    entry_mcap: float,
    info: dict[str, Any],
) -> str:
    k = str(kind or "").strip().lower()
    sym_clean = str(sym or "TOKEN").strip().lstrip("$") or "TOKEN"
    sym_e = html.escape(sym_clean, quote=True)
    tok_url = html.escape(_explorer_url(chain, ca, "token"), quote=True)
    mc_str = _fmt_usd(cur_mcap)
    mult_str = ""
    if float(entry_mcap or 0.0) > 0.0 and float(cur_mcap or 0.0) > 0.0:
        mult = float(cur_mcap) / float(entry_mcap)
        mult_str = f" (<code>{mult:.2f}x</code>)"

    data = info or {}
    if k == "insider_dump":
        sell_usd = _fmt_usd(float(data.get("total_sell_usd") or 0.0))
        top2_pct = int(round(float(data.get("top2_sell_share") or 0.0) * 100.0))
        pct_v = data.get("pct")
        pct_tag = f"{float(pct_v):+.0f}% · " if pct_v is not None and float(pct_v) != 0.0 else ""
        sellers = [html.escape(str(s), quote=True) for s in (data.get("smart_sellers") or [])[:3] if str(s).strip()]
        who_part = f"Sold: {', '.join(sellers)} · " if sellers else ""
        return (
            f'🔴 <b>INSIDER DUMP · ${sym_e}</b>  <code>{pct_tag}-{sell_usd}</code>\n'
            f'<blockquote>{who_part}Top-2 <code>{top2_pct}%</code> · <b>MC</b> <code>{mc_str}</code>{mult_str} · <a href="{tok_url}">Explorer</a></blockquote>'
        )

    if k == "dip_absorbed":
        r3_buy = _fmt_usd(float(data.get("recent_3m_buy_usd") or 0.0))
        r3_sell = _fmt_usd(float(data.get("recent_3m_sell_usd") or 0.0))
        buyers = [html.escape(str(b), quote=True) for b in (data.get("smart_buyers") or [])[:3] if str(b).strip()]
        tail = f"Smart: {', '.join(buyers)}" if buyers else f"Dip buyers <code>{int(data.get('large_dip_buyers') or 0)}</code>"
        return (
            f'🟢 <b>DIP ABSORBED · ${sym_e}</b>  <code>3m +{r3_buy} / -{r3_sell}</code>\n'
            f'<blockquote>{tail} · <b>MC</b> <code>{mc_str}</code>{mult_str} · <a href="{tok_url}">Explorer</a></blockquote>'
        )

    if k == "smart_impulse":
        buy_pct = int(round(float(data.get("buy_ratio") or 0.0) * 100.0))
        buy_usd = _fmt_usd(float(data.get("total_buy_usd") or 0.0))
        u_buyers = int(data.get("unique_buyers") or 0)
        buyers = [html.escape(str(b), quote=True) for b in (data.get("smart_buyers") or [])[:3] if str(b).strip()]
        smart_part = f" · {', '.join(buyers)}" if buyers else ""
        return (
            f'⚡ <b>SMART IMPULSE · ${sym_e}</b>  <code>+{buy_usd} · {buy_pct}% B</code>\n'
            f'<blockquote><code>{u_buyers}</code> buyers{smart_part} · <b>MC</b> <code>{mc_str}</code>{mult_str} · <a href="{tok_url}">Explorer</a></blockquote>'
        )

    if k == "funder_cluster":
        funder = str(data.get("funder") or "").strip()
        funder_url = html.escape(_explorer_url(chain, funder, "account"), quote=True)
        short_f = html.escape(_short_addr(funder), quote=True)
        n_w = len(data.get("wallets") or [])
        total_usd = _fmt_usd(float(data.get("total_usd") or 0.0))
        known_bit = "Known insider funder · " if data.get("matched_known") else ""
        return (
            f'🔀 <b>CLUSTER IN · ${sym_e}</b>  <code>{n_w} wallets · +{total_usd}</code>\n'
            f'<blockquote>{known_bit}Same funder <a href="{funder_url}"><code>{short_f}</code></a> · <b>MC</b> <code>{mc_str}</code>{mult_str}</blockquote>'
        )

    if k == "fresh_cluster":
        n_w = len(data.get("wallets") or [])
        total_usd = _fmt_usd(float(data.get("total_usd") or 0.0))
        max_n = int(data.get("max_nonce") or 0)
        return (
            f'🔀 <b>FRESH CLUSTER · ${sym_e}</b>  <code>{n_w} fresh · +{total_usd}</code>\n'
            f'<blockquote>Max nonce <code>{max_n}</code> · <b>MC</b> <code>{mc_str}</code>{mult_str} · <a href="{tok_url}">Explorer</a></blockquote>'
        )

    return (
        f'📡 <b>FLOW SIGNAL · ${sym_e}</b>\n'
        f'<blockquote><b>MC</b> <code>{mc_str}</code>{mult_str} · <a href="{tok_url}">Explorer</a></blockquote>'
    )
