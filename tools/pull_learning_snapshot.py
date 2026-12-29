from __future__ import annotations

"""
Deterministic (0-LLM, 0-hallucination) snapshot analyzer for HEX // ORACLE.
Pulls live telemetry, setup EV ledger, and D1 learning summary from private Cloudflare Edge,
then writes clean Markdown reports directly into the private Obsidian vault
(~/Documents/HEX-Oracle-Brain).

NEVER posts to Telegram. NEVER writes secrets to disk.
"""

import argparse
import os
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

DEFAULT_VAULT = Path.home() / "Documents" / "HEX-Oracle-Brain"
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
from trader_stats import compute_sim_trade_roi


def _record_sim_roi(rec: dict[str, Any]) -> float:
    em = float(rec.get("entry_mcap") or 0.0)
    cm = float(rec.get("cur_mcap") or 0.0)
    pm = float(rec.get("max_mult") or 1.0)
    cur_m = (cm / em) if (em > 0.0 and cm > 0.0) else 0.0
    return compute_sim_trade_roi(
        pm,
        cur_m,
        is_rug=(str(rec.get("outcome") or "") == "rug"),
        lead_exited=bool(rec.get("lead_exited")),
    )


def _load_dotenv(env_path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not env_path.exists():
        return out
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        s = raw.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


def _fmt_usd(v: float | int | None) -> str:
    x = float(v or 0.0)
    if x >= 1_000_000:
        return f"${x / 1_000_000:.2f}M"
    if x >= 1_000:
        return f"${x / 1_000:.1f}K"
    return f"${x:.0f}"


def _fmt_ts_utc(ts: Any) -> str:
    try:
        value = float(ts or 0.0)
    except (TypeError, ValueError):
        return "—"
    if value <= 0.0:
        return "—"
    return datetime.fromtimestamp(value, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")


def _runner_win_parts(win: Any) -> tuple[str, str, str, str]:
    if not isinstance(win, dict):
        return ("TOKEN", "—", "×?", "")
    symbol = str(win.get("symbol") or win.get("sym") or "TOKEN").strip() or "TOKEN"
    entry = _fmt_usd(win.get("entry_mcap")) if win.get("entry_mcap") else "—"
    try:
        raw_mult = win.get("mult")
        if raw_mult is None:
            raw_mult = win.get("peak_mult")
        mult_v = float(raw_mult or 0.0)
        mult = f"×{mult_v:.2f}" if mult_v > 0.0 else "×?"
    except (TypeError, ValueError):
        mult = "×?"
    ca = str(win.get("ca") or win.get("token") or "").strip()
    return (symbol, entry, mult, ca)


def _runner_wins_short(wins: Any) -> str:
    items = wins if isinstance(wins, list) else []
    labels: list[str] = []
    for win in items:
        symbol, _entry, mult, _ca = _runner_win_parts(win)
        labels.append(f"`${symbol}` {mult}")
    return ", ".join(labels) if labels else "—"


def _runner_wins_lines(wins: Any) -> list[str]:
    items = wins if isinstance(wins, list) else []
    if not items:
        return ["_Ракеты в D1 не записаны._"]
    lines = [
        "| Тикер | Entry MC | Пик | Когда UTC | CA |",
        "|---|---:|---:|---|---|",
    ]
    for win in items:
        symbol, entry, mult, ca = _runner_win_parts(win)
        ts = _fmt_ts_utc(win.get("ts") if isinstance(win, dict) else 0)
        ca_s = f"`{ca}`" if ca else "—"
        lines.append(f"| `${symbol}` | {entry} | {mult} | `{ts}` | {ca_s} |")
    return lines


def _short_addr(addr: str) -> str:
    s = str(addr or "").strip()
    if len(s) > 12:
        return f"{s[:6]}..{s[-4:]}"
    return s or "—"


def _is_hold_alive(rec: dict[str, Any]) -> bool:
    """True when signal is not rugged, not dumped <50% of peak (unless still >=1.2x entry), and holds entry."""
    if str(rec.get("outcome") or "") == "rug":
        return False
    entry = float(rec.get("entry_mcap") or 0.0)
    cur = float(rec.get("cur_mcap") or 0.0)
    peak = float(rec.get("peak_mcap") or entry)
    if entry <= 0.0 or cur <= 0.0:
        return False
    if cur >= entry * 1.2:
        return True
    return cur >= entry and (peak <= 0.0 or cur >= peak * 0.50)


def _ledger_path_label(rec: dict[str, Any]) -> str:
    outcome = str(rec.get("outcome") or "")
    entry = float(rec.get("entry_mcap") or 0.0)
    peak = float(rec.get("peak_mcap") or 0.0)
    cur = float(rec.get("cur_mcap") or 0.0)
    max_mult = float(rec.get("max_mult") or 1.0)
    if outcome == "rug":
        return "раг"
    if cur <= 0.0:
        return "—"
    if max_mult >= 2.0 and peak > 0.0 and cur < peak * 0.50:
        return "слив после пика"
    if entry > 0.0 and cur < entry:
        return "ниже входа"
    return "держится"


def _ledger_path_rich(rec: dict[str, Any]) -> str:
    """Path label enriched with drawdown (min_mcap), 5m checkpoint (mc_5m), and lead exit when present."""
    parts: list[str] = [_ledger_path_label(rec)]
    entry = float(rec.get("entry_mcap") or 0.0)
    min_mc = float(rec.get("min_mcap") or 0.0)
    if min_mc > 0.0:
        if entry > 0.0 and min_mc < entry * 0.98:
            dd_pct = ((min_mc / entry) - 1.0) * 100.0
            parts.append(f"Low {_fmt_usd(min_mc)} ({dd_pct:.0f}%)")
        else:
            parts.append(f"Low {_fmt_usd(min_mc)}")
    mc_5m = float(rec.get("mc_5m") or rec.get("mcap_5m") or 0.0)
    if mc_5m > 0.0:
        parts.append(f"5m {_fmt_usd(mc_5m)}")
    if bool(rec.get("lead_exited")):
        parts.append("вышел лид")
    if bool(rec.get("shadow_only")):
        parts.append("shadow")
    return " · ".join(parts)


def _ledger_anomaly_reason(rec: dict[str, Any]) -> str:
    """Flags physically impossible peaks (using max peak_liq/entry_liq/liq_usd — never discards drained rugs!)."""
    if not isinstance(rec, dict):
        return ""
    peak = float(rec.get("peak_mcap") or 0.0)
    em = float(rec.get("entry_mcap") or 0.0)
    if em <= 0.0 or peak > 5_000_000_000.0:
        return "invalid mcap"
    ref_liq = max(
        float(rec.get("peak_liq") or 0.0),
        float(rec.get("entry_liq") or 0.0),
        float(rec.get("liq_usd") or 0.0),
    )
    if peak > 0.0 and ref_liq > 0.0:
        ratio = peak / ref_liq
        if (ref_liq < 100_000.0 and ratio > 100.0) or ratio > 250.0:
            return f"glitch peak/liq {ratio:.0f}x"
    return ""


def _gmgn_ticker_link(rec: dict[str, Any]) -> str:
    sym = str(rec.get("symbol") or "TOKEN").strip().lstrip("$")
    ca = str(rec.get("ca") or "").strip()
    ch = str(rec.get("chain") or "").strip().lower()
    slug = {"solana": "sol", "sol": "sol", "base": "base", "bsc": "bsc", "bnb": "bsc", "ethereum": "eth", "eth": "eth", "xlayer": "xlayer", "x-layer": "xlayer", "ink": "ink"}.get(ch, "")
    if ca and slug:
        return f"[${sym}](https://gmgn.ai/{slug}/token/{ca})"
    return f"`${sym}`"


def _is_win_for_record(rec: dict[str, Any]) -> bool:
    """Microcaps require 2x+; high-MC / thesis calls (>= $500K or setup='thesis') count +35% as a win."""
    mm = float(rec.get("max_mult") or 1.0)
    em = float(rec.get("entry_mcap") or 0.0)
    setup = str(rec.get("setup") or "").strip().lower()
    if setup == "thesis" or em >= 500_000.0:
        return mm >= 1.35
    return mm >= 2.0


def _is_immature_open(rec: dict[str, Any], now_ts: float) -> bool:
    """Open signals younger than 6h are excluded from WR denominator & auto-cut verdicts."""
    if str(rec.get("outcome") or "").strip().lower() != "open":
        return False
    ts = float(rec.get("ts") or 0.0)
    return ts > 0.0 and (now_ts - ts) < 6 * 3600.0


def _ledger_dump_after_peak_lines(ledger: dict[str, Any]) -> list[str]:
    rows: list[dict[str, Any]] = []
    for rec in (ledger or {}).values():
        if (
            isinstance(rec, dict)
            and rec.get("entry_mcap")
            and not _ledger_anomaly_reason(rec)
            and (
                str(rec.get("outcome") or "") == "dumped_after_peak"
                or _ledger_path_label(rec) == "слив после пика"
                or (float(rec.get("max_mult") or 1.0) >= 2.0 and str(rec.get("outcome") or "") == "rug")
            )
        ):
            rows.append(rec)
    rows.sort(key=lambda x: float(x.get("ts") or 0.0), reverse=True)
    if not rows:
        return ["- Сейчас нет карточек, где пик был ≥2x, а текущая капа уже ниже половины ATH."]
    lines = [
        "| Тикер | Ветка | Сетап | Entry MC | ATH MC | Сейчас | Max × | Исход |",
        "|---|---|---|---:|---:|---:|---:|---|",
    ]
    for rec in rows:
        lines.append(
            f"| {_gmgn_ticker_link(rec)} | `{rec.get('source') or '—'}` | `{rec.get('setup')}` | "
            f"{_fmt_usd(rec.get('entry_mcap'))} | {_fmt_usd(rec.get('peak_mcap'))} | "
            f"{_fmt_usd(rec.get('cur_mcap'))} | ×{float(rec.get('max_mult') or 1.0):.2f} | `{rec.get('outcome')}` |"
        )
    return lines


def fetch_edge_data(base_url: str, secret: str) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    hdr = {"Authorization": f"Bearer {secret}", "Accept": "application/json"}
    state: dict[str, Any] = {}
    learning_7d: dict[str, Any] = {}
    private_state: dict[str, Any] = {}
    with httpx.Client(headers=hdr, timeout=15.0) as client:
        r1 = client.get(f"{base_url.rstrip('/')}/api/state")
        if r1.status_code == 200:
            data = r1.json()
            if isinstance(data, dict):
                state = data
        r2 = client.get(f"{base_url.rstrip('/')}/api/learning/summary", params={"days": 7})
        if r2.status_code == 200:
            data2 = r2.json()
            if isinstance(data2, dict):
                learning_7d = data2
        r3 = client.get(f"{base_url.rstrip('/')}/api/private/state")
        if r3.status_code == 200:
            data3 = r3.json()
            if isinstance(data3, dict):
                private_state = data3
    return state, learning_7d, private_state


def aggregate_setup_ev(ledger: dict[str, Any], now_ts: float | None = None) -> list[dict[str, Any]]:
    cur_ts = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for rec in (ledger or {}).values():
        if not isinstance(rec, dict) or not rec.get("entry_mcap"):
            continue
        if _ledger_anomaly_reason(rec):
            continue
        key = (
            str(rec.get("source") or "unknown"),
            str(rec.get("setup") or "unknown"),
            str(rec.get("chain") or "unknown"),
        )
        buckets[key].append(rec)

    rows: list[dict[str, Any]] = []
    for (src, setup, chain), items in buckets.items():
        n = len(items)
        immature = sum(1 for x in items if _is_immature_open(x, cur_ts))
        mature_items = [x for x in items if not _is_immature_open(x, cur_ts)]
        denom = len(mature_items) if mature_items else 0
        wins_2x = sum(1 for x in items if _is_win_for_record(x))
        wins_5x = sum(1 for x in items if float(x.get("max_mult") or 1.0) >= 5.0)
        alive = sum(1 for x in items if _is_hold_alive(x))
        rugs = sum(1 for x in items if str(x.get("outcome") or "") == "rug")
        mults = [float(x.get("max_mult") or 1.0) for x in items]
        avg_m = sum(mults) / max(n, 1)
        med_m = statistics.median(mults) if mults else 1.0
        wr_pct = (wins_2x / denom * 100.0) if denom > 0 else 0.0
        hold_wr_pct = (alive / denom * 100.0) if denom > 0 else 0.0
        rug_pct = (rugs / denom * 100.0) if denom > 0 else 0.0
        sim_roi_pct = round(sum(_record_sim_roi(x) for x in mature_items) / denom, 1) if denom > 0 else 0.0
        rows.append(
            {
                "source": src,
                "setup": setup,
                "chain": chain,
                "count": n,
                "mature_count": denom,
                "immature_count": immature,
                "wins_2x": wins_2x,
                "wins_5x": wins_5x,
                "alive": alive,
                "rugs": rugs,
                "wr_pct": wr_pct,
                "hold_wr_pct": hold_wr_pct,
                "rug_pct": rug_pct,
                "avg_mult": avg_m,
                "med_mult": med_m,
                "sim_roi_pct": sim_roi_pct,
            }
        )
    rows.sort(key=lambda r: (r["count"], r["wr_pct"], r["avg_mult"]), reverse=True)
    return rows


RETIRED_OR_NOISE_SETUPS: set[str] = {
    "micro_cap",
    "early2",
    "proven_dev_launch",
    "insider_onchain",
    "insider_entry",
    "insider_solo",
    "thesis",
    "consensus",
}


def aggregate_setup_families(ledger: dict[str, Any], now_ts: float | None = None) -> list[dict[str, Any]]:
    """Aggregates valid non-anomaly ledger entries by setup family across all chains."""
    cur_ts = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in (ledger or {}).values():
        if not isinstance(rec, dict) or not rec.get("entry_mcap") or _ledger_anomaly_reason(rec):
            continue
        setup_k = str(rec.get("setup") or "unknown").strip().lower()
        buckets[setup_k].append(rec)

    rows: list[dict[str, Any]] = []
    for setup_k, items in buckets.items():
        n = len(items)
        chains = sorted({str(x.get("chain") or "unknown").strip().lower() for x in items})
        mature_items = [x for x in items if not _is_immature_open(x, cur_ts)]
        denom = len(mature_items)
        wins_2x = sum(1 for x in items if _is_win_for_record(x))
        wins_5x = sum(1 for x in items if float(x.get("max_mult") or 1.0) >= 5.0)
        alive = sum(1 for x in items if _is_hold_alive(x))
        rugs = sum(1 for x in items if str(x.get("outcome") or "") == "rug")
        mults = [float(x.get("max_mult") or 1.0) for x in items]
        sim_roi_pct = round(sum(_record_sim_roi(x) for x in mature_items) / denom, 1) if denom > 0 else 0.0
        rows.append(
            {
                "setup": setup_k,
                "chains": chains,
                "count": n,
                "mature_count": denom,
                "wins_2x": wins_2x,
                "wins_5x": wins_5x,
                "alive": alive,
                "rugs": rugs,
                "wr_pct": (wins_2x / denom * 100.0) if denom > 0 else 0.0,
                "hold_wr_pct": (alive / denom * 100.0) if denom > 0 else 0.0,
                "rug_pct": (rugs / denom * 100.0) if denom > 0 else 0.0,
                "avg_mult": sum(mults) / max(n, 1),
                "med_mult": statistics.median(mults) if mults else 1.0,
                "sim_roi_pct": sim_roi_pct,
            }
        )
    rows.sort(key=lambda r: (r["setup"] in RETIRED_OR_NOISE_SETUPS, -r["wr_pct"], -r["count"], -r["avg_mult"]))
    return rows


def aggregate_entry_quality_bands(ledger: dict[str, Any], now_ts: float | None = None) -> dict[str, list[dict[str, Any]]]:
    """Matured non-thesis stats split by entry liquidity and 5m momentum (mc_5m / entry_mcap)."""
    cur_ts = float(now_ts if now_ts is not None else datetime.now(timezone.utc).timestamp())
    liq_order = ["<$25K", "$25K–$50K", "$50K–$100K", ">$100K"]
    mc5_order = ["mc_5m >= 1.15×", "mc_5m 0.95–1.15×", "mc_5m < 0.95×"]
    liq_b: dict[str, list[dict[str, Any]]] = defaultdict(list)
    mc5_b: dict[str, list[dict[str, Any]]] = defaultdict(list)

    for rec in (ledger or {}).values():
        if not isinstance(rec, dict) or not rec.get("entry_mcap") or _ledger_anomaly_reason(rec):
            continue
        if _is_immature_open(rec, cur_ts):
            continue
        if str(rec.get("setup") or "").strip().lower() == "thesis":
            continue
        em = float(rec.get("entry_mcap") or 0.0)
        liq = float(rec.get("entry_liq") or rec.get("liq_usd") or 0.0)
        if liq > 0.0:
            if liq < 25_000.0:
                liq_b["<$25K"].append(rec)
            elif liq < 50_000.0:
                liq_b["$25K–$50K"].append(rec)
            elif liq < 100_000.0:
                liq_b["$50K–$100K"].append(rec)
            else:
                liq_b[">$100K"].append(rec)
        mc5 = float(rec.get("mc_5m") or 0.0)
        if mc5 > 0.0 and em > 0.0:
            ratio = mc5 / em
            if ratio >= 1.15:
                mc5_b["mc_5m >= 1.15×"].append(rec)
            elif ratio >= 0.95:
                mc5_b["mc_5m 0.95–1.15×"].append(rec)
            else:
                mc5_b["mc_5m < 0.95×"].append(rec)

    def _summarize(order: list[str], src: dict[str, list[dict[str, Any]]]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for lbl in order:
            items = src.get(lbl) or []
            if not items:
                continue
            n = len(items)
            w2 = sum(1 for x in items if _is_win_for_record(x))
            alive = sum(1 for x in items if _is_hold_alive(x))
            rugs = sum(1 for x in items if str(x.get("outcome") or "") == "rug")
            mults = [float(x.get("max_mult") or 1.0) for x in items]
            out.append({
                "label": lbl,
                "count": n,
                "wins_2x": w2,
                "alive": alive,
                "rugs": rugs,
                "wr_pct": w2 / n * 100.0,
                "hold_wr_pct": alive / n * 100.0,
                "rug_pct": rugs / n * 100.0,
                "avg_mult": sum(mults) / n,
            })
        return out

    return {
        "liquidity": _summarize(liq_order, liq_b),
        "momentum_5m": _summarize(mc5_order, mc5_b),
    }


def _load_trader_stats_fades(repo_root: Path = REPO_ROOT) -> set[str]:
    """Loads cross-chain fade handles from local trader_stats.json so Obsidian verdicts stay aligned."""
    ts_path = repo_root / "trader_stats.json"
    if not ts_path.exists():
        return set()
    try:
        repo_s = str(repo_root)
        if repo_s not in sys.path:
            sys.path.insert(0, repo_s)
        from trader_stats import TraderStatsEngine

        eng = TraderStatsEngine(ts_path)
        fades: set[str] = set()
        now_ts = datetime.now(timezone.utc).timestamp()
        all_h: set[str] = set()
        all_h.update(str(k).strip().lstrip("@").lower() for k in (eng.sol_traders or {}).keys())
        for ch_map in (eng.evm_chain_traders or {}).values():
            if isinstance(ch_map, dict):
                all_h.update(str(k).strip().lstrip("@").lower() for k in ch_map.keys())
        all_h.update(
            str(k).strip().lstrip("@").lower()
            for k, v in (eng.rug_cooldown_until or {}).items()
            if float(v or 0.0) > now_ts
        )
        for h in all_h:
            if not h:
                continue
            if eng.is_cross_chain_fade(h, now_ts=now_ts):
                fades.add(h)
                continue
            for ch in ("solana", "bsc", "base", "ethereum", "xlayer", "ink"):
                if eng.get_edge_tier(h, ch) == "fade":
                    fades.add(h)
                    break
        return fades
    except Exception:
        return set()


def build_verdicts_lines(
    *,
    setup_rows: list[dict[str, Any]],
    ledger: dict[str, Any],
    private_state: dict[str, Any],
    trader_stats_fades: set[str] | None = None,
) -> list[str]:
    """Deterministic (0% AI) auto-verdicts: what prints money vs what to mute/cut."""
    boost_setups = [
        r for r in setup_rows
        if str(r.get("setup") or "").lower() not in RETIRED_OR_NOISE_SETUPS
        and r.get("mature_count", r["count"]) >= 5
        and (r["wr_pct"] >= 45.0 or r["avg_mult"] >= 3.0)
        and r["rug_pct"] <= 25.0
    ]
    boosted_names = {str(r.get("setup") or "").lower() for r in boost_setups}
    family_rows = aggregate_setup_families(ledger)
    boost_families = [
        f for f in family_rows
        if f["setup"] not in RETIRED_OR_NOISE_SETUPS
        and f["setup"] not in boosted_names
        and f["mature_count"] >= 5
        and (f["wr_pct"] >= 50.0 or f["hold_wr_pct"] >= 40.0)
        and f["rug_pct"] <= 35.0
    ]
    cut_setups = [
        r for r in setup_rows
        if r.get("mature_count", r["count"]) >= 5 and (r["wr_pct"] < 15.0 or r["rug_pct"] >= 40.0)
    ]

    rep_map = private_state.get("trader_rep_summary") if isinstance(private_state.get("trader_rep_summary"), dict) else {}
    pinned_set = {str(x).lower() for x in (private_state.get("pinned_vips") or [])}
    fade_set = {str(x).strip().lstrip("@").lower() for x in (trader_stats_fades or set()) if str(x).strip()}

    # Combine clean ledger + D1 rep_summary for trader verdicts
    ledger_by_trader: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in (ledger or {}).values():
        if isinstance(rec, dict) and rec.get("lead") and not _ledger_anomaly_reason(rec):
            lead_l = str(rec["lead"]).strip().lstrip("@").lower()
            if lead_l:
                ledger_by_trader[lead_l].append(rec)

    top_scored: list[tuple[tuple[int, int], str]] = []
    mute_scored: list[tuple[tuple[int, int, int], str]] = []
    all_handles = sorted(set(rep_map.keys()) | set(ledger_by_trader.keys()))
    for h in all_handles:
        rep = rep_map.get(h) if isinstance(rep_map.get(h), dict) else {}
        rep_sum = int(rep.get("rep_sum") or 0)
        flips = int(rep.get("flipper_cnt") or 0)
        ev_cnt = int(rep.get("events_cnt") or 0)
        l_items = ledger_by_trader.get(h) or []
        l_n = len(l_items)
        l_wins = sum(1 for x in l_items if _is_win_for_record(x))
        l_rugs = sum(1 for x in l_items if str(x.get("outcome") or "") == "rug")
        fn = _safe_filename(h)
        star = " ★" if h in pinned_set else ""
        disp_lbl = h if _looks_like_wallet_label(h) else f"@{h}"
        whale_link = f"[[🐋 Киты/{fn}|{disp_lbl}]]"
        if h in fade_set:
            mute_scored.append(((100 + l_rugs, flips, -rep_sum), f"{whale_link}{star} (rep `{rep_sum:+d}`, flips: `{flips}`, rugs: `{l_rugs}`, `fade`)"))
        elif (l_wins >= 2 and l_rugs == 0) or (rep_sum >= 3 and flips == 0 and ev_cnt >= 2):
            top_scored.append(((l_wins, rep_sum), f"{whale_link}{star} (rep `{rep_sum:+d}`, 2x+: `{l_wins}/{l_n}`)"))
        elif flips >= 2 or rep_sum <= -3 or (l_n >= 4 and l_wins == 0) or l_rugs >= 2:
            mute_scored.append(((l_rugs, flips, -rep_sum), f"{whale_link}{star} (rep `{rep_sum:+d}`, flips: `{flips}`, rugs: `{l_rugs}`)"))
    top_scored.sort(key=lambda x: x[0], reverse=True)
    mute_scored.sort(key=lambda x: x[0], reverse=True)
    top_traders = [s for _, s in top_scored]
    mute_traders = [s for _, s in mute_scored]

    hops = [h for h in (private_state.get("funding_hops") or []) if isinstance(h, dict)]
    hop_wallets_low = _collect_hop_wallets_low(hops)
    insiders_all = [
        r for r in (private_state.get("private_insiders") or [])
        if isinstance(r, dict) and r.get("wallet") and str(r.get("status") or "").strip().lower() != "pruned"
    ]
    proven_ins_cnt = sum(1 for r in insiders_all if _is_proven_insider(r, hop_wallets_low))
    cand_ins_cnt = len(insiders_all) - proven_ins_cnt
    dev_g = private_state.get("dev_insider_graph") or []
    dev_multi = sum(1 for g in dev_g if isinstance(g, dict) and int(g.get("hits") or 0) >= 2)
    pre_dp = private_state.get("pre_dexpaid_graph") or []

    out = [
        "## 🚦 Авто-вердикты (0% ИИ — чистая математика)",
        "",
        "### 🟢 Усилить / Печатает деньги",
    ]
    if boost_setups or boost_families:
        for r in boost_setups[:8]:
            out.append(
                f"- Сетап `{r['source']}/{r['setup']}` (`{r['chain']}`): **{r['count']}** сигн. · "
                f"WR 2x+ **{r['wr_pct']:.0f}%** · Avg ATH **×{r['avg_mult']:.2f}** · Sim ROI **{float(r.get('sim_roi_pct') or 0.0):+.0f}%** → кандидат в APEX"
            )
        for f in boost_families[:6]:
            ch_lbl = "+".join(c.upper() for c in f["chains"])
            out.append(
                f"- Семейство `{f['setup']}` (`{ch_lbl}`): **{f['mature_count']}** зрелых · "
                f"WR 2x+ **{f['wr_pct']:.0f}%** · Hold WR **{f['hold_wr_pct']:.0f}%** · "
                f"Раги **{f['rug_pct']:.0f}%** · Avg ATH **×{f['avg_mult']:.2f}** · Sim ROI **{float(f.get('sim_roi_pct') or 0.0):+.0f}%**"
            )
    else:
        out.append("- _Сетапы: накапливается выборка (нужно `>= 5` сигналов на сетап для вердикта)._")
    if top_traders:
        out.append("- Топ-киты: " + " · ".join(top_traders[:10]))

    out.extend(["", "### 🔴 Отключить / Кандидаты в мьют"])
    if cut_setups:
        for r in cut_setups[:8]:
            out.append(
                f"- Сетап `{r['source']}/{r['setup']}` (`{r['chain']}`): **{r['count']}** сигн. · "
                f"WR **{r['wr_pct']:.0f}%** · Раги **{r['rug_pct']:.0f}%** → кандидат на отключение"
            )
    else:
        out.append("- _Убыточных сетапов (`>= 5` сигналов, WR `< 15%` или Раги `>= 40%`) пока не выявлено._")
    if mute_traders:
        out.append("- Кандидаты на мьют: " + " · ".join(mute_traders[:10]))

    out.extend([
        "",
        "### 🕵️ Радар инсайдеров и связей ([[🕸 Связи/🕸 Карта связей]])",
        f"- Активных **Funding Hops (`A → B`)**: **{len(hops)}** · Доказанных инсайдеров: **{proven_ins_cnt}** (watchlist кандидатов: **{cand_ins_cnt}**)",
        f"- Граф **Dev ↔ Покупатель**: **{len(dev_g)}** связей (2+ токена: **{dev_multi}**) · **Pre-DexPaid**: **{len(pre_dp)}**",
        "",
    ])
    return out


def build_scoreboard_md(
    *,
    now_iso: str,
    ledger: dict[str, Any],
    setup_rows: list[dict[str, Any]],
    learning_7d: dict[str, Any],
    private_state: dict[str, Any] | None = None,
    trader_stats_fades: set[str] | None = None,
    paper_trader: dict[str, Any] | None = None,
) -> str:
    anomalies = [
        (rec, _ledger_anomaly_reason(rec))
        for rec in ledger.values()
        if isinstance(rec, dict) and _ledger_anomaly_reason(rec)
    ]
    valid_count = max(0, len(ledger) - len(anomalies))
    lines: list[str] = [
        "---",
        "tags: [hex-oracle, scoreboard, ev, auto-generated]",
        f"updated: {now_iso}",
        "---",
        "",
        "# 01 📊 Статистика сетапов (Live EV)",
        "",
        f"> Автоматически рассчитано скриптом `tools/pull_learning_snapshot.py` из приватного Cloudflare Edge KV/D1 (**0 LLM-выдумок**).  ",
        f"> Обновлено: `{now_iso}` · Отслеживаемых сигналов в ledger: **{len(ledger)}** (валидных: **{valid_count}**, отброшено аномалий: **{len(anomalies)}**)",
        "",
        "Навигация: [[00 🏠 Главная]] · [[🕸 Связи/🕸 Карта связей]] · [[🧭 Стратегия/00 🧭 Навигатор стратегии]] · [[02 🧪 Обновления]] · [[04 ❌ Баги]]",
        "",
    ]
    lines.extend(
        build_verdicts_lines(
            setup_rows=setup_rows,
            ledger=ledger,
            private_state=private_state or {},
            trader_stats_fades=trader_stats_fades,
        )
    )
    try:
        sys.path.insert(0, str(REPO_ROOT))
        from scam_firewall import SetupCircuitBreaker
        tripped_cb = SetupCircuitBreaker().list_tripped_setups(ledger)
    except Exception:
        tripped_cb = []
    if tripped_cb:
        lines.append("### ⚡ Circuit Breaker (Авто-пауза в Shadow-Only)")
        for cb_it in tripped_cb:
            scope_s = (
                f"`{cb_it['setup']}` (все сети)"
                if cb_it.get("source") == "*"
                else f"`{cb_it['source']}/{cb_it['setup']}` (`{cb_it['chain']}`)"
            )
            if cb_it.get("n"):
                lines.append(
                    f"- {scope_s}: **{cb_it['n']}** сигн. · Rug **{cb_it['rug_rate']*100:.0f}%** · "
                    f"Hold **{cb_it['hold_wr']*100:.0f}%** → `{cb_it['reason']}`"
                )
            else:
                lines.append(f"- {scope_s} → `{cb_it['reason']}`")
        lines.append("")
    fam_rows = aggregate_setup_families(ledger)
    if fam_rows:
        lines.extend([
            "## Сводка по семействам сетапов (все сети)",
            "",
            "| Сетап | Статус | Сети | Сигналов | 2x+ | 5x+ | Живые | Раги | WR 2x+ | Hold WR | Avg ATH | Sim ROI |",
            "|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for f in fam_rows:
            st_lbl = "архив/шум" if f["setup"] in RETIRED_OR_NOISE_SETUPS else "активный"
            ch_s = ", ".join(f["chains"])
            lines.append(
                f"| `{f['setup']}` | {st_lbl} | `{ch_s}` | {f['count']} | {f['wins_2x']} | "
                f"{f['wins_5x']} | {f['alive']} | {f['rugs']} | {f['wr_pct']:.0f}% | "
                f"{f['hold_wr_pct']:.0f}% | ×{f['avg_mult']:.2f} | {float(f.get('sim_roi_pct') or 0.0):+.0f}% |"
            )
        lines.append("")

    eq_bands = aggregate_entry_quality_bands(ledger)
    if eq_bands["liquidity"] or eq_bands["momentum_5m"]:
        lines.extend([
            "## Эффективность по ликвидности и 5m-импульсу (зрелые не-thesis)",
            "",
            "| Срез | Диапазон | Сигналов | WR 2x+ | Hold WR | Раги | Avg ATH |",
            "|---|---|---:|---:|---:|---:|---:|",
        ])
        for grp_name, rows_g in (("Ликвидность", eq_bands["liquidity"]), ("Импульс 5m", eq_bands["momentum_5m"])):
            for b in rows_g:
                lines.append(
                    f"| {grp_name} | `{b['label']}` | {b['count']} | {b['wr_pct']:.0f}% | "
                    f"{b['hold_wr_pct']:.0f}% | {b['rug_pct']:.0f}% | ×{b['avg_mult']:.2f} |"
                )
        lines.append("")

    lines.extend([
        "## Таблица эффективности сетапов (Setup EV)",
        "",
    ])
    if setup_rows:
        lines.append("| Ветка | Сетап | Сеть | Сигналов | 2x+ | 5x+ | Живые | Раги | WR 2x+ (Hit) | Hold WR | Avg ATH | Med ATH | Sim ROI |")
        lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
        for r in setup_rows:
            alive_v = int(r.get("alive", r.get("wins_2x", 0)))
            hold_wr_v = float(r.get("hold_wr_pct", r.get("wr_pct", 0.0)))
            lines.append(
                f"| `{r['source']}` | `{r['setup']}` | `{r['chain']}` | {r['count']} | {r['wins_2x']} | "
                f"{r['wins_5x']} | {alive_v} | {r['rugs']} | {r['wr_pct']:.0f}% | {hold_wr_v:.0f}% | "
                f"×{r['avg_mult']:.2f} | ×{r['med_mult']:.2f} | {float(r.get('sim_roi_pct') or 0.0):+.0f}% |"
            )
    else:
        lines.append("_Пока 0 сигналов в `learning_ledger` — данные начнут копиться автоматически с первого нового алерта после деплоя._")

    lines.append("")
    lines.append("## Последние 20 сигналов в Ledger (Entry → ATH → Сейчас)")
    lines.append("")
    recent = sorted(ledger.values(), key=lambda x: float(x.get("ts") or 0.0), reverse=True)[:20]
    if recent:
        lines.append("| Время UTC | Ветка | Сеть | Тикер | Карточка | Entry MC | ATH MC | Сейчас | Max × | Исход | Путь |")
        lines.append("|---|---|---|---|---|---:|---:|---:|---:|---|---|")
        for it in recent:
            t_str = datetime.fromtimestamp(float(it.get("ts") or 0.0), tz=timezone.utc).strftime("%m-%d %H:%M")
            mid_v = int(it.get("msg_id") or 0)
            card_s = f"`#{mid_v}`" if mid_v > 0 else "—"
            anom_r = _ledger_anomaly_reason(it)
            path_s = f"⚠️ {anom_r}" if anom_r else _ledger_path_rich(it)
            lines.append(
                f"| `{t_str}` | `{it.get('source') or '—'}` | `{it.get('chain')}` | {_gmgn_ticker_link(it)} | "
                f"{card_s} | {_fmt_usd(it.get('entry_mcap'))} | {_fmt_usd(it.get('peak_mcap'))} | "
                f"{_fmt_usd(it.get('cur_mcap'))} | ×{float(it.get('max_mult') or 1.0):.2f} | `{it.get('outcome')}` | "
                f"{path_s} |"
            )
    else:
        lines.append("_Пусто._")

    if anomalies:
        lines.append("")
        lines.append("## ⚠️ Отброшенные аномалии (не входят в EV)")
        lines.append("")
        lines.append("| Время UTC | Ветка | Сеть | Тикер | Карточка | Entry MC | ATH MC | Liq | Max × | Причина |")
        lines.append("|---|---|---|---|---|---:|---:|---:|---:|---|")
        for rec_a, reason_a in sorted(anomalies, key=lambda x: float(x[0].get("ts") or 0.0), reverse=True):
            t_a = datetime.fromtimestamp(float(rec_a.get("ts") or 0.0), tz=timezone.utc).strftime("%m-%d %H:%M")
            mid_a = int(rec_a.get("msg_id") or 0)
            card_a = f"`#{mid_a}`" if mid_a > 0 else "—"
            lines.append(
                f"| `{t_a}` | `{rec_a.get('source') or '—'}` | `{rec_a.get('chain')}` | {_gmgn_ticker_link(rec_a)} | "
                f"{card_a} | {_fmt_usd(rec_a.get('entry_mcap'))} | {_fmt_usd(rec_a.get('peak_mcap'))} | "
                f"{_fmt_usd(rec_a.get('liq_usd'))} | ×{float(rec_a.get('max_mult') or 1.0):.2f} | `{reason_a}` |"
            )

    lines.append("")
    lines.append("## Пик был, сейчас слив")
    lines.append("")
    lines.append("> Исход в ledger смотрит на пик. Эта таблица показывает карточки, где ATH уже был ≥2x, а текущая капа из журнала ниже половины пика.")
    lines.append("")
    lines.extend(_ledger_dump_after_peak_lines(ledger))

    d1_total = int(learning_7d.get("total_closed") or learning_7d.get("total") or 0) if learning_7d else 0
    if learning_7d and learning_7d.get("ok") and d1_total > 0:
        d1_al = int(learning_7d.get("alerted_total") or 0)
        d1_w = int(learning_7d.get("alerted_2x") or learning_7d.get("wins") or 0)
        d1_rugs = int(learning_7d.get("rugs_total") or learning_7d.get("rugs") or 0)
        buckets_d1 = learning_7d.get("buckets") if isinstance(learning_7d.get("buckets"), dict) else {}
        all_rug_pct = (d1_rugs / d1_total * 100.0) if d1_total > 0 else 0.0
        al_wr = (d1_w / d1_al * 100.0) if d1_al > 0 else 0.0
        lines.append("")
        lines.append("## D1 Trade Outcomes (7 дней)")
        lines.append("")
        if buckets_d1:
            d1_all_w2 = sum(int((v or {}).get("w2") or 0) for v in buckets_d1.values() if isinstance(v, dict))
            all_wr = (d1_all_w2 / d1_total * 100.0) if d1_total > 0 else 0.0
            lines.append(
                f"- Все закрытые сделки (7д): **{d1_total}** · 2x+ (без рага): **{d1_all_w2}** (**{all_wr:.1f}%**) · "
                f"Раги: **{d1_rugs}** (**{all_rug_pct:.1f}%**)"
            )
        else:
            lines.append(f"- Все закрытые сделки (7д): **{d1_total}** · Раги: **{d1_rugs}** (**{all_rug_pct:.1f}%**)")
        lines.append(
            f"- Опубликованные алерты: **{d1_al}** · 2x+ (без рага): **{d1_w}** (**{al_wr:.1f}%**)"
        )
        if buckets_d1:
            lines.append("")
            lines.append("| Диапазон MC | Сделок | 2x+ (без рага) | WR 2x+ | Раги | Доля рагов |")
            lines.append("|---|---:|---:|---:|---:|---:|")
            for bk in ("<$50K", "$50K–$300K", "$300K+"):
                bv = buckets_d1.get(bk)
                if not isinstance(bv, dict) or int(bv.get("n") or 0) <= 0:
                    continue
                bn = int(bv.get("n") or 0)
                bw2 = int(bv.get("w2") or 0)
                brg = int(bv.get("rugs") or 0)
                lines.append(f"| `{bk}` | {bn} | {bw2} | {bw2 / bn * 100.0:.1f}% | {brg} | {brg / bn * 100.0:.1f}% |")
        elif learning_7d.get("best_bucket"):
            lines.append(
                f"- Лучший диапазон: `{learning_7d.get('best_bucket')}` "
                f"(**{int(learning_7d.get('best_bucket_wr') or 0)}%** WR)"
            )
        elif learning_7d.get("avg_mult"):
            lines.append(f"- Средний пик: **×{float(learning_7d.get('avg_mult') or 0.0):.2f}**")

    if isinstance(paper_trader, dict) and isinstance(paper_trader.get("portfolios"), dict):
        init_def = float(paper_trader.get("initial_usd") or 50.0)
        pfs = paper_trader["portfolios"]
        open_pos = paper_trader.get("open_positions") if isinstance(paper_trader.get("open_positions"), dict) else {}
        closed_tr = paper_trader.get("closed_trades") if isinstance(paper_trader.get("closed_trades"), list) else []
        lines.extend([
            "",
            f"## 🤖 Авто-Paper Trader (${init_def:.0f} × 3)",
            "",
            "| Рынок | Старт | Баланс | PnL | Сделок | WR | PF | Комиссии | Открыто |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        mkt_names = (("memes", "Memes (SOL/Base/BSC)"), ("hyperliquid", "Hyperliquid (2×)"), ("polymarket", "Polymarket"))
        for m_key, m_lbl in mkt_names:
            pf = pfs.get(m_key) if isinstance(pfs.get(m_key), dict) else {}
            init_u = float(pf.get("initial_usd") or init_def)
            cash_u = float(pf.get("cash_usd") or 0.0)
            m_open = [p for p in open_pos.values() if isinstance(p, dict) and p.get("market") == m_key]
            open_val = 0.0
            for p in m_open:
                rem = float(p.get("remaining_stake_usd") or 0.0)
                if m_key == "memes":
                    ent = float(p.get("entry_fill_mcap") or p.get("entry_mcap") or 0.0)
                    cur = float(p.get("cur_mcap") or ent)
                    open_val += max(0.0, rem * (cur / ent)) if (ent > 0 and cur > 0) else rem
                elif m_key == "hyperliquid":
                    ent = float(p.get("entry_fill_px") or p.get("entry_px") or 0.0)
                    cur = float(p.get("cur_px") or ent)
                    sgn = 1.0 if str(p.get("side") or "LONG").upper() == "LONG" else -1.0
                    lev = float(p.get("lev") or 2.0)
                    open_val += max(0.0, rem * (1.0 + ((cur - ent) / ent) * sgn * lev)) if (ent > 0 and cur > 0) else rem
                elif m_key == "polymarket":
                    sh = float(p.get("remaining_shares") or 0.0)
                    px = max(0.0, min(1.0, float(p.get("cur_px") or p.get("entry_fill_px") or 0.0)))
                    open_val += max(0.0, sh * px)
            eq_u = max(0.0, cash_u + open_val)
            pnl_u = eq_u - init_u
            wins = int(pf.get("wins") or 0)
            losses = int(pf.get("losses") or 0)
            n_tr = wins + losses
            wr = (wins / n_tr * 100.0) if n_tr > 0 else 0.0
            gw = float(pf.get("gross_win_usd") or 0.0)
            gl = float(pf.get("gross_loss_usd") or 0.0)
            pf_s = f"{gw / gl:.2f}" if gl > 0.0 else ("∞" if gw > 0.0 else "—")
            fees = float(pf.get("fees_paid_usd") or 0.0)
            sgn_p = "+" if pnl_u >= 0 else "-"
            lines.append(
                f"| `{m_lbl}` | ${init_u:.2f} | ${eq_u:.2f} | {sgn_p}${abs(pnl_u):.2f} | "
                f"{n_tr} | {wr:.0f}% | {pf_s} | ${fees:.2f} | {len(m_open)} |"
            )
        if closed_tr:
            lines.extend([
                "",
                "| Время UTC | Рынок | Актив | Сетап | Ставка | PnL | ROI | Причина |",
                "|---|---|---|---|---:|---:|---:|---|",
            ])
            for tr in reversed(closed_tr[-15:]):
                if not isinstance(tr, dict):
                    continue
                t_c = datetime.fromtimestamp(float(tr.get("closed_at") or 0.0), tz=timezone.utc).strftime("%m-%d %H:%M")
                tp = float(tr.get("pnl_usd") or 0.0)
                tp_s = ("+" if tp >= 0 else "-") + f"${abs(tp):.2f}"
                lines.append(
                    f"| `{t_c}` | `{tr.get('market')}` | `{tr.get('symbol')}` | `{tr.get('setup')}` | "
                    f"${float(tr.get('stake_usd') or 0.0):.2f} | {tp_s} | {float(tr.get('roi_pct') or 0.0):+.1f}% | `{tr.get('reason')}` |"
                )
        arena_map = paper_trader.get("arena") if isinstance(paper_trader.get("arena"), dict) else {}
        if arena_map:
            def _arena_row(obj: dict[str, Any], lbl: str) -> str:
                o_pfs = obj.get("portfolios") if isinstance(obj.get("portfolios"), dict) else {}
                o_pos = obj.get("open_positions") if isinstance(obj.get("open_positions"), dict) else {}
                ti = 0.0
                te = 0.0
                w_tot = 0
                l_tot = 0
                gw_t = 0.0
                gl_t = 0.0
                dd_m = 0.0
                for mk in ("memes", "hyperliquid", "polymarket"):
                    pfx = o_pfs.get(mk) if isinstance(o_pfs.get(mk), dict) else {}
                    ti += float(pfx.get("initial_usd") or init_def)
                    ov = 0.0
                    for p in o_pos.values():
                        if not isinstance(p, dict) or p.get("market") != mk:
                            continue
                        rm = float(p.get("remaining_stake_usd") or 0.0)
                        if mk == "memes":
                            en = float(p.get("entry_fill_mcap") or p.get("entry_mcap") or 0.0)
                            cu = float(p.get("cur_mcap") or en)
                            ov += max(0.0, rm * (cu / en)) if (en > 0 and cu > 0) else rm
                        elif mk == "hyperliquid":
                            en = float(p.get("entry_fill_px") or p.get("entry_px") or 0.0)
                            cu = float(p.get("cur_px") or en)
                            sg = 1.0 if str(p.get("side") or "LONG").upper() == "LONG" else -1.0
                            lv = float(p.get("lev") or 2.0)
                            ov += max(0.0, rm * (1.0 + ((cu - en) / en) * sg * lv)) if (en > 0 and cu > 0) else rm
                        elif mk == "polymarket":
                            ov += max(0.0, float(p.get("remaining_shares") or 0.0) * max(0.0, min(1.0, float(p.get("cur_px") or p.get("entry_fill_px") or 0.0))))
                    te += max(0.0, float(pfx.get("cash_usd") or 0.0) + ov)
                    w_tot += int(pfx.get("wins") or 0)
                    l_tot += int(pfx.get("losses") or 0)
                    gw_t += float(pfx.get("gross_win_usd") or 0.0)
                    gl_t += float(pfx.get("gross_loss_usd") or 0.0)
                    dd_m = max(dd_m, float(pfx.get("max_dd_pct") or 0.0))
                pn = te - ti
                ps = ("+" if pn >= 0 else "-") + f"${abs(pn):.2f}"
                nt = w_tot + l_tot
                wrp = (w_tot / nt * 100.0) if nt > 0 else 0.0
                pfs = f"{gw_t / gl_t:.2f}" if gl_t > 0.0 else ("∞" if gw_t > 0.0 else "—")
                return f"| `{lbl}` | ${te:.2f} | {ps} | {nt} | {wrp:.0f}% | {pfs} | {dd_m:.1f}% |"

            lines.extend([
                "",
                "### ⚔️ Shadow Arena (Champion vs Challengers)",
                "",
                "| Профиль | Баланс | PnL | Сделок | WR | PF | Max DD |",
                "|---|---:|---:|---:|---:|---:|---:|",
                _arena_row(paper_trader, str(paper_trader.get("label") or "Champion")),
            ])
            for cid, ch_obj in arena_map.items():
                if isinstance(ch_obj, dict) and isinstance(ch_obj.get("portfolios"), dict):
                    lines.append(_arena_row(ch_obj, str(ch_obj.get("label") or cid)))

    lines.append("")
    return "\n".join(lines)


_DAILY_CONCLUSIONS_HEADING = "## 4. Выводы агента и кандидаты на правки"
_DAILY_CONCLUSIONS_PLACEHOLDER = (
    "- _Заполняется агентом Antigravity после разбора цифр выше. "
    "Любая правка кода — только после автотестов и подтверждения пользователя._"
)


def _stream_status_label(stream_name: str, stream_rec: dict[str, Any]) -> str:
    _ = stream_name
    return "✅ OK" if bool(stream_rec.get("ok")) else "❌ DOWN"


def preserved_daily_conclusions(existing_md: str) -> str:
    text = str(existing_md or "")
    if _DAILY_CONCLUSIONS_HEADING not in text:
        return ""
    body = text.split(_DAILY_CONCLUSIONS_HEADING, 1)[1].strip()
    if not body or body == _DAILY_CONCLUSIONS_PLACEHOLDER:
        return ""
    if body.startswith("- _Заполняется агентом Antigravity") and "\n" not in body:
        return ""
    return body


def build_daily_audit_md(
    *,
    day_str: str,
    now_iso: str,
    telemetry: dict[str, Any],
    ledger: dict[str, Any],
    setup_rows: list[dict[str, Any]],
    conclusions_md: str = "",
) -> str:
    counts = telemetry.get("counts") if isinstance(telemetry.get("counts"), dict) else {}
    streams = telemetry.get("streams") if isinstance(telemetry.get("streams"), dict) else {}
    lines: list[str] = [
        "---",
        "tags: [hex-oracle, daily-audit, telemetry]",
        f"date: {day_str}",
        f"updated: {now_iso}",
        "---",
        "",
        f"# 📅 Отчёт за {day_str}",
        "",
        f"> Снимок снят: `{now_iso}` (сухие факты из Edge KV, 0 сообщений в группу).",
        "> Навигация: [[00 🏠 Главная]] · [[01 📊 Статистика]] · [[02 🧪 Обновления]]",
        "",
        "## 1. Здоровье потоков (WS / RPC)",
        "",
        "| Поток | Статус | Тишина (с) | Последняя ошибка |",
        "|---|---|---:|---|",
    ]
    if streams:
        for sname, srec in sorted(streams.items()):
            if str(sname) == "fomo_ws":
                continue
            rec = srec if isinstance(srec, dict) else {}
            ok_s = _stream_status_label(str(sname), rec)
            err_s = str(rec.get("err") or "—").replace("|", "/")
            lines.append(f"| `{sname}` | {ok_s} | {int(rec.get('quiet_s') or 0)} | `{err_s}` |")
    else:
        lines.append("| — | _нет данных_ | 0 | — |")

    lines.append("")
    lines.append("## 2. Воронка событий и отсевов (Telemetry)")
    lines.append("")
    for bucket in ("helius_ws", "evm_wss_raw", "evm_wss_ev", "evm_wss_drop", "alerts_sent"):
        bmap = counts.get(bucket)
        if isinstance(bmap, dict) and bmap:
            items_s = ", ".join(f"`{k}={v}`" for k, v in sorted(bmap.items()))
            lines.append(f"- **{bucket}:** {items_s}")
        else:
            lines.append(f"- **{bucket}:** `0`")

    lines.append("")
    lines.append("## 3. Сводка Setup EV на момент снимка")
    lines.append("")
    if setup_rows:
        for r in setup_rows:
            alive_v = int(r.get("alive", r.get("wins_2x", 0)))
            hold_wr_v = float(r.get("hold_wr_pct", r.get("wr_pct", 0.0)))
            lines.append(
                f"- `{r['source']}/{r['setup']}` ({r['chain']}): **{r['count']}** сигн. · "
                f"WR 2x+ (Hit) **{r['wr_pct']:.0f}%** · Hold WR **{hold_wr_v:.0f}%** (живых: **{alive_v}**) · "
                f"Avg ATH **×{r['avg_mult']:.2f}** · Раги: **{r['rugs']}**"
            )
    else:
        lines.append(f"- В `learning_ledger` сейчас **{len(ledger)}** записей (свежий запуск — ждём накопления 24–48ч).")

    lines.append("")
    lines.append("### Пик был, сейчас слив")
    lines.append("")
    lines.extend(_ledger_dump_after_peak_lines(ledger))

    lines.append("")
    lines.append(_DAILY_CONCLUSIONS_HEADING)
    lines.append("")
    kept = str(conclusions_md or "").strip()
    lines.append(kept if kept else _DAILY_CONCLUSIONS_PLACEHOLDER)
    lines.append("")
    return "\n".join(lines)


def _safe_filename(name: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(name or "").strip().lstrip("@"))
    return cleaned[:48] or "unknown"


def _node_key(addr: str) -> str:
    return (str(addr or "").strip()[:6] or "unknown").lower()


def _looks_like_wallet_label(name: str) -> bool:
    s = str(name or "").strip()
    if not s:
        return False
    if " " in s or ".." in s or "🕵" in s or "🏆" in s:
        return True
    low = s.lower()
    return low.startswith(("shadow", "insider", "alt_", "alt:", "hop", "donor:", "dev ", "devhop", "dev_ins:"))


def _whale_profile_line(disp: str, wallet: str = "", chain: str = "solana") -> str:
    w = str(wallet or "").strip()
    if w:
        ch_l = str(chain or "solana").strip().lower()
        slug = {"solana": "sol", "sol": "sol", "base": "base", "bsc": "bsc", "bnb": "bsc", "ethereum": "eth", "eth": "eth", "xlayer": "xlayer", "x-layer": "xlayer", "ink": "ink"}.get(ch_l, "sol")
        return f"- **Профиль:** [GMGN](https://gmgn.ai/{slug}/address/{w})"
    if _looks_like_wallet_label(disp):
        return "- **Профиль:** ончейн-метка (без публичной ссылки)"
    return "- **Профиль:** публичный адрес кошелька не привязан"


def cleanup_vault_junk(vault: Path) -> int:
    removed = 0
    for p in vault.glob("*.md"):
        if p.name[:2] in {"00", "01", "02", "03", "04", "05"}:
            continue
        try:
            if p.stat().st_size == 0:
                p.unlink()
                removed += 1
        except Exception:
            pass
    canvas = vault / "Untitled.canvas"
    try:
        if canvas.exists() and canvas.read_text(encoding="utf-8", errors="ignore").strip() in {"", "{}"}:
            canvas.unlink()
            removed += 1
    except Exception:
        pass
    return removed


def sync_whales_folder(
    *,
    vault: Path,
    now_iso: str,
    ledger: dict[str, Any],
    private_state: dict[str, Any] | None = None,
    trader_stats_fades: set[str] | None = None,
) -> int:
    """Generates/updates per-whale Markdown notes in 🐋 Киты/ from ledger + D1 rep_summary + pinned VIPs."""
    whales_dir = vault / "🐋 Киты"
    whales_dir.mkdir(parents=True, exist_ok=True)
    pstate = private_state or {}
    rep_map = pstate.get("trader_rep_summary") if isinstance(pstate.get("trader_rep_summary"), dict) else {}
    pinned_set = {str(x).strip().lower() for x in (pstate.get("pinned_vips") or []) if str(x).strip()}
    fade_set = {str(x).strip().lstrip("@").lower() for x in (trader_stats_fades or set()) if str(x).strip()}

    by_whale: dict[str, list[dict[str, Any]]] = defaultdict(list)
    wallet_to_key: dict[str, str] = {}
    for rec in (ledger or {}).values():
        if not isinstance(rec, dict) or _ledger_anomaly_reason(rec):
            continue
        lead = str(rec.get("lead") or "").strip().lstrip("@")
        lw = str(rec.get("lead_wallet") or "").strip()
        if not lead:
            continue
        lk = lead.lower()
        if lw and _looks_like_wallet_label(lead):
            lw_low = lw.lower()
            if lw_low in wallet_to_key:
                lk = wallet_to_key[lw_low]
            else:
                wallet_to_key[lw_low] = lk
        by_whale[lk].append(rec)

    ranked_keys = sorted(
        set(by_whale.keys()) | set(rep_map.keys()) | pinned_set,
        key=lambda k: (
            1 if k in pinned_set else 0,
            len(by_whale.get(k) or []),
            int((rep_map.get(k) or {}).get("rep_sum") or 0) if isinstance(rep_map.get(k), dict) else 0,
            int((rep_map.get(k) or {}).get("events_cnt") or 0) if isinstance(rep_map.get(k), dict) else 0,
        ),
        reverse=True,
    )
    verdict_keys: set[str] = set()
    known_keys = set(by_whale.keys()) | set(rep_map.keys()) | pinned_set
    verdict_keys.update(fade_set & known_keys)
    for r_ins in (pstate.get("private_insiders") or []):
        if isinstance(r_ins, dict):
            mv = str(r_ins.get("matched_vip") or "").strip().lstrip("@").lower()
            if mv and not mv.startswith(("alt:", "donor:", "shadow:")):
                verdict_keys.add(mv)
    for h in set(by_whale.keys()) | set(rep_map.keys()) | pinned_set:
        rep = rep_map.get(h) if isinstance(rep_map.get(h), dict) else {}
        rep_sum = int(rep.get("rep_sum") or 0)
        flips = int(rep.get("flipper_cnt") or 0)
        ev_cnt = int(rep.get("events_cnt") or 0)
        items = by_whale.get(h) or []
        n = len(items)
        wins_2x = sum(1 for x in items if float(x.get("max_mult") or 1.0) >= 2.0)
        rugs = sum(1 for x in items if str(x.get("outcome") or "") == "rug")
        if (wins_2x >= 2 and rugs == 0) or (rep_sum >= 3 and flips == 0 and ev_cnt >= 2):
            verdict_keys.add(h)
        elif flips >= 2 or rep_sum <= -3 or (n >= 4 and wins_2x == 0) or rugs >= 2:
            verdict_keys.add(h)
    all_keys = list(dict.fromkeys(ranked_keys[:80] + sorted(verdict_keys)))

    written = 0
    kept_files = {"🐋 Обзор китов.md"}
    for h_low in all_keys:
        items = by_whale.get(h_low) or []
        rep = rep_map.get(h_low) if isinstance(rep_map.get(h_low), dict) else {}
        disp = str(items[0].get("lead") or h_low).strip().lstrip("@") if items else h_low
        n = len(items)
        wins_2x = sum(1 for x in items if float(x.get("max_mult") or 1.0) >= 2.0)
        rugs = sum(1 for x in items if str(x.get("outcome") or "") == "rug")
        avg_m = (sum(float(x.get("max_mult") or 1.0) for x in items) / n) if n else 0.0
        wr = ((wins_2x / n) * 100.0) if n else 0.0
        rep_sum = int(rep.get("rep_sum") or 0)
        rep_ev = int(rep.get("events_cnt") or 0)
        flips = int(rep.get("flipper_cnt") or 0)
        is_vip = h_low in pinned_set
        chains = sorted({str(x.get("chain") or "") for x in items if x.get("chain")})
        if h_low in fade_set or flips >= 2 or rep_sum <= -3 or (n >= 4 and wins_2x == 0) or rugs >= 2:
            status = "fade"
        elif is_vip or (wins_2x >= 2 and rugs == 0) or rep_sum >= 3:
            status = "core"
        else:
            status = "watching"

        disp_yaml = disp.replace('"', "'")
        title_name = disp if _looks_like_wallet_label(disp) else f"@{disp}"
        lead_wallet_val = next((str(x.get("lead_wallet") or "").strip() for x in items if x.get("lead_wallet")), "")
        lead_chain_val = chains[0] if chains else "solana"
        md_lines = [
            "---",
            "tags: [hex-oracle, whale, auto-generated]",
            f'handle: "{disp_yaml}"',
            f"pinned: {'true' if is_vip else 'false'}",
            f"status: {status}",
            f"signals: {max(n, rep_ev)}",
            f"wins_2x: {wins_2x}",
            f"rugs: {rugs}",
            f"wr_pct: {wr:.0f}",
            f"avg_ath: {avg_m:.2f}",
            f"rep_sum: {rep_sum}",
            f"flips: {flips}",
            f"chains: [{', '.join(chains)}]",
            f"updated: {now_iso}",
            "---",
            "",
            f"# 🐋 {title_name}{' ★ VIP' if is_vip else ''}",
            "",
            f"- **Статус:** `{status}` · **Rep:** `{rep_sum:+d}` (событий: `{rep_ev}`, флипов: `{flips}`)",
            f"- **Ledger EV:** сигналов **{n}** · **WR 2x+:** **{wr:.0f}%** · **Avg ATH:** **×{avg_m:.2f}** · **Раги:** **{rugs}**",
            _whale_profile_line(disp, wallet=lead_wallet_val, chain=lead_chain_val),
            "- Навигация: [[🐋 Обзор китов]] · [[🕸 Связи/🕸 Карта связей]] · [[01 📊 Статистика]] · [[00 🏠 Главная]]",
            "",
        ]
        if items:
            md_lines.extend([
                "## История сигналов",
                "",
                "| Дата UTC | Сеть | Тикер | Сетап | Entry MC | ATH MC | Сейчас | Max × | Исход | Путь |",
                "|---|---|---|---|---:|---:|---:|---:|---|---|",
            ])
            for it in sorted(items, key=lambda x: float(x.get("ts") or 0.0), reverse=True)[:25]:
                t_str = datetime.fromtimestamp(float(it.get("ts") or 0.0), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                md_lines.append(
                    f"| `{t_str}` | `{it.get('chain')}` | `${it.get('symbol')}` | `{it.get('setup')}` | "
                    f"{_fmt_usd(it.get('entry_mcap'))} | {_fmt_usd(it.get('peak_mcap'))} | "
                    f"{_fmt_usd(it.get('cur_mcap'))} | ×{float(it.get('max_mult') or 1.0):.2f} | `{it.get('outcome')}` | "
                    f"{_ledger_path_rich(it)} |"
                )
            md_lines.append("")
        whale_name = f"{_safe_filename(disp)}.md"
        (whales_dir / whale_name).write_text("\n".join(md_lines), encoding="utf-8")
        kept_files.add(whale_name)
        written += 1

    overview = [
        "---",
        "tags: [hex-oracle, whales, moc]",
        f"updated: {now_iso}",
        "---",
        "",
        "# 🐋 Киты и инсайдеры",
        "",
        f"> Автоматически обновляется из `learning_ledger` и репутации D1 (**{written}** активных профилей). Навигация: [[00 🏠 Главная]] · [[01 📊 Статистика]] · [[🕸 Связи/🕸 Карта связей]]",
        "",
        "## 🔥 Топ киты и VIP (Dataview)",
        "",
        "```dataview",
        "TABLE status AS Статус, rep_sum AS Rep, flips AS Флипы, signals AS Событий, wr_pct + \"%\" AS WR, \"×\" + avg_ath AS \"Avg ATH\"",
        "FROM \"🐋 Киты\" AND #whale",
        "WHERE status != \"fade\"",
        "SORT pinned DESC, rep_sum DESC, wr_pct DESC",
        "LIMIT 25",
        "```",
        "",
        "## 💀 Флипперы и кандидаты на мьют",
        "",
        "```dataview",
        "TABLE rep_sum AS Rep, flips AS Флипы, signals AS Событий, rugs AS Раги",
        "FROM \"🐋 Киты\" AND #whale",
        "WHERE status = \"fade\" OR flips >= 1",
        "SORT flips DESC, rep_sum ASC",
        "LIMIT 20",
        "```",
        "",
    ]
    (whales_dir / "🐋 Обзор китов.md").write_text("\n".join(overview), encoding="utf-8")
    kept_lower = {n.lower() for n in kept_files}
    for old_md in whales_dir.glob("*.md"):
        if old_md.name.lower() in kept_lower:
            continue
        try:
            head = old_md.read_text(encoding="utf-8", errors="ignore")[:300]
            if "auto-generated" in head:
                old_md.unlink()
        except Exception:
            pass
    return written


def _explorer_wallet_url(chain: str, addr: str) -> str:
    ch = str(chain or "solana").lower()
    if ch == "solana":
        return f"https://solscan.io/account/{addr}"
    if ch == "base":
        return f"https://basescan.org/address/{addr}"
    if ch == "bsc":
        return f"https://bscscan.com/address/{addr}"
    if ch in ("xlayer", "x-layer"):
        return f"https://www.oklink.com/xlayer/address/{addr}"
    if ch == "ink":
        return f"https://explorer.inkonchain.com/address/{addr}"
    return f"https://etherscan.io/address/{addr}"


def _collect_hop_wallets_low(hops: list[dict[str, Any]]) -> set[str]:
    out: set[str] = set()
    for h in hops:
        if not isinstance(h, dict):
            continue
        p = str(h.get("parent") or "").strip().lower()
        c = str(h.get("child") or "").strip().lower()
        if p:
            out.add(p)
        if c:
            out.add(c)
    return out


def _is_legacy_4x_win(w: Any) -> bool:
    if not isinstance(w, dict):
        return True
    try:
        mult = float(w.get("mult") or w.get("peak_mult") or 0.0)
        entry = float(w.get("entry_mcap") or w.get("entry_mc") or 0.0)
    except (TypeError, ValueError):
        return True
    return abs(mult - 4.0) < 0.015 and (abs(entry) <= 500.0 or abs(entry - 50_000.0) <= 500.0)


def _is_proven_insider(r: dict[str, Any], hop_wallets_low: set[str]) -> bool:
    status = str(r.get("status") or "").strip().lower()
    if status == "pruned":
        return False
    w_low = str(r.get("wallet") or "").strip().lower()
    wins = [w for w in (r.get("runner_wins") or []) if isinstance(w, dict) and not _is_legacy_4x_win(w)]
    wins_cnt = len(wins)
    return (
        status == "promoted"
        or bool(r.get("is_confirmed_alt"))
        or bool(str(r.get("matched_vip") or "").strip())
        or int(r.get("co_buy_hits") or 0) >= 2
        or wins_cnt >= 2
        or (bool(w_low) and w_low in hop_wallets_low)
    )


def _is_proven_dev(
    dev_addr: str,
    entries: list[dict[str, Any]],
    hop_wallets_low: set[str],
    hop_dev_keys: set[str],
) -> bool:
    distinct_syms = {str(x.get("last_symbol") or "").strip() for x in entries if str(x.get("last_symbol") or "").strip()}
    max_hits = max((int(x.get("hits") or 1) for x in entries), default=0)
    tokens_cnt = max(len(distinct_syms), max_hits)
    repeat_buyers = sum(1 for x in entries if int(x.get("hits") or 0) >= 2)
    d_low = str(dev_addr or "").strip().lower()
    return (
        tokens_cnt >= 2
        or repeat_buyers >= 2
        or (bool(d_low) and d_low in hop_wallets_low)
        or (_node_key(dev_addr) in hop_dev_keys)
    )


def sync_connections_graph(
    *,
    vault: Path,
    now_iso: str,
    private_state: dict[str, Any],
) -> int:
    """Builds Obsidian Graph View notes in 🕸 Связи/ for Funding Hops, Shared Funders, Proven Insiders & Dev Circles."""
    conn_dir = vault / "🕸 Связи"
    conn_dir.mkdir(parents=True, exist_ok=True)

    hops = [h for h in (private_state.get("funding_hops") or []) if isinstance(h, dict) and h.get("child")]
    insiders = [
        r for r in (private_state.get("private_insiders") or [])
        if isinstance(r, dict) and r.get("wallet") and str(r.get("status") or "").strip().lower() != "pruned"
    ]
    dev_graph = [g for g in (private_state.get("dev_insider_graph") or []) if isinstance(g, dict) and g.get("creator_wallet")]
    pre_dp = [p for p in (private_state.get("pre_dexpaid_graph") or []) if isinstance(p, dict) and p.get("wallet")]

    hop_wallets_low = _collect_hop_wallets_low(hops)
    hop_dev_keys = {
        _node_key(str(h.get("parent") or ""))
        for h in hops
        if str(h.get("parent_role") or "") == "winner_dev" and h.get("parent")
    }

    active_files: set[str] = {"🕸 Карта связей.md"}
    written_nodes = 0

    # 1. Funding Hops nodes (A -> B)
    for h in hops[:40]:
        child = str(h.get("child") or "")
        parent = str(h.get("parent") or "")
        ch = str(h.get("chain") or "solana")
        p_role = str(h.get("parent_role") or "insider")
        p_lbl = str(h.get("parent_label") or parent[:8])
        sol_amt = float(h.get("sol_amount") or 0.0)
        depth = int(h.get("hop_depth") or 1)
        prev_sym = str(h.get("prev_symbol") or "")
        parent_node = f"Дев_{_node_key(parent)}" if p_role == "winner_dev" else f"Родитель_{_node_key(parent)}"
        child_node = f"Hop_{_node_key(child)}"
        fname = f"{child_node}.md"
        active_files.add(fname)
        parent_fname = f"{parent_node}.md"
        if parent_fname not in active_files:
            active_files.add(parent_fname)
            parent_title = "🏆 Dev hop parent" if p_role == "winner_dev" else "Родитель hop"
            (conn_dir / parent_fname).write_text(
                "\n".join([
                    "---",
                    "tags: [hex-oracle, hop-parent, graph, auto-generated]",
                    f"chain: {ch}",
                    f"role: {p_role}",
                    f"updated: {now_iso}",
                    "---",
                    "",
                    f"# {parent_title}: {parent_node}",
                    "",
                    f"- **Кошелёк:** [`{parent}`]({_explorer_wallet_url(ch, parent)})",
                    f"- **Метка:** {p_lbl}",
                    f"- **Роль:** `{p_role}`",
                    "- Навигация: [[🕸 Карта связей]] · [[00 🏠 Главная]]",
                    "",
                ]),
                encoding="utf-8",
            )
            written_nodes += 1
        (conn_dir / fname).write_text(
            "\n".join([
                "---",
                "tags: [hex-oracle, funding-hop, graph, auto-generated]",
                f"chain: {ch}",
                f"role: {p_role}",
                f"depth: {depth}",
                f"sol: {sol_amt:.2f}",
                f"updated: {now_iso}",
                "---",
                "",
                f"# 🔀 {child_node} (Funding Hop d={depth})",
                "",
                f"- **Кошелёк:** [`{child}`]({_explorer_wallet_url(ch, child)})",
                f"- **Откуда деньги:** [[{parent_node}|{p_lbl}]] (`{sol_amt:.2f} SOL`, роль: `{p_role}`)",
                f"- **Прошлый хит дева:** `${prev_sym}`" if prev_sym else "- **Статус:** тихий мониторинг (TTL 72ч)",
                "- Навигация: [[🕸 Карта связей]] · [[00 🏠 Главная]]",
                "",
            ]),
            encoding="utf-8",
        )
        written_nodes += 1

    # 2. Proven Insiders & Shared Funders hub nodes (1-win candidates stay in table only, no orphan .md spam)
    proven_insiders: list[dict[str, Any]] = []
    candidate_insiders: list[dict[str, Any]] = []
    for r in insiders:
        if _is_proven_insider(r, hop_wallets_low):
            proven_insiders.append(r)
        else:
            candidate_insiders.append(r)

    donor_to_insiders: dict[str, list[str]] = defaultdict(list)
    for r in proven_insiders:
        w = str(r.get("wallet") or "")
        ch = str(r.get("chain") or "solana")
        funder = str(r.get("funder") or "").strip()
        mvip = str(r.get("matched_vip") or "").strip()
        lbl = str(r.get("label") or w[:8])
        wins = r.get("runner_wins") or []
        wins_cnt = len(wins) if isinstance(wins, list) else 0
        node_name = f"Инсайдер_{_node_key(w)}"
        fname = f"{node_name}.md"
        active_files.add(fname)
        links = ["[[🕸 Карта связей]]"]
        if funder:
            d_node = f"Донор_{_node_key(funder)}"
            donor_to_insiders[funder].append(node_name)
            links.append(f"[[{d_node}]]")
        if mvip and not mvip.startswith(("alt:", "donor:", "shadow:")):
            links.append(f"[[🐋 Киты/{_safe_filename(mvip)}|@{mvip}]]")
        (conn_dir / fname).write_text(
            "\n".join([
                "---",
                "tags: [hex-oracle, insider, graph, auto-generated]",
                f"chain: {ch}",
                f"status: {r.get('status') or 'promoted'}",
                f"wins: {wins_cnt}",
                f"updated: {now_iso}",
                "---",
                "",
                f"# 🕵️ {node_name} ({lbl})",
                "",
                f"- **Кошелёк:** [`{w}`]({_explorer_wallet_url(ch, w)})",
                f"- **Источник:** `{r.get('source') or 'unknown'}` · **Ранних ракет:** **{wins_cnt}** · **Co-buy:** **{int(r.get('co_buy_hits') or 0)}**",
                f"- **Ракеты:** {_runner_wins_short(wins)}",
                f"- **Связи:** {' · '.join(links)}",
                "",
                "## Ранние ракеты",
                "",
                *_runner_wins_lines(wins),
                "",
            ]),
            encoding="utf-8",
        )
        written_nodes += 1

    for donor_addr, ins_nodes in donor_to_insiders.items():
        d_node = f"Донор_{_node_key(donor_addr)}"
        fname = f"{d_node}.md"
        active_files.add(fname)
        unique_ins = list(dict.fromkeys(ins_nodes))
        links_s = " · ".join(f"[[{n}]]" for n in unique_ins)
        (conn_dir / fname).write_text(
            "\n".join([
                "---",
                "tags: [hex-oracle, donor, graph, auto-generated]",
                f"funded_count: {len(unique_ins)}",
                f"updated: {now_iso}",
                "---",
                "",
                f"# 🏦 {d_node} (Shared Funder)",
                "",
                f"- **Кошелёк-донор:** [`{donor_addr}`]({_explorer_wallet_url('solana', donor_addr)})",
                f"- **Зафондил инсайдеров ({len(unique_ins)}):** {links_s}",
                "- Навигация: [[🕸 Карта связей]]",
                "",
            ]),
            encoding="utf-8",
        )
        written_nodes += 1

    # 3. Dev Circles (grouped by lowercase creator_wallet so case variants never split/overwrite!)
    by_dev: dict[str, list[dict[str, Any]]] = defaultdict(list)
    dev_canon: dict[str, str] = {}
    for g in dev_graph:
        cw_raw = str(g["creator_wallet"]).strip()
        cw_low = cw_raw.lower()
        dev_canon.setdefault(cw_low, cw_raw)
        by_dev[cw_low].append(g)
    ranked_devs = sorted(
        by_dev.items(),
        key=lambda kv: (sum(1 for x in kv[1] if int(x.get("hits") or 0) >= 2), len(kv[1])),
        reverse=True,
    )
    for dev_low, entries in ranked_devs:
        dev_addr = dev_canon.get(dev_low, dev_low)
        if not _is_proven_dev(dev_addr, entries, hop_wallets_low, hop_dev_keys):
            continue
        ch = str(entries[0].get("chain") or "solana")
        syms = sorted({str(x.get("last_symbol") or "") for x in entries if x.get("last_symbol")})
        d_node = f"Дев_{_node_key(dev_addr)}"
        fname = f"{d_node}.md"
        already_counted = fname in active_files
        active_files.add(fname)
        b_lines = []
        for e in sorted(entries, key=lambda x: int(x.get("hits") or 0), reverse=True):
            bw = str(e.get("wallet") or "")
            bhits = int(e.get("hits") or 1)
            badge = " 🔥 **REPEAT**" if bhits >= 2 else ""
            b_lines.append(f"- [`{_short_addr(bw)}`]({_explorer_wallet_url(ch, bw)}) — **{bhits}** токен(ов), последний `${e.get('last_symbol')}`{badge}")
        (conn_dir / fname).write_text(
            "\n".join([
                "---",
                "tags: [hex-oracle, dev-circle, graph, auto-generated]",
                f"chain: {ch}",
                f"early_buyers: {len(entries)}",
                f"updated: {now_iso}",
                "---",
                "",
                f"# 🏆 {d_node} ({', '.join('$' + s for s in syms[:3])})",
                "",
                f"- **Кошелёк дева:** [`{dev_addr}`]({_explorer_wallet_url(ch, dev_addr)})",
                f"- **Ранних покупателей зафиксировано:** **{len(entries)}**",
                "- Навигация: [[🕸 Карта связей]] · [[00 🏠 Главная]]",
                "",
                "## Ранние покупатели этого дева",
                "",
                *b_lines,
                "",
            ]),
            encoding="utf-8",
        )
        if not already_counted:
            written_nodes += 1

    # Prune stale auto-generated notes in 🕸 Связи/
    active_lower = {n.lower() for n in active_files}
    for old_md in conn_dir.glob("*.md"):
        if old_md.name.lower() in active_lower:
            continue
        if old_md.name.startswith(("Инсайдер_", "Родитель_", "Дев_", "Hop_", "Донор_")):
            try:
                old_md.unlink()
                continue
            except Exception:
                pass
        try:
            head = old_md.read_text(encoding="utf-8", errors="ignore")[:300]
            if "auto-generated" in head:
                old_md.unlink()
        except Exception:
            pass

    # 4. Master index note: 🕸 Карта связей.md
    idx = [
        "---",
        "tags: [hex-oracle, graph, moc, auto-generated]",
        f"updated: {now_iso}",
        "---",
        "",
        "# 🕸 Карта связей (Инсайдеры · Funding Hops · Dev-круги)",
        "",
        f"> Автоматически синхронизируется из приватного Cloudflare D1 (**0% ИИ**). Обновлено: `{now_iso}`  ",
        "> В **Graph View** (`Cmd+G`) попадают только **доказанные** инсайдеры, активные Funding Hops и повторные девы (кандидаты с 1 ракетой остаются в таблице наблюдения без спама нодами).",
        "",
        "Навигация: [[00 🏠 Главная]] · [[01 📊 Статистика]] · [[🐋 Киты/🐋 Обзор китов]] · [[🧭 Стратегия/02 🔭 Архитектура зрения и ончейн-контроля]]",
        "",
        f"## 🔀 Активные Funding Hops (`A → B`, TTL 72ч) — {len(hops)}",
        "",
    ]
    if hops:
        idx.append("| Родитель | Роль | Новый кош (Hop) | SOL | Глубина | Нода |")
        idx.append("|---|---|---|---:|---:|---|")
        for h in hops:
            p = str(h.get("parent") or "")
            c = str(h.get("child") or "")
            ch = str(h.get("chain") or "solana")
            idx.append(
                f"| `{_short_addr(p)}` ({h.get('parent_label') or ''}) | `{h.get('parent_role')}` | "
                f"[`{_short_addr(c)}`]({_explorer_wallet_url(ch, c)}) | {float(h.get('sol_amount') or 0):.2f} | "
                f"{int(h.get('hop_depth') or 1)} | [[Hop_{_node_key(c)}]] |"
            )
    else:
        idx.append("_Пока 0 активных переездов в D1 — как только `winner_dev` / VIP / инсайдер перекинет SOL на свежий кош, связь появится здесь автоматически._")

    idx.extend(["", f"## 🕵️ Доказанные инсайдеры и альты — {len(proven_insiders)}", ""])
    if proven_insiders:
        idx.append("| Нода | Сеть | Статус | Связь (VIP / Донор) | Ракеты | Co-buy |")
        idx.append("|---|---|---|---|---|---:|")
        for r in proven_insiders:
            w = str(r.get("wallet") or "")
            idx.append(
                f"| [[Инсайдер_{_node_key(w)}]] | `{r.get('chain')}` | `{r.get('status')}` | "
                f"`{r.get('matched_vip') or r.get('funder') or '—'}` | {_runner_wins_short(r.get('runner_wins'))} | "
                f"{int(r.get('co_buy_hits') or 0)} |"
            )
    else:
        idx.append("_Пока 0 доказанных инсайдеров (`promoted`, альт/VIP, `>= 2` ракет, `co-buy >= 2` или активный hop)._")

    idx.extend(["", f"## 🔭 Watchlist кандидатов (1 ракета — наблюдение) — {len(candidate_insiders)}", ""])
    if candidate_insiders:
        idx.append("| Кошелёк | Сеть | Источник | Донор | Ракеты | Co-buy |")
        idx.append("|---|---|---|---|---|---:|")
        for r in candidate_insiders:
            w = str(r.get("wallet") or "")
            ch = str(r.get("chain") or "solana")
            funder = str(r.get("funder") or "").strip()
            funder_s = f"`{_short_addr(funder)}`" if funder else "—"
            idx.append(
                f"| [`{_short_addr(w)}`]({_explorer_wallet_url(ch, w)}) | `{ch}` | `{r.get('source') or '—'}` | "
                f"{funder_s} | {_runner_wins_short(r.get('runner_wins'))} | {int(r.get('co_buy_hits') or 0)} |"
            )
    else:
        idx.append("_Пусто._")

    idx.extend(["", f"## 🏆 Dev-круги (`Dev ↔ Ранние покупатели`) — {len(by_dev)} девов / {len(dev_graph)} связей", ""])
    if ranked_devs:
        idx.append("| Дев | Сеть | Токены | Ранних пок. | Повторных (2+) |")
        idx.append("|---|---|---|---:|---:|")
        for dev_addr, entries in ranked_devs:
            ch = str(entries[0].get("chain") or "solana")
            syms = ", ".join("$" + s for s in sorted({str(x.get("last_symbol") or "") for x in entries if x.get("last_symbol")})[:3])
            rep_c = sum(1 for x in entries if int(x.get("hits") or 0) >= 2)
            d_node = f"Дев_{_node_key(dev_addr)}"
            if f"{d_node}.md" in active_files:
                dev_cell = f"[[{d_node}]]"
            else:
                dev_cell = f"[`{_short_addr(dev_addr)}`]({_explorer_wallet_url(ch, dev_addr)})"
            idx.append(f"| {dev_cell} | `{ch}` | {syms or '—'} | {len(entries)} | **{rep_c}** |")
    else:
        idx.append("_Пусто._")

    if pre_dp:
        idx.extend(["", f"## 💎 Pre-DexPaid входы — {len(pre_dp)}", ""])
        for p in pre_dp[:15]:
            pw = str(p.get("wallet") or "")
            pch = str(p.get("chain") or "solana")
            idx.append(f"- `{pch}` [`{_short_addr(pw)}`]({_explorer_wallet_url(pch, pw)}) (`{p.get('label') or ''}`) — хитов: **{int(p.get('hits') or 1)}**")

    idx.append("")
    (conn_dir / "🕸 Карта связей.md").write_text("\n".join(idx), encoding="utf-8")
    return written_nodes


def main() -> int:
    parser = argparse.ArgumentParser(description="Pull HEX // ORACLE learning snapshot into Obsidian Vault.")
    parser.add_argument("--vault", type=Path, default=DEFAULT_VAULT, help="Path to private Obsidian Vault")
    parser.add_argument("--print-summary", action="store_true", help="Print compact summary to stdout")
    args = parser.parse_args()

    env = _load_dotenv(REPO_ROOT / ".env")
    base_url = os.getenv("CLOUD_BRIDGE_URL") or env.get("CLOUD_BRIDGE_URL") or ""
    secret = os.getenv("CLOUD_BRIDGE_SECRET") or env.get("CLOUD_BRIDGE_SECRET") or ""
    if not base_url or not secret:
        print("ERROR: CLOUD_BRIDGE_URL or CLOUD_BRIDGE_SECRET missing in .env", file=sys.stderr)
        return 1

    state, learning_7d, private_state = fetch_edge_data(base_url, secret)
    dedup_state = state.get("dedup_state") if isinstance(state.get("dedup_state"), dict) else {}
    telemetry = dedup_state.get("telemetry") if isinstance(dedup_state.get("telemetry"), dict) else {}
    ledger = dedup_state.get("learning_ledger") if isinstance(dedup_state.get("learning_ledger"), dict) else {}
    paper_trader = dedup_state.get("paper_trader") if isinstance(dedup_state.get("paper_trader"), dict) else None

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    day_str = now_utc.strftime("%Y-%m-%d")

    setup_rows = aggregate_setup_ev(ledger)
    ts_fades = _load_trader_stats_fades(REPO_ROOT)

    vault: Path = args.vault
    audits_dir = vault / "📅 Отчёты"
    audits_dir.mkdir(parents=True, exist_ok=True)

    scoreboard_path = vault / "01 📊 Статистика.md"
    scoreboard_path.write_text(
        build_scoreboard_md(
            now_iso=now_iso,
            ledger=ledger,
            setup_rows=setup_rows,
            learning_7d=learning_7d,
            private_state=private_state,
            trader_stats_fades=ts_fades,
            paper_trader=paper_trader,
        ),
        encoding="utf-8",
    )

    audit_path = audits_dir / f"{day_str}.md"
    preserved = ""
    if audit_path.exists():
        preserved = preserved_daily_conclusions(audit_path.read_text(encoding="utf-8", errors="ignore"))
    audit_path.write_text(
        build_daily_audit_md(
            day_str=day_str,
            now_iso=now_iso,
            telemetry=telemetry,
            ledger=ledger,
            setup_rows=setup_rows,
            conclusions_md=preserved,
        ),
        encoding="utf-8",
    )
    whales_cnt = sync_whales_folder(
        vault=vault,
        now_iso=now_iso,
        ledger=ledger,
        private_state=private_state,
        trader_stats_fades=ts_fades,
    )
    graph_cnt = sync_connections_graph(vault=vault, now_iso=now_iso, private_state=private_state)
    try:
        import json as _json
        from tools.quant_lab import build_quant_dossier, build_quant_lab_md

        dossier = build_quant_dossier(state, learning_7d, private_state, now_iso=now_iso)
        (vault / ".quant_dossier.json").write_text(_json.dumps(dossier, ensure_ascii=False, indent=2), encoding="utf-8")
        ql_path = vault / "06 🔬 Quant Lab.md"
        preserved_trib = ""
        if ql_path.exists():
            old_ql = ql_path.read_text(encoding="utf-8", errors="ignore")
            m_idx = old_ql.find("## ⚖️ Вердикт 4-агентного Адверсариал-Трибунала")
            if m_idx >= 0:
                preserved_trib = old_ql[m_idx:].strip()
        ql_path.write_text(build_quant_lab_md(dossier, tribunal_md=preserved_trib), encoding="utf-8")
    except Exception:
        pass
    cleanup_vault_junk(vault)

    if args.print_summary:
        counts = telemetry.get("counts") if isinstance(telemetry.get("counts"), dict) else {}
        print(f"Vault updated: {vault}")
        print(f"Ledger alerts: {len(ledger)} | Setup buckets: {len(setup_rows)} | Whales notes: {whales_cnt} | Graph nodes: {graph_cnt}")
        print(f"Helius WS: {counts.get('helius_ws', {})}")
        print(f"EVM WSS ev: {counts.get('evm_wss_ev', {})} | drop: {counts.get('evm_wss_drop', {})}")
        print(f"Alerts sent: {counts.get('alerts_sent', {})}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
