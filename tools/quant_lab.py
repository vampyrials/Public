from __future__ import annotations

"""
HEX // QUANT ULTRA — Layer 1 Deterministic Quant Lab (0% LLM, 0% hallucinations).

Runs locally over private Edge KV/D1 state (`learning_ledger`, `paper_trader`,
`trade_outcomes`) and produces:
  - Seeded 5,000-run Bootstrap edge stats (`P(Edge > 0)`, 95% CI, Wilson LB,
    $50 Risk of Ruin P(DD >= 50%), Half-Kelly stake %)
  - Chronological 60/40 Walk-Forward Counterfactual Exit Replay with realistic
    $50 fees/slippage and automatic OVERFIT tagging
  - 4-bucket Loss Leakage Autopsy (`BAD_ENTRY`, `GREED_GIVEBACK`, `RUG_LP_TRAP`,
    `FEE_SLIPPAGE_DRAG`)
  - Shadow Regret Audit (what filters skipped vs saved)
  - Paired Arena A/B Statistical Comparator (`Champion` vs `Challengers`)

NEVER sends Telegram messages. NEVER writes private dossiers inside the public repo.
"""

import argparse
import json
import math
import random
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.pull_learning_snapshot import (
    DEFAULT_VAULT,
    _ledger_anomaly_reason,
    _load_dotenv,
    fetch_edge_data,
)

DEFAULT_MEME_GRID: list[dict[str, Any]] = [
    {"id": "champion", "label": "Champion (v13.3)", "min_liq": 25_000.0, "tp1_m": 2.0, "tp1_f": 0.50, "sl_r": 0.78, "w5_r": 0.85, "trail_r": 0.75},
    {"id": "chal_a", "label": "Midcap Sniper", "min_liq": 45_000.0, "tp1_m": 1.75, "tp1_f": 0.60, "sl_r": 0.82, "w5_r": 0.90, "trail_r": 0.80},
    {"id": "liq40_wide", "label": "Liq40 Runner", "min_liq": 40_000.0, "tp1_m": 2.00, "tp1_f": 0.50, "sl_r": 0.78, "w5_r": 0.88, "trail_r": 0.75},
    {"id": "chal_b", "label": "Fast Scalp", "min_liq": 25_000.0, "tp1_m": 1.60, "tp1_f": 0.65, "sl_r": 0.85, "w5_r": 0.92, "trail_r": 0.82},
    {"id": "liq40_tp17", "label": "Liq40 TP1.7", "min_liq": 40_000.0, "tp1_m": 1.70, "tp1_f": 0.60, "sl_r": 0.82, "w5_r": 0.90, "trail_r": 0.80},
    {"id": "liq50_tp18", "label": "Liq50 TP1.8", "min_liq": 50_000.0, "tp1_m": 1.80, "tp1_f": 0.50, "sl_r": 0.80, "w5_r": 0.88, "trail_r": 0.78},
    {"id": "liq50_tp20", "label": "Liq50 TP2.0", "min_liq": 50_000.0, "tp1_m": 2.00, "tp1_f": 0.50, "sl_r": 0.78, "w5_r": 0.85, "trail_r": 0.75},
    {"id": "liq25_tight", "label": "Liq25 Tight SL", "min_liq": 25_000.0, "tp1_m": 1.75, "tp1_f": 0.60, "sl_r": 0.85, "w5_r": 0.90, "trail_r": 0.82},
]


def wilson_lower_bound(wins: int, total: int, z: float = 1.96) -> float:
    n = int(total or 0)
    if n <= 0:
        return 0.0
    w = max(0, min(n, int(wins or 0)))
    phat = w / n
    z2 = z * z
    denom = 1.0 + z2 / n
    center = phat + z2 / (2.0 * n)
    margin = z * math.sqrt((phat * (1.0 - phat) + z2 / (4.0 * n)) / n)
    return round(max(0.0, (center - margin) / denom) * 100.0, 1)


def bootstrap_edge_stats(
    returns_pct: list[float],
    *,
    initial_usd: float = 50.0,
    stake_frac: float = 0.15,
    n_iter: int = 5000,
    seed: int = 42,
) -> dict[str, Any]:
    vals = [float(x) for x in (returns_pct or []) if math.isfinite(float(x))]
    n = len(vals)
    if n == 0:
        return {
            "n": 0,
            "wins": 0,
            "wr_pct": 0.0,
            "wilson_lb_pct": 0.0,
            "mean_roi_pct": 0.0,
            "median_roi_pct": 0.0,
            "pf": 0.0,
            "ci95_low": 0.0,
            "ci95_high": 0.0,
            "prob_edge_pos": 0.0,
            "risk_of_ruin_50_pct": 0.0,
            "half_kelly_pct": 0.0,
        }
    wins = sum(1 for v in vals if v >= 0.0)
    gw = sum(v for v in vals if v > 0.0)
    gl = sum(abs(v) for v in vals if v < 0.0)
    pf = (gw / gl) if gl > 0.0 else (99.0 if gw > 0.0 else 0.0)
    mean_v = sum(vals) / n
    med_v = float(statistics.median(vals))

    # Half-Kelly stake sizing (clamped [0%, 25%])
    p_win = wins / n
    avg_win = (gw / wins) if wins > 0 else 0.0
    losses = n - wins
    avg_loss = (gl / losses) if losses > 0 else 0.0
    if avg_win > 0.0 and avg_loss > 0.0:
        b = avg_win / avg_loss
        kelly = p_win - ((1.0 - p_win) / b)
        half_kelly = max(0.0, min(25.0, kelly * 0.5 * 100.0))
    elif avg_win > 0.0 and losses == 0:
        half_kelly = 15.0
    else:
        half_kelly = 0.0

    rng = random.Random(seed)
    boot_means: list[float] = []
    pos_cnt = 0
    ruin_cnt = 0
    ruin_floor = float(initial_usd) * 0.50
    for _ in range(max(100, int(n_iter))):
        s = 0.0
        for _j in range(n):
            s += vals[rng.randrange(n)]
        m = s / n
        boot_means.append(m)
        if m > 0.0:
            pos_cnt += 1

        eq = float(initial_usd)
        hit_ruin = False
        for _k in range(30):
            r = vals[rng.randrange(n)] / 100.0
            stake = eq * stake_frac
            eq = max(0.0, eq + stake * r)
            if eq <= ruin_floor:
                hit_ruin = True
                break
        if hit_ruin:
            ruin_cnt += 1

    boot_means.sort()
    iters = len(boot_means)
    lo_idx = max(0, int(iters * 0.025))
    hi_idx = min(iters - 1, int(iters * 0.975))
    return {
        "n": n,
        "wins": wins,
        "wr_pct": round(p_win * 100.0, 1),
        "wilson_lb_pct": wilson_lower_bound(wins, n),
        "mean_roi_pct": round(mean_v, 1),
        "median_roi_pct": round(med_v, 1),
        "pf": round(pf, 2),
        "ci95_low": round(boot_means[lo_idx], 1),
        "ci95_high": round(boot_means[hi_idx], 1),
        "prob_edge_pos": round(pos_cnt / iters * 100.0, 1),
        "risk_of_ruin_50_pct": round(ruin_cnt / iters * 100.0, 1),
        "half_kelly_pct": round(half_kelly, 1),
    }


def paired_arena_ab_test(
    champ_trades: list[dict[str, Any]],
    chal_trades: list[dict[str, Any]],
    *,
    n_iter: int = 5000,
    seed: int = 42,
) -> dict[str, Any]:
    ch_rois = [float(t.get("roi_pct") or 0.0) for t in (champ_trades or []) if isinstance(t, dict)]
    ca_rois = [float(t.get("roi_pct") or 0.0) for t in (chal_trades or []) if isinstance(t, dict)]
    ch_pnl = sum(float(t.get("pnl_usd") or 0.0) for t in (champ_trades or []) if isinstance(t, dict))
    ca_pnl = sum(float(t.get("pnl_usd") or 0.0) for t in (chal_trades or []) if isinstance(t, dict))
    n_ch = len(ch_rois)
    n_ca = len(ca_rois)
    ch_avg = (sum(ch_rois) / n_ch) if n_ch > 0 else 0.0
    ca_avg = (sum(ca_rois) / n_ca) if n_ca > 0 else 0.0

    prob_better = 50.0
    if n_ch >= 2 and n_ca >= 2:
        rng = random.Random(seed)
        better = 0
        iters = max(200, int(n_iter))
        for _ in range(iters):
            m_ch = sum(ch_rois[rng.randrange(n_ch)] for _ in range(n_ch)) / n_ch
            m_ca = sum(ca_rois[rng.randrange(n_ca)] for _ in range(n_ca)) / n_ca
            if m_ca > m_ch:
                better += 1
        prob_better = round(better / iters * 100.0, 1)

    if min(n_ch, n_ca) < 30:
        verdict = "WAIT_DATA"
    elif prob_better >= 80.0 and (ca_pnl - ch_pnl) > 0.0:
        verdict = "PROMOTE"
    elif n_ca >= 20 and prob_better <= 20.0:
        verdict = "KILL"
    else:
        verdict = "HOLD_TEST"

    return {
        "n_champ": n_ch,
        "n_chal": n_ca,
        "champ_pnl_usd": round(ch_pnl, 2),
        "chal_pnl_usd": round(ca_pnl, 2),
        "delta_pnl_usd": round(ca_pnl - ch_pnl, 2),
        "delta_roi_pp": round(ca_avg - ch_avg, 1),
        "prob_chal_better_pct": prob_better,
        "verdict": verdict,
    }


def _simulate_meme_record_detailed(
    rec: dict[str, Any],
    *,
    min_liq: float = 25_000.0,
    tp1_m: float = 2.0,
    tp1_f: float = 0.50,
    sl_r: float = 0.78,
    w5_r: float = 0.85,
    trail_r: float = 0.75,
    ticket_usd: float = 7.50,
) -> tuple[float | None, float | None, float, str]:
    em = float(rec.get("entry_mcap") or 0.0)
    liq = float(rec.get("entry_liq") or rec.get("liq_usd") or 0.0)
    ch = str(rec.get("chain") or "solana").lower()
    if em < 45_000.0 or liq < min_liq or ch == "ethereum":
        return None, None, 0.0, "filtered"

    slip = 0.015 if liq >= 100_000.0 else (0.025 if liq >= 50_000.0 else 0.04)
    gas_rt = 0.02 if ch == "base" else 0.10
    swap_rt = 0.012 if ch == "base" else (0.010 if ch == "bsc" else 0.016)
    fee_rt_pct = (swap_rt + gas_rt / max(2.5, ticket_usd)) * 100.0

    ent_f = em * (1.0 + slip)
    mc5 = float(rec.get("mc_5m") or rec.get("mcap_5m") or 0.0)
    min_mc = float(rec.get("min_mcap") or em)
    peak_mc = float(rec.get("peak_mcap") or em)
    cur_mc = float(rec.get("cur_mcap") or em)
    is_rug = str(rec.get("outcome") or "") == "rug"

    # 1. Early 5m weak stop
    if mc5 > 0.0 and mc5 <= ent_f * w5_r:
        net_roi = ((mc5 * (1.0 - slip) / ent_f) - 1.0) * 100.0 - fee_rt_pct
        gross_roi = ((mc5 / em) - 1.0) * 100.0
        return net_roi, gross_roi, max(0.0, gross_roi - net_roi), "weak_5m"

    # 2. Reached TP1
    if peak_mc >= ent_f * tp1_m:
        if min_mc <= ent_f * sl_r and mc5 > 0.0 and mc5 < em:
            net_roi = (sl_r * (1.0 - slip) - 1.0) * 100.0 - fee_rt_pct
            gross_roi = (sl_r - 1.0) * 100.0
            return net_roi, gross_roi, max(0.0, gross_roi - net_roi), "sl_before_tp"
        leg1 = tp1_f * ((ent_f * tp1_m * (1.0 - slip)) / ent_f)
        leg1_g = tp1_f * tp1_m
        if is_rug and cur_mc < ent_f * 0.20:
            rem_raw = min(peak_mc * trail_r, ent_f * 1.05)
            rem_ex = rem_raw * (1.0 - 0.10)
        else:
            rem_raw = max(cur_mc, min(peak_mc * trail_r, peak_mc))
            rem_ex = rem_raw * (1.0 - slip)
        leg2 = (1.0 - tp1_f) * (rem_ex / ent_f)
        leg2_g = (1.0 - tp1_f) * (rem_raw / em)
        net_roi = ((leg1 + leg2) - 1.0) * 100.0 - fee_rt_pct
        gross_roi = ((leg1_g + leg2_g) - 1.0) * 100.0
        return net_roi, gross_roi, max(0.0, gross_roi - net_roi), "tp1_trail"

    # 3. Rug or SL without TP1
    if is_rug or min_mc <= ent_f * sl_r:
        ex_m = ent_f * sl_r * (1.0 - (0.10 if is_rug else slip))
        net_roi = ((ex_m / ent_f) - 1.0) * 100.0 - fee_rt_pct
        gross_roi = (sl_r - 1.0) * 100.0
        return net_roi, gross_roi, max(0.0, gross_roi - net_roi), ("rug" if is_rug else "sl")

    net_roi = ((cur_mc * (1.0 - slip) / ent_f) - 1.0) * 100.0 - fee_rt_pct
    gross_roi = ((cur_mc / em) - 1.0) * 100.0
    return net_roi, gross_roi, max(0.0, gross_roi - net_roi), "mark"


def _simulate_meme_record(
    rec: dict[str, Any],
    *,
    min_liq: float = 25_000.0,
    tp1_m: float = 2.0,
    tp1_f: float = 0.50,
    sl_r: float = 0.78,
    w5_r: float = 0.85,
    trail_r: float = 0.75,
    ticket_usd: float = 7.50,
) -> tuple[float | None, str]:
    net_roi, _gross, _drag, tag = _simulate_meme_record_detailed(
        rec,
        min_liq=min_liq,
        tp1_m=tp1_m,
        tp1_f=tp1_f,
        sl_r=sl_r,
        w5_r=w5_r,
        trail_r=trail_r,
        ticket_usd=ticket_usd,
    )
    return net_roi, tag


def walk_forward_meme_replay(
    ledger: dict[str, Any],
    *,
    grid: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    recs = [
        r for r in (ledger or {}).values()
        if isinstance(r, dict)
        and float(r.get("entry_mcap") or 0.0) > 0.0
        and not _ledger_anomaly_reason(r)
        and str(r.get("setup") or "").strip().lower() != "thesis"
    ]
    recs.sort(key=lambda r: float(r.get("ts") or 0.0))
    split_idx = int(len(recs) * 0.60)
    is_recs = recs[:split_idx]
    oos_recs = recs[split_idx:]
    use_grid = grid if grid is not None else DEFAULT_MEME_GRID

    rows: list[dict[str, Any]] = []
    for cfg in use_grid:
        kw = {
            "min_liq": float(cfg["min_liq"]),
            "tp1_m": float(cfg["tp1_m"]),
            "tp1_f": float(cfg["tp1_f"]),
            "sl_r": float(cfg["sl_r"]),
            "w5_r": float(cfg["w5_r"]),
            "trail_r": float(cfg["trail_r"]),
        }
        is_rois = [roi for roi, _ in (_simulate_meme_record(r, **kw) for r in is_recs) if roi is not None]
        oos_rois = [roi for roi, _ in (_simulate_meme_record(r, **kw) for r in oos_recs) if roi is not None]
        all_rois = is_rois + oos_rois
        is_avg = (sum(is_rois) / len(is_rois)) if is_rois else 0.0
        oos_avg = (sum(oos_rois) / len(oos_rois)) if oos_rois else 0.0
        all_avg = (sum(all_rois) / len(all_rois)) if all_rois else 0.0
        gw = sum(x for x in all_rois if x > 0.0)
        gl = sum(abs(x) for x in all_rois if x < 0.0)
        pf = (gw / gl) if gl > 0.0 else (99.0 if gw > 0.0 else 0.0)
        overfit = bool((is_avg > 10.0 and oos_avg < 0.0) or (len(oos_rois) >= 5 and (is_avg - oos_avg) >= 25.0))
        boot = bootstrap_edge_stats(all_rois, n_iter=2500, seed=42)
        rows.append(
            {
                "id": str(cfg["id"]),
                "label": str(cfg["label"]),
                "min_liq": float(cfg["min_liq"]),
                "tp1_m": float(cfg["tp1_m"]),
                "tp1_f": float(cfg["tp1_f"]),
                "sl_r": float(cfg["sl_r"]),
                "w5_r": float(cfg["w5_r"]),
                "n_all": len(all_rois),
                "n_is": len(is_rois),
                "n_oos": len(oos_rois),
                "all_roi_pct": round(all_avg, 1),
                "is_roi_pct": round(is_avg, 1),
                "oos_roi_pct": round(oos_avg, 1),
                "pf": round(pf, 2),
                "prob_edge_pos": boot["prob_edge_pos"],
                "ror_50_pct": boot["risk_of_ruin_50_pct"],
                "half_kelly_pct": boot["half_kelly_pct"],
                "overfit": overfit,
            }
        )

    rows.sort(key=lambda r: (r["overfit"], -r["oos_roi_pct"], -r["pf"]))
    return {
        "total_candidates": len(recs),
        "is_count": len(is_recs),
        "oos_count": len(oos_recs),
        "rows": rows,
    }


def compute_loss_autopsy(
    ledger: dict[str, Any],
    paper_trader: dict[str, Any] | None = None,
) -> dict[str, Any]:
    buckets: dict[str, dict[str, Any]] = {
        "BAD_ENTRY": {"n": 0, "loss_usd": 0.0},
        "GREED_GIVEBACK": {"n": 0, "loss_usd": 0.0},
        "RUG_LP_TRAP": {"n": 0, "loss_usd": 0.0},
        "FEE_SLIPPAGE_DRAG": {"n": 0, "loss_usd": 0.0},
    }
    closed_tr = (paper_trader or {}).get("closed_trades") if isinstance(paper_trader, dict) else None
    source = "paper_trades" if (isinstance(closed_tr, list) and len(closed_tr) >= 10) else "ledger_replay"
    total_drag_usd = 0.0
    if source == "paper_trades":
        for tr in closed_tr or []:
            if not isinstance(tr, dict):
                continue
            fees = float(tr.get("fees_usd") or 0.0)
            slip = float(tr.get("slippage_usd") or 0.0)
            drag_raw = tr.get("drag_usd")
            drag = float(drag_raw) if drag_raw is not None else (fees + slip)
            total_drag_usd += max(0.0, drag)
            pnl = float(tr.get("pnl_usd") or 0.0)
            if pnl >= 0.0:
                continue
            reason = str(tr.get("reason") or "").upper()
            if any(k in reason for k in ("RUG", "LP_DRAIN", "DEV_DUMP")):
                b = "RUG_LP_TRAP"
            elif (pnl + drag) > 0.0:
                b = "FEE_SLIPPAGE_DRAG"
            elif any(k in reason for k in ("FADING", "TRAIL", "LEAD_OUT")):
                b = "GREED_GIVEBACK"
            else:
                b = "BAD_ENTRY"
            buckets[b]["n"] += 1
            buckets[b]["loss_usd"] = round(buckets[b]["loss_usd"] + abs(pnl), 2)
    else:
        for rec in (ledger or {}).values():
            if not isinstance(rec, dict) or _ledger_anomaly_reason(rec):
                continue
            if str(rec.get("setup") or "").lower() == "thesis":
                continue
            roi, gross_roi, drag_pct, tag = _simulate_meme_record_detailed(rec, min_liq=25_000.0)
            if roi is None or gross_roi is None:
                continue
            total_drag_usd += 7.50 * (drag_pct / 100.0)
            if roi >= 0.0:
                continue
            loss_u = 7.50 * (abs(roi) / 100.0)
            mm = float(rec.get("max_mult") or 1.0)
            if tag == "rug" or str(rec.get("outcome") or "") == "rug":
                b = "RUG_LP_TRAP"
            elif gross_roi > 0.0 and roi < 0.0:
                b = "FEE_SLIPPAGE_DRAG"
            elif mm >= 1.80:
                b = "GREED_GIVEBACK"
            else:
                b = "BAD_ENTRY"
            buckets[b]["n"] += 1
            buckets[b]["loss_usd"] = round(buckets[b]["loss_usd"] + loss_u, 2)
    return {"source": source, "total_drag_usd": round(total_drag_usd, 2), "buckets": buckets}


def compute_shadow_regret(ledger: dict[str, Any]) -> list[dict[str, Any]]:
    cohorts: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in (ledger or {}).values():
        if not isinstance(rec, dict) or _ledger_anomaly_reason(rec):
            continue
        if str(rec.get("setup") or "").lower() == "thesis":
            continue
        liq = float(rec.get("entry_liq") or rec.get("liq_usd") or 0.0)
        ch = str(rec.get("chain") or "").lower()
        if rec.get("shadow_only"):
            cohorts["shadow_only"].append(rec)
        if liq < 25_000.0:
            cohorts["filtered_liq_lt_25k"].append(rec)
        if ch == "ethereum":
            cohorts["filtered_ethereum"].append(rec)

    out: list[dict[str, Any]] = []
    for name in ("shadow_only", "filtered_liq_lt_25k", "filtered_ethereum"):
        items = cohorts.get(name) or []
        if not items:
            continue
        n = len(items)
        w2 = sum(1 for r in items if float(r.get("max_mult") or 1.0) >= 2.0)
        rugs = sum(1 for r in items if str(r.get("outcome") or "") == "rug")
        # Estimate $50 ticket net ROI including $4 gas on ETH
        rois: list[float] = []
        for r in items:
            em = float(r.get("entry_mcap") or 0.0)
            pm = float(r.get("max_mult") or 1.0)
            cm = float(r.get("cur_mcap") or 0.0)
            cur_m = (cm / em) if (em > 0.0 and cm > 0.0) else 0.0
            is_rug = str(r.get("outcome") or "") == "rug"
            base_roi = 0.0
            if pm >= 2.0:
                rem = min(pm * 0.75, max(cur_m, 1.05)) if not is_rug else 1.05
                base_roi = ((0.5 * 2.0 + 0.5 * rem) - 1.0) * 100.0
            else:
                base_roi = (-82.0 if is_rug else max(-30.0, (cur_m - 1.0) * 100.0))
            drag = 55.0 if name == "filtered_ethereum" else 10.0
            rois.append(base_roi - drag)
        avg_ev = sum(rois) / n
        out.append(
            {
                "cohort": name,
                "n": n,
                "wins_2x": w2,
                "wr_2x_pct": round(w2 / n * 100.0, 1),
                "rugs": rugs,
                "rug_pct": round(rugs / n * 100.0, 1),
                "est_net_roi_pct": round(avg_ev, 1),
                "verdict": "MISSED_EDGE" if avg_ev >= 5.0 and n >= 10 else "SAVED_MONEY",
            }
        )
    return out


def _arena_equity_summary(pt: dict[str, Any]) -> dict[str, Any]:
    init_def = float(pt.get("initial_usd") or 50.0)
    pfs = pt.get("portfolios") if isinstance(pt.get("portfolios"), dict) else {}
    op = pt.get("open_positions") if isinstance(pt.get("open_positions"), dict) else {}
    tot_init = 0.0
    tot_eq = 0.0
    wins = 0
    losses = 0
    gw = 0.0
    gl = 0.0
    fees = 0.0
    max_dd = 0.0
    for m in ("memes", "hyperliquid", "polymarket"):
        pf = pfs.get(m) if isinstance(pfs.get(m), dict) else {}
        init_u = float(pf.get("initial_usd") or init_def)
        cash_u = float(pf.get("cash_usd") or 0.0)
        m_open = [p for p in op.values() if isinstance(p, dict) and p.get("market") == m]
        open_val = 0.0
        for p in m_open:
            rem = float(p.get("remaining_stake_usd") or 0.0)
            if m == "memes":
                ent = float(p.get("entry_fill_mcap") or p.get("entry_mcap") or 0.0)
                cur = float(p.get("cur_mcap") or ent)
                open_val += max(0.0, rem * (cur / ent)) if (ent > 0 and cur > 0) else rem
            elif m == "hyperliquid":
                ent = float(p.get("entry_fill_px") or p.get("entry_px") or 0.0)
                cur = float(p.get("cur_px") or ent)
                lev = float(p.get("lev") or 2.0)
                sgn = 1.0 if str(p.get("side") or "LONG").upper() == "LONG" else -1.0
                open_val += max(0.0, rem * (1.0 + ((cur - ent) / ent) * sgn * lev)) if (ent > 0 and cur > 0) else rem
            elif m == "polymarket":
                sh = float(p.get("remaining_shares") or 0.0)
                px = max(0.0, min(1.0, float(p.get("cur_px") or p.get("entry_fill_px") or 0.0)))
                open_val += max(0.0, sh * px)
        tot_init += init_u
        tot_eq += max(0.0, cash_u + open_val)
        wins += int(pf.get("wins") or 0)
        losses += int(pf.get("losses") or 0)
        gw += float(pf.get("gross_win_usd") or 0.0)
        gl += float(pf.get("gross_loss_usd") or 0.0)
        fees += float(pf.get("fees_paid_usd") or 0.0)
        max_dd = max(max_dd, float(pf.get("max_dd_pct") or 0.0))
    n_tr = wins + losses
    return {
        "profile_id": str(pt.get("profile_id") or "champion"),
        "label": str(pt.get("label") or pt.get("profile_id") or "Champion"),
        "total_init": round(tot_init, 2),
        "total_eq": round(tot_eq, 2),
        "pnl_usd": round(tot_eq - tot_init, 2),
        "wins": wins,
        "losses": losses,
        "n_trades": n_tr,
        "wr_pct": round((wins / n_tr * 100.0) if n_tr > 0 else 0.0, 1),
        "pf": round((gw / gl) if gl > 0.0 else (99.0 if gw > 0.0 else 0.0), 2),
        "fees_usd": round(fees, 2),
        "max_dd_pct": round(max_dd, 1),
        "n_open": len(op),
    }


def build_quant_dossier(
    state: dict[str, Any],
    learning_7d: dict[str, Any] | None = None,
    private_state: dict[str, Any] | None = None,
    *,
    now_iso: str | None = None,
) -> dict[str, Any]:
    ds = state.get("dedup_state") if isinstance(state.get("dedup_state"), dict) else {}
    ledger = ds.get("learning_ledger") if isinstance(ds.get("learning_ledger"), dict) else {}
    pt = ds.get("paper_trader") if isinstance(ds.get("paper_trader"), dict) else None
    ts_str = now_iso or datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    wf = walk_forward_meme_replay(ledger)
    champ_wf_rois = [
        roi for roi, _ in (
            _simulate_meme_record(r, min_liq=25_000.0, tp1_m=2.0, tp1_f=0.50, sl_r=0.78, w5_r=0.85, trail_r=0.75)
            for r in ledger.values()
            if isinstance(r, dict) and not _ledger_anomaly_reason(r) and str(r.get("setup") or "").lower() != "thesis"
        )
        if roi is not None
    ]
    baseline_boot = bootstrap_edge_stats(champ_wf_rois, initial_usd=50.0, stake_frac=0.15, n_iter=5000, seed=42)

    # Setup-level bootstrap stats on valid non-thesis ledger rows
    by_setup: dict[str, list[float]] = defaultdict(list)
    for rec in ledger.values():
        if not isinstance(rec, dict) or _ledger_anomaly_reason(rec):
            continue
        st = str(rec.get("setup") or "unknown").lower()
        if st == "thesis":
            continue
        roi, _ = _simulate_meme_record(rec, min_liq=10_000.0)
        if roi is not None:
            by_setup[st].append(roi)
    setup_boot: list[dict[str, Any]] = []
    for st, arr in by_setup.items():
        if len(arr) < 3:
            continue
        bs = bootstrap_edge_stats(arr, n_iter=2500, seed=42)
        bs["setup"] = st
        setup_boot.append(bs)
    setup_boot.sort(key=lambda x: (-x["prob_edge_pos"], -x["mean_roi_pct"]))

    arena_rows: list[dict[str, Any]] = []
    arena_ab: list[dict[str, Any]] = []
    if isinstance(pt, dict) and isinstance(pt.get("portfolios"), dict):
        champ_sum = _arena_equity_summary(pt)
        arena_rows.append(champ_sum)
        champ_raw = pt.get("closed_trades") if isinstance(pt.get("closed_trades"), list) else []
        man_raw = pt.get("manual_closed_trades") if isinstance(pt.get("manual_closed_trades"), list) else []
        champ_closed = [t for t in champ_raw if isinstance(t, dict) and str(t.get("setup") or "").lower() != "manual_dm"]
        jup_rts = [float(t["jup_rt_pct"]) for t in (champ_raw + man_raw) if isinstance(t, dict) and t.get("jup_rt_pct") is not None]
        arena_map = pt.get("arena") if isinstance(pt.get("arena"), dict) else {}
        for cid, ch_pt in arena_map.items():
            if not isinstance(ch_pt, dict) or not isinstance(ch_pt.get("portfolios"), dict):
                continue
            c_sum = _arena_equity_summary(ch_pt)
            c_sum["profile_id"] = str(cid)
            arena_rows.append(c_sum)
            ch_auto = [t for t in (ch_pt.get("closed_trades") or []) if isinstance(t, dict) and str(t.get("setup") or "").lower() != "manual_dm"]
            ab = paired_arena_ab_test(champ_closed, ch_auto)
            ab["challenger"] = c_sum["label"]
            ab["profile_id"] = str(cid)
            arena_ab.append(ab)
    else:
        jup_rts = []

    real_jup_stats = {
        "n": len(jup_rts),
        "avg_pct": round(sum(jup_rts) / len(jup_rts), 2) if jup_rts else 0.0,
        "max_pct": round(max(jup_rts), 2) if jup_rts else 0.0,
    }

    return {
        "generated_at": ts_str,
        "ledger_total": len(ledger),
        "d1_7d": {
            "total_closed": int((learning_7d or {}).get("total_closed") or 0),
            "alerted_total": int((learning_7d or {}).get("alerted_total") or 0),
            "alerted_2x": int((learning_7d or {}).get("alerted_2x") or 0),
            "rugs_total": int((learning_7d or {}).get("rugs_total") or 0),
        },
        "baseline_bootstrap": baseline_boot,
        "setup_bootstrap": setup_boot[:12],
        "walk_forward": wf,
        "loss_autopsy": compute_loss_autopsy(ledger, pt),
        "shadow_regret": compute_shadow_regret(ledger),
        "arena": arena_rows,
        "arena_ab": arena_ab,
        "real_jup_rt_stats": real_jup_stats,
    }


def build_quant_lab_md(dossier: dict[str, Any], tribunal_md: str = "") -> str:
    ts_str = str(dossier.get("generated_at") or "")
    bb = dossier.get("baseline_bootstrap") or {}
    wf = dossier.get("walk_forward") or {}
    aut = dossier.get("loss_autopsy") or {}
    lines: list[str] = [
        "---",
        "tags: [hex-oracle, quant-lab, auto-generated]",
        f"updated: {ts_str}",
        "---",
        "",
        "# 06 🔬 Quant Lab (HEX // QUANT ULTRA)",
        "",
        f"> Детерминированный квант-анализ (**0% LLM**, seed `42`, `5,000` bootstrap-прогонов) · Обновлено: `{ts_str}` · Сигналов в ledger: **{int(dossier.get('ledger_total') or 0)}**",
        "",
        "Навигация: [[00 🏠 Главная]] · [[01 📊 Статистика]] · [[02 🧪 Обновления]] · [[04 ❌ Баги]]",
        "",
        "## 1. Базовая статистика Champion (`$50` Memes Replay, Bootstrap 5,000×)",
        "",
        f"- Выборка: **`n={bb.get('n', 0)}`** · WR **`{bb.get('wr_pct', 0):.1f}%`** (Wilson 95% LB: **`{bb.get('wilson_lb_pct', 0):.1f}%`**) · PF **`{bb.get('pf', 0):.2f}`**",
        f"- Средний ROI/сделку: **`{bb.get('mean_roi_pct', 0):+.1f}%`** (95% CI: `[{bb.get('ci95_low', 0):+.1f}%, {bb.get('ci95_high', 0):+.1f}%]`)",
        f"- **`P(Edge > 0)`**: **`{bb.get('prob_edge_pos', 0):.1f}%`** · Риск просадки `-50%` на `$50` (30 сделок): **`{bb.get('risk_of_ruin_50_pct', 0):.1f}%`** · Half-Kelly: **`{bb.get('half_kelly_pct', 0):.1f}%`**",
        "",
        "## 2. Walk-Forward реплей выходов (60% IS → 40% слепой OOS, с комиссиями и слиппеджем)",
        "",
        f"> Валидных не-thesis сигналов: **{wf.get('total_candidates', 0)}** (`IS={wf.get('is_count', 0)}` / `OOS={wf.get('oos_count', 0)}`)",
        "",
        "| Стратегия | Liq≥ | TP1 | SL | 5m | n | ALL ROI | IS ROI | OOS ROI | PF | P(Edge>0) | RoR-50% | Статус |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for r in wf.get("rows") or []:
        st_lbl = "⚠️ OVERFIT" if r.get("overfit") else ("🟢 PASS" if r.get("oos_roi_pct", 0) > 0 else "🔴 NEG")
        lines.append(
            f"| `{r['label']}` | ${int(r['min_liq']/1000)}K | ×{r['tp1_m']:.2f} ({int(r['tp1_f']*100)}%) | "
            f"-{int(round((1-r['sl_r'])*100))}% | -{int(round((1-r['w5_r'])*100))}% | {r['n_all']} | "
            f"{r['all_roi_pct']:+.1f}% | {r['is_roi_pct']:+.1f}% | **{r['oos_roi_pct']:+.1f}%** | "
            f"{r['pf']:.2f} | {r['prob_edge_pos']:.0f}% | {r['ror_50_pct']:.0f}% | {st_lbl} |"
        )

    lines.extend([
        "",
        f"## 3. Аутопсия потерь (источник: `{aut.get('source', 'ledger_replay')}`)",
        "",
        "| Категория утечки | Сделок | Потери USD |",
        "|---|---:|---:|",
    ])
    for b_name, b_val in (aut.get("buckets") or {}).items():
        lines.append(f"| `{b_name}` | {int(b_val.get('n') or 0)} | ${float(b_val.get('loss_usd') or 0.0):.2f} |")
    lines.append(f"\n- Суммарный drag от комиссий/слиппеджа (по всем сделкам): **`${float(aut.get('total_drag_usd') or 0.0):.2f}`**")

    regret = dossier.get("shadow_regret") or []
    if regret:
        lines.extend([
            "",
            "## 4. Shadow Regret (что отрезали фильтры)",
            "",
            "| Когорта | n | 2x+ | WR 2x+ | Раги | Доля рагов | Est. Net ROI | Вердикт |",
            "|---|---:|---:|---:|---:|---:|---:|---|",
        ])
        for rg in regret:
            lines.append(
                f"| `{rg['cohort']}` | {rg['n']} | {rg['wins_2x']} | {rg['wr_2x_pct']:.0f}% | "
                f"{rg['rugs']} | {rg['rug_pct']:.0f}% | {rg['est_net_roi_pct']:+.1f}% | `{rg['verdict']}` |"
            )

    arena_rows = dossier.get("arena") or []
    if arena_rows:
        lines.extend([
            "",
            "## 5. Живая Shadow Arena (`Champion vs Challengers`, `$50 × 3`)",
            "",
            "| Профиль | Баланс | PnL | Сделок | WR | PF | Max DD | Комиссии | Открыто |",
            "|---|---:|---:|---:|---:|---:|---:|---:|---:|",
        ])
        for ar in arena_rows:
            sgn = "+" if ar["pnl_usd"] >= 0 else "-"
            lines.append(
                f"| `{ar['label']}` | ${ar['total_eq']:.2f} | {sgn}${abs(ar['pnl_usd']):.2f} | "
                f"{ar['n_trades']} | {ar['wr_pct']:.0f}% | {ar['pf']:.2f} | {ar['max_dd_pct']:.1f}% | "
                f"${ar['fees_usd']:.2f} | {ar['n_open']} |"
            )
    arena_ab = dossier.get("arena_ab") or []
    if arena_ab:
        lines.append("")
        for ab in arena_ab:
            lines.append(
                f"- A/B **`{ab['challenger']}`** vs Champion: `n={ab['n_chal']}/{ab['n_champ']}` · "
                f"ΔPnL **`${ab['delta_pnl_usd']:+.2f}`** · `P(Better)={ab['prob_chal_better_pct']:.1f}%` → **`{ab['verdict']}`**"
            )
    jup_st = dossier.get("real_jup_rt_stats") or {}
    if int(jup_st.get("n") or 0) > 0:
        lines.append(
            f"- Реальный Jupiter Round-Trip Drag (`WSOL → MINT → WSOL`): `n={jup_st['n']}` · "
            f"avg **`{jup_st['avg_pct']:.2f}%`** · max **`{jup_st['max_pct']:.2f}%`**"
        )

    if tribunal_md.strip():
        lines.extend(["", tribunal_md.strip()])

    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="HEX // QUANT ULTRA deterministic Quant Lab.")
    parser.add_argument("--vault", type=Path, default=DEFAULT_VAULT)
    parser.add_argument("--from-json", type=Path, default=None)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--json-out", type=Path, default=None)
    parser.add_argument("--write-obsidian", action="store_true")
    args = parser.parse_args()

    if args.from_json and args.from_json.exists():
        raw = json.loads(args.from_json.read_text(encoding="utf-8"))
        state = raw.get("state") or raw
        learning_7d = raw.get("learning_7d") or {}
        private_state = raw.get("private_state") or {}
    else:
        env = _load_dotenv(REPO_ROOT / ".env")
        base_url = env.get("CLOUD_BRIDGE_URL") or ""
        secret = env.get("CLOUD_BRIDGE_SECRET") or ""
        if not base_url or not secret:
            print("ERROR: CLOUD_BRIDGE_URL or CLOUD_BRIDGE_SECRET missing in .env", file=sys.stderr)
            return 1
        state, learning_7d, private_state = fetch_edge_data(base_url, secret)

    dossier = build_quant_dossier(state, learning_7d, private_state)
    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(dossier, ensure_ascii=False, indent=2), encoding="utf-8")
    if args.write_obsidian:
        args.vault.mkdir(parents=True, exist_ok=True)
        (args.vault / ".quant_dossier.json").write_text(json.dumps(dossier, ensure_ascii=False, indent=2), encoding="utf-8")
        ql_out_path = args.vault / "06 🔬 Quant Lab.md"
        preserved_trib = ""
        if ql_out_path.exists():
            old_ql = ql_out_path.read_text(encoding="utf-8", errors="ignore")
            m_idx = old_ql.find("## ⚖️ Вердикт 4-агентного Адверсариал-Трибунала")
            if m_idx >= 0:
                preserved_trib = old_ql[m_idx:].strip()
        ql_out_path.write_text(build_quant_lab_md(dossier, tribunal_md=preserved_trib), encoding="utf-8")
    if args.json:
        print(json.dumps(dossier, ensure_ascii=False, indent=2))
    else:
        bb = dossier["baseline_bootstrap"]
        wf = dossier["walk_forward"]
        print(f"Quant Lab ready | ledger={dossier['ledger_total']} | n={bb['n']} mean={bb['mean_roi_pct']:+.1f}% P(Edge>0)={bb['prob_edge_pos']:.1f}% RoR50={bb['risk_of_ruin_50_pct']:.1f}% Kelly/2={bb['half_kelly_pct']:.1f}%")
        for r in (wf.get("rows") or [])[:5]:
            print(f"  {r['label']:18s} | n={r['n_all']:2d} IS={r['is_roi_pct']:+5.1f}% OOS={r['oos_roi_pct']:+5.1f}% PF={r['pf']:.2f} {'OVERFIT' if r['overfit'] else 'OK'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
