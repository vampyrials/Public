from __future__ import annotations

import argparse
import json
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools.insider_forensics import (
    DiskCache,
    EvmForensicsClient,
    SolanaForensicsClient,
    WalletAuditResult,
    build_ledger_stats_by_lead,
    get_env_var,
    is_legacy_4x_stamp,
    load_dotenv_file,
    load_live_bot_database,
    match_ledger_stats,
    run_wallet_database_audit,
    short_addr,
)


def _load_public_exclusions(fomo_path: Path) -> tuple[set[str], set[str]]:
    pub_h: set[str] = set()
    pub_w: set[str] = set()
    if not fomo_path.exists():
        return pub_h, pub_w
    try:
        raw = json.loads(fomo_path.read_text(encoding="utf-8"))
    except Exception:
        return pub_h, pub_w
    rows = raw if isinstance(raw, list) else (raw.get("kols") or raw.get("traders") or raw.get("wallets") or [])
    if isinstance(rows, dict):
        rows = list(rows.values())
    for item in rows:
        if not isinstance(item, dict):
            continue
        for hk in ("handle", "username", "twitter", "name"):
            hv = str(item.get(hk) or "").strip().lower().lstrip("@")
            if hv:
                pub_h.add(hv)
        for wk in ("solana", "evm", "wallet", "address", "sol_wallet", "evm_wallet"):
            wv = str(item.get(wk) or "").strip().lower()
            if wv:
                pub_w.add(wv)
    return pub_h, pub_w


def _is_broken_lower_sol(addr: str) -> bool:
    s = str(addr or "").strip()
    return bool(s and not s.startswith("0x") and not s.startswith("0X") and s == s.lower() and any(c.isalpha() for c in s))


def _real_wins_list(wins: Any) -> list[dict[str, Any]]:
    if not isinstance(wins, list):
        return []
    return [w for w in wins if isinstance(w, dict) and not is_legacy_4x_stamp(w)]


def _save_json_atomic(path: Path, data: dict[str, Any]) -> None:
    tmp_fd, tmp_name = tempfile.mkstemp(prefix=path.stem + "_", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with open(tmp_fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
        tmp_path.replace(path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def classify_entries(
    priv: dict[str, Any],
    aw: dict[str, Any],
    state: dict[str, Any],
    audit_by_wallet: dict[str, WalletAuditResult],
    pub_handles: set[str],
    pub_wallets: set[str],
) -> dict[str, Any]:
    pi_raw = priv.get("private_insiders") or []
    pi_list: list[dict[str, Any]] = []
    if isinstance(pi_raw, list):
        pi_list = [r for r in pi_raw if isinstance(r, dict) and r.get("wallet")]
    elif isinstance(pi_raw, dict):
        for k, v in pi_raw.items():
            if isinstance(v, dict):
                row = dict(v)
                row.setdefault("wallet", str(k).split(":", 1)[-1])
                pi_list.append(row)

    ll = ((state.get("dedup_state") or {}).get("learning_ledger")) or {}
    lstats_map = build_ledger_stats_by_lead(ll)
    pruned_in_aw = {
        str(k).lower()
        for k, st in (aw.get("sol_shadow_stats") or {}).items()
        if isinstance(st, dict) and st.get("pruned")
    }

    counts = {
        "KEEP": 0,
        "PURGE_SPRAY": 0,
        "PURGE_TOXIC": 0,
        "PURGE_LEGACY": 0,
        "PURGE_PUBLIC": 0,
        "PURGE_BROKEN": 0,
    }
    kept_insiders: list[dict[str, Any]] = []
    purged_prune_set: set[str] = set()
    purged_all_set: set[str] = set()
    kept_wallets_detail: list[str] = []
    purged_wallets_detail: list[tuple[str, str]] = []

    def _classify_one(addr: str, rec: dict[str, Any] | None, *, wins_key: str = "runner_wins") -> str:
        w_s = str(addr or "").strip()
        w_l = w_s.lower()
        lbl = str((rec or {}).get("label") or "").strip().lower().lstrip("@")
        if _is_broken_lower_sol(w_s):
            return "PURGE_BROKEN"
        if w_l in pub_wallets or (lbl and lbl in pub_handles):
            return "PURGE_PUBLIC"
        if w_l in pruned_in_aw or str((rec or {}).get("status") or "").lower() == "pruned":
            return "PURGE_TOXIC"

        ar = audit_by_wallet.get(w_s) or audit_by_wallet.get(w_l)
        if ar is not None:
            prof = ar.profile
            is_tight_spray = bool(
                prof is not None
                and (
                    (prof.tx_per_day is not None and prof.tx_per_day >= 25.0)
                    or (prof.tx_24h >= 30)
                    or (prof.open_mints is not None and prof.open_mints >= 60)
                )
            )
            if ar.verdict == "TOXIC":
                return "PURGE_TOXIC"
            if ar.verdict == "SPRAY_BOT" or is_tight_spray:
                return "PURGE_SPRAY"
            if ar.verdict == "HIGH_PRECISION":
                return "KEEP"
            if ar.verdict == "WATCH":
                has_real = len(ar.real_wins) >= 1 or bool((rec or {}).get("is_confirmed_alt"))
                return "KEEP" if has_real else "PURGE_LEGACY"
            if ar.verdict == "LEGACY_NOISE":
                return "PURGE_LEGACY"

        # Offline / fallback classification when RPC audit was skipped or UNVERIFIED
        lstats = match_ledger_stats(w_s, lstats_map)
        rugs = int(lstats.get("rugs") or 0)
        calls = int(lstats.get("calls") or 0)
        alive = int(lstats.get("alive") or 0)
        if rugs >= 2 or (calls >= 3 and alive == 0):
            return "PURGE_TOXIC"
        wins = (rec or {}).get(wins_key) or []
        real_w = _real_wins_list(wins)
        is_conf = bool((rec or {}).get("is_confirmed_alt"))
        co_hits = int((rec or {}).get("co_buy_hits") or 0)
        sh_wins = len((rec or {}).get("shadow_alert_wins") or [])
        status_l = str((rec or {}).get("status") or "").lower()
        if not is_conf and not real_w and sh_wins == 0 and co_hits < 2:
            if wins or status_l == "promoted":
                return "PURGE_LEGACY"
        if not real_w and not is_conf and sh_wins == 0 and wins_key == "wins":
            return "PURGE_LEGACY"
        return "KEEP"

    for rec in pi_list:
        w = str(rec.get("wallet") or "").strip()
        bucket = _classify_one(w, rec, wins_key="runner_wins")
        counts[bucket] += 1
        if bucket == "KEEP":
            kept_insiders.append(rec)
            real_n = len(_real_wins_list(rec.get("runner_wins")))
            kept_wallets_detail.append(f"{short_addr(w)} ({rec.get('status', 'candidate')}, real={real_n})")
        else:
            purged_all_set.add(w.lower())
            if bucket in ("PURGE_SPRAY", "PURGE_TOXIC"):
                purged_prune_set.add(w.lower())
            purged_wallets_detail.append((short_addr(w), bucket))

    kept_sol_shadows: dict[str, dict[str, Any]] = {}
    aw_shadow_purged: dict[str, str] = {}
    for w, rec in (aw.get("sol_shadow_wallets") or {}).items():
        if not isinstance(rec, dict):
            continue
        bucket = _classify_one(w, rec, wins_key="wins")
        if bucket == "KEEP":
            r_copy = dict(rec)
            r_copy["wins"] = _real_wins_list(rec.get("wins"))
            if r_copy["wins"]:
                kept_sol_shadows[w] = r_copy
            else:
                aw_shadow_purged[w] = "PURGE_LEGACY"
                purged_all_set.add(w.lower())
        else:
            aw_shadow_purged[w] = bucket
            purged_all_set.add(w.lower())
            if bucket in ("PURGE_SPRAY", "PURGE_TOXIC"):
                purged_prune_set.add(w.lower())

    kept_sol_cands: dict[str, dict[str, Any]] = {}
    aw_cands_removed = 0
    for w, rec in (aw.get("sol_early_candidates") or {}).items():
        if not isinstance(rec, dict):
            continue
        w_l = str(w).lower()
        if _is_broken_lower_sol(w) or w_l in purged_prune_set or w_l in pruned_in_aw or w_l in pub_wallets:
            aw_cands_removed += 1
            continue
        real_w = _real_wins_list(rec.get("wins"))
        if not real_w:
            aw_cands_removed += 1
            continue
        r_copy = dict(rec)
        r_copy["wins"] = real_w
        kept_sol_cands[w] = r_copy

    now_sec = int(time.time())
    kept_hops = [
        h for h in (priv.get("funding_hops") or [])
        if isinstance(h, dict)
        and int(h.get("expires_at") or 0) > now_sec
        and str(h.get("parent") or "").lower() not in purged_all_set
    ]
    hops_removed = len(priv.get("funding_hops") or []) - len(kept_hops)

    return {
        "counts": counts,
        "pi_total": len(pi_list),
        "kept_insiders": kept_insiders,
        "kept_hops": kept_hops,
        "hops_removed": hops_removed,
        "kept_wallets_detail": kept_wallets_detail,
        "purged_wallets_detail": purged_wallets_detail,
        "aw_shadow_before": len(aw.get("sol_shadow_wallets") or {}),
        "aw_shadow_after": len(kept_sol_shadows),
        "aw_shadow_purged": aw_shadow_purged,
        "kept_sol_shadows": kept_sol_shadows,
        "aw_cands_before": len(aw.get("sol_early_candidates") or {}),
        "aw_cands_after": len(kept_sol_cands),
        "aw_cands_removed": aw_cands_removed,
        "kept_sol_cands": kept_sol_cands,
        "pruned_to_record": purged_prune_set,
    }


def _print_summary(plan: dict[str, Any], mode_label: str) -> None:
    c = plan["counts"]
    print(f"=== HEX // ORACLE Private Insiders Cleanup ({mode_label}) ===")
    print(f"D1 private_insiders: {plan['pi_total']} -> {len(plan['kept_insiders'])} (hops removed: {plan['hops_removed']})")
    print(
        f"  KEEP={c['KEEP']}  SPRAY={c['PURGE_SPRAY']}  TOXIC={c['PURGE_TOXIC']}  "
        f"LEGACY={c['PURGE_LEGACY']}  PUBLIC={c['PURGE_PUBLIC']}  BROKEN={c['PURGE_BROKEN']}"
    )
    print(
        f"alpha_wallets.json: sol_shadow {plan['aw_shadow_before']} -> {plan['aw_shadow_after']} "
        f"| sol_cands {plan['aw_cands_before']} -> {plan['aw_cands_after']}"
    )
    if plan["kept_wallets_detail"]:
        print("KEPT D1 (" + str(len(plan["kept_wallets_detail"])) + "): " + ", ".join(plan["kept_wallets_detail"][:8]))
    if plan["purged_wallets_detail"]:
        sample_p = [f"{w}:{r.replace('PURGE_', '')}" for w, r in plan["purged_wallets_detail"][:10]]
        extra_p = len(plan["purged_wallets_detail"]) - len(sample_p)
        tail = f" (+{extra_p} more)" if extra_p > 0 else ""
        print(f"PURGED D1 sample: {', '.join(sample_p)}{tail}")
    if plan["aw_shadow_purged"]:
        sample_a = [f"{short_addr(w)}:{r.replace('PURGE_', '')}" for w, r in list(plan["aw_shadow_purged"].items())[:8]]
        print(f"PURGED sol_shadow: {', '.join(sample_a)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Clean stale/spray/legacy entries from D1 private_insiders & alpha_wallets.json")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--dry-run", action="store_true", default=True, help="Preview only (default, no writes)")
    group.add_argument("--apply", action="store_true", help="Apply cleanup to alpha_wallets.json and Edge D1")
    parser.add_argument("--no-rpc", action="store_true", help="Skip live Helius/EVM RPC wallet profiling")
    parser.add_argument("--max-wallets", type=int, default=200, help="Max wallets to profile via RPC")
    args = parser.parse_args(argv)
    do_apply = bool(args.apply)

    dotenv = load_dotenv_file(REPO_ROOT / ".env")
    state, priv, aw = load_live_bot_database(dotenv)
    pub_h, pub_w = _load_public_exclusions(REPO_ROOT / "fomo_kols.json")

    audit_by_wallet: dict[str, WalletAuditResult] = {}
    helius_key = get_env_var("HELIUS_API_KEY", dotenv)
    rpc_mode = "NO-RPC"
    if not args.no_rpc and (priv.get("private_insiders") or aw.get("sol_shadow_wallets")):
        cache_dir = Path("/tmp/hex_cleanup_forensics_cache")
        cache = DiskCache(cache_dir)
        pn_token = get_env_var("PUBLICNODE_TOKEN", dotenv)
        with httpx.Client(timeout=15.0) as http:
            sol_client = SolanaForensicsClient(http, cache, helius_api_key=helius_key)
            evm_client = EvmForensicsClient(http, cache, publicnode_token=pn_token, dotenv=dotenv)
            audit_results, _meta = run_wallet_database_audit(
                state, priv, aw, sol_client, evm_client, max_wallets=max(1, args.max_wallets), verbose=False
            )
            for ar in audit_results:
                audit_by_wallet[ar.wallet] = ar
                audit_by_wallet[ar.wallet.lower()] = ar
            rpc_mode = "HELIUS-ASC" if helius_key else "PUBLIC-RPC"

    plan = classify_entries(priv, aw, state, audit_by_wallet, pub_h, pub_w)
    mode_lbl = f"{'APPLY' if do_apply else 'DRY-RUN'} | {rpc_mode}"
    _print_summary(plan, mode_lbl)

    if not do_apply:
        return 0

    # 1. Atomically update alpha_wallets.json
    aw_path = REPO_ROOT / "alpha_wallets.json"
    now_ts = int(time.time())
    aw_out = dict(aw)
    aw_out["sol_shadow_wallets"] = plan["kept_sol_shadows"]
    aw_out["sol_early_candidates"] = plan["kept_sol_cands"]
    stats_out = dict(aw.get("sol_shadow_stats") or {})
    for w_l in plan["pruned_to_record"]:
        st = dict(stats_out.get(w_l) or {"calls": 0, "wins_2x": 0, "alive_wins": 0, "rugs": 0, "fast_exits": 0})
        st["pruned"] = True
        st["prune_reason"] = "forensic_purge"
        st["updated_at"] = now_ts
        stats_out[w_l] = st
    aw_out["sol_shadow_stats"] = stats_out
    aw_out["saved_at"] = now_ts
    _save_json_atomic(aw_path, aw_out)
    print(f"Saved cleaned {aw_path.name}")

    # 2. Replace private_insiders_v1 & funding_hops_v1 in Cloudflare Edge D1
    base_url = get_env_var("CLOUD_BRIDGE_URL", dotenv).rstrip("/")
    secret = get_env_var("CLOUD_BRIDGE_SECRET", dotenv)
    if not base_url or not secret:
        print("Skipped D1 sync: missing CLOUD_BRIDGE_URL / CLOUD_BRIDGE_SECRET")
        return 1
    headers = {"Authorization": f"Bearer {secret}", "Content-Type": "application/json"}
    payload = {
        "private_insiders": plan["kept_insiders"],
        "funding_hops": plan["kept_hops"],
        "replace_private_insiders": True,
        "replace_funding_hops": True,
    }
    with httpx.Client(timeout=15.0) as http:
        r = http.post(f"{base_url}/api/private/sync", json=payload, headers=headers)
        r.raise_for_status()
        rb = http.get(f"{base_url}/api/private/state", headers=headers)
        rb.raise_for_status()
        rb_data = rb.json()
        print(
            f"D1 verified readback: private_insiders={len(rb_data.get('private_insiders') or [])} "
            f"| funding_hops={len(rb_data.get('funding_hops') or [])}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
