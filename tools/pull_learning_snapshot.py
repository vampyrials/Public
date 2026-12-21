from __future__ import annotations

"""
Deterministic (0-LLM, 0-hallucination) snapshot analyzer for HEX // ORACLE.
Pulls live telemetry, setup EV ledger, and D1 learning summary from private Cloudflare Edge,
then writes clean Markdown reports directly into the private Obsidian vault
(C:\\Users\\zero\\Documents\\HEX-Oracle-Brain).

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

DEFAULT_VAULT = Path(r"C:\Users\zero\Documents\HEX-Oracle-Brain")
REPO_ROOT = Path(__file__).resolve().parent.parent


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


def aggregate_setup_ev(ledger: dict[str, Any]) -> list[dict[str, Any]]:
    buckets: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for rec in (ledger or {}).values():
        if not isinstance(rec, dict) or not rec.get("entry_mcap"):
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
        wins_2x = sum(1 for x in items if float(x.get("max_mult") or 1.0) >= 2.0)
        wins_5x = sum(1 for x in items if float(x.get("max_mult") or 1.0) >= 5.0)
        rugs = sum(1 for x in items if str(x.get("outcome") or "") == "rug")
        mults = [float(x.get("max_mult") or 1.0) for x in items]
        avg_m = sum(mults) / max(n, 1)
        med_m = statistics.median(mults) if mults else 1.0
        wr_pct = (wins_2x / max(n, 1)) * 100.0
        rug_pct = (rugs / max(n, 1)) * 100.0
        rows.append(
            {
                "source": src,
                "setup": setup,
                "chain": chain,
                "count": n,
                "wins_2x": wins_2x,
                "wins_5x": wins_5x,
                "rugs": rugs,
                "wr_pct": wr_pct,
                "rug_pct": rug_pct,
                "avg_mult": avg_m,
                "med_mult": med_m,
            }
        )
    rows.sort(key=lambda r: (r["count"], r["wr_pct"], r["avg_mult"]), reverse=True)
    return rows


def build_verdicts_lines(
    *,
    setup_rows: list[dict[str, Any]],
    ledger: dict[str, Any],
    private_state: dict[str, Any],
) -> list[str]:
    """Deterministic (0% AI) auto-verdicts: what prints money vs what to mute/cut."""
    boost_setups = [
        r for r in setup_rows
        if r["count"] >= 5 and (r["wr_pct"] >= 45.0 or r["avg_mult"] >= 3.0) and r["rug_pct"] <= 25.0
    ]
    cut_setups = [
        r for r in setup_rows
        if r["count"] >= 5 and (r["wr_pct"] < 15.0 or r["rug_pct"] >= 40.0)
    ]

    rep_map = private_state.get("trader_rep_summary") if isinstance(private_state.get("trader_rep_summary"), dict) else {}
    pinned_set = {str(x).lower() for x in (private_state.get("pinned_vips") or [])}

    # Combine ledger + D1 rep_summary for trader verdicts
    ledger_by_trader: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in (ledger or {}).values():
        if isinstance(rec, dict) and rec.get("lead"):
            lead_l = str(rec["lead"]).strip().lstrip("@").lower()
            if lead_l:
                ledger_by_trader[lead_l].append(rec)

    top_traders: list[str] = []
    mute_traders: list[str] = []
    all_handles = sorted(set(rep_map.keys()) | set(ledger_by_trader.keys()))
    for h in all_handles:
        rep = rep_map.get(h) if isinstance(rep_map.get(h), dict) else {}
        rep_sum = int(rep.get("rep_sum") or 0)
        flips = int(rep.get("flipper_cnt") or 0)
        ev_cnt = int(rep.get("events_cnt") or 0)
        l_items = ledger_by_trader.get(h) or []
        l_n = len(l_items)
        l_wins = sum(1 for x in l_items if float(x.get("max_mult") or 1.0) >= 2.0)
        l_rugs = sum(1 for x in l_items if str(x.get("outcome") or "") == "rug")
        fn = _safe_filename(h)
        star = " ★" if h in pinned_set else ""
        if (l_wins >= 2 and l_rugs == 0) or (rep_sum >= 3 and flips == 0 and ev_cnt >= 2):
            top_traders.append(f"[[{fn}|@{h}]]{star} (rep `{rep_sum:+d}`, 2x+: `{l_wins}/{l_n}`)")
        elif flips >= 2 or rep_sum <= -3 or (l_n >= 4 and l_wins == 0) or l_rugs >= 2:
            mute_traders.append(f"[[{fn}|@{h}]]{star} (rep `{rep_sum:+d}`, flips: `{flips}`, rugs: `{l_rugs}`)")

    hops = private_state.get("funding_hops") or []
    insiders = private_state.get("private_insiders") or []
    dev_g = private_state.get("dev_insider_graph") or []
    dev_multi = sum(1 for g in dev_g if isinstance(g, dict) and int(g.get("hits") or 0) >= 2)
    pre_dp = private_state.get("pre_dexpaid_graph") or []

    out = [
        "## 🚦 Авто-вердикты (0% ИИ — чистая математика)",
        "",
        "### 🟢 Усилить / Печатает деньги",
    ]
    if boost_setups:
        for r in boost_setups[:8]:
            out.append(
                f"- Сетап `{r['source']}/{r['setup']}` (`{r['chain']}`): **{r['count']}** сигн. · "
                f"WR 2x+ **{r['wr_pct']:.0f}%** · Avg ATH **×{r['avg_mult']:.2f}** → кандидат в APEX"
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
        f"- Активных **Funding Hops (`A → B`)**: **{len(hops)}** · Подтверждённых инсайдеров: **{len(insiders)}**",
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
) -> str:
    lines: list[str] = [
        "---",
        "tags: [hex-oracle, scoreboard, ev, auto-generated]",
        f"updated: {now_iso}",
        "---",
        "",
        "# 01 📊 Статистика сетапов (Live EV)",
        "",
        f"> Автоматически рассчитано скриптом `tools/pull_learning_snapshot.py` из приватного Cloudflare Edge KV/D1 (**0 LLM-выдумок**).  ",
        f"> Обновлено: `{now_iso}` · Отслеживаемых сигналов в ledger: **{len(ledger)}**",
        "",
        "Навигация: [[00 🏠 Главная]] · [[🕸 Связи/🕸 Карта связей]] · [[02 🧪 Обновления]] · [[04 ❌ Баги]]",
        "",
    ]
    lines.extend(
        build_verdicts_lines(
            setup_rows=setup_rows,
            ledger=ledger,
            private_state=private_state or {},
        )
    )
    lines.extend([
        "## Таблица эффективности сетапов (Setup EV)",
        "",
    ])
    if setup_rows:
        lines.append("| Ветка | Сетап | Сеть | Сигналов | 2x+ | 5x+ | Раги | WR 2x+ | Avg ATH | Med ATH |")
        lines.append("|---|---|---|---:|---:|---:|---:|---:|---:|---:|")
        for r in setup_rows:
            lines.append(
                f"| `{r['source']}` | `{r['setup']}` | `{r['chain']}` | {r['count']} | {r['wins_2x']} | "
                f"{r['wins_5x']} | {r['rugs']} | {r['wr_pct']:.0f}% | ×{r['avg_mult']:.2f} | ×{r['med_mult']:.2f} |"
            )
    else:
        lines.append("_Пока 0 сигналов в `learning_ledger` — данные начнут копиться автоматически с первого нового алерта после деплоя._")

    lines.append("")
    lines.append("## Последние 20 сигналов в Ledger (Entry → ATH)")
    lines.append("")
    recent = sorted(ledger.values(), key=lambda x: float(x.get("ts") or 0.0), reverse=True)[:20]
    if recent:
        lines.append("| Время UTC | Сеть | Тикер | Сетап | Киты | Entry MC | ATH MC | Max × | Исход |")
        lines.append("|---|---|---|---|---:|---:|---:|---:|---|")
        for it in recent:
            t_str = datetime.fromtimestamp(float(it.get("ts") or 0.0), tz=timezone.utc).strftime("%m-%d %H:%M")
            lines.append(
                f"| `{t_str}` | `{it.get('chain')}` | `${it.get('symbol')}` | `{it.get('setup')}` | "
                f"{int(it.get('whales') or 1)} | {_fmt_usd(it.get('entry_mcap'))} | {_fmt_usd(it.get('peak_mcap'))} | "
                f"×{float(it.get('max_mult') or 1.0):.2f} | `{it.get('outcome')}` |"
            )
    else:
        lines.append("_Пусто._")

    if learning_7d and learning_7d.get("ok"):
        lines.append("")
        lines.append("## D1 Trade Outcomes (7 дней)")
        lines.append("")
        lines.append(f"- Закрыто сделок: **{int(learning_7d.get('total') or 0)}**")
        lines.append(f"- Победы (2x+): **{int(learning_7d.get('wins') or 0)}** · Раги: **{int(learning_7d.get('rugs') or 0)}**")
        if learning_7d.get("avg_mult"):
            lines.append(f"- Средний пик: **×{float(learning_7d.get('avg_mult') or 0.0):.2f}**")

    lines.append("")
    return "\n".join(lines)


def build_daily_audit_md(
    *,
    day_str: str,
    now_iso: str,
    telemetry: dict[str, Any],
    ledger: dict[str, Any],
    setup_rows: list[dict[str, Any]],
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
            ok_s = "✅ OK" if srec.get("ok") else "❌ DOWN"
            err_s = str(srec.get("err") or "—").replace("|", "/")
            lines.append(f"| `{sname}` | {ok_s} | {int(srec.get('quiet_s') or 0)} | `{err_s}` |")
    else:
        lines.append("| — | _нет данных_ | 0 | — |")

    lines.append("")
    lines.append("## 2. Воронка событий и отсевов (Telemetry)")
    lines.append("")
    for bucket in ("helius_ws", "evm_wss_raw", "evm_wss_ev", "evm_wss_drop", "fomo_ws", "alerts_sent"):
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
        for r in setup_rows[:10]:
            lines.append(
                f"- `{r['source']}/{r['setup']}` ({r['chain']}): **{r['count']}** сигн. · "
                f"WR 2x+ **{r['wr_pct']:.0f}%** · Avg ATH **×{r['avg_mult']:.2f}** · Раги: **{r['rugs']}**"
            )
    else:
        lines.append(f"- В `learning_ledger` сейчас **{len(ledger)}** записей (свежий запуск — ждём накопления 24–48ч).")

    lines.append("")
    lines.append("## 4. Выводы агента и кандидаты на правки")
    lines.append("")
    lines.append("- _Заполняется агентом Antigravity после разбора цифр выше. Любая правка кода — только после автотестов и подтверждения пользователя._")
    lines.append("")
    return "\n".join(lines)


def _safe_filename(name: str) -> str:
    cleaned = "".join(ch if (ch.isalnum() or ch in "-_") else "_" for ch in str(name or "").strip().lstrip("@"))
    return cleaned[:48] or "unknown"


def sync_whales_folder(
    *,
    vault: Path,
    now_iso: str,
    ledger: dict[str, Any],
    private_state: dict[str, Any] | None = None,
) -> int:
    """Generates/updates per-whale Markdown notes in 🐋 Киты/ from ledger + D1 rep_summary + pinned VIPs."""
    whales_dir = vault / "🐋 Киты"
    whales_dir.mkdir(parents=True, exist_ok=True)
    pstate = private_state or {}
    rep_map = pstate.get("trader_rep_summary") if isinstance(pstate.get("trader_rep_summary"), dict) else {}
    pinned_set = {str(x).strip().lower() for x in (pstate.get("pinned_vips") or []) if str(x).strip()}

    by_whale: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in (ledger or {}).values():
        if not isinstance(rec, dict):
            continue
        lead = str(rec.get("lead") or "").strip().lstrip("@")
        if lead:
            by_whale[lead.lower()].append(rec)

    all_keys = sorted(
        set(by_whale.keys()) | set(rep_map.keys()) | pinned_set,
        key=lambda k: (
            1 if k in pinned_set else 0,
            len(by_whale.get(k) or []),
            int((rep_map.get(k) or {}).get("rep_sum") or 0) if isinstance(rep_map.get(k), dict) else 0,
            int((rep_map.get(k) or {}).get("events_cnt") or 0) if isinstance(rep_map.get(k), dict) else 0,
        ),
        reverse=True,
    )[:80]

    written = 0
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
        if flips >= 2 or rep_sum <= -3 or (n >= 4 and wins_2x == 0):
            status = "fade"
        elif is_vip or (wins_2x >= 2 and rugs == 0) or rep_sum >= 3:
            status = "core"
        else:
            status = "watching"

        md_lines = [
            "---",
            "tags: [hex-oracle, whale, auto-generated]",
            f"handle: {disp}",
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
            f"# 🐋 @{disp}{' ★ VIP' if is_vip else ''}",
            "",
            f"- **Статус:** `{status}` · **Rep:** `{rep_sum:+d}` (событий: `{rep_ev}`, флипов: `{flips}`)",
            f"- **Ledger EV:** сигналов **{n}** · **WR 2x+:** **{wr:.0f}%** · **Avg ATH:** **×{avg_m:.2f}** · **Раги:** **{rugs}**",
            f"- **Профиль:** [FOMO](https://fomo.family/profile/{disp}) · [X](https://x.com/{disp})",
            "- Навигация: [[🐋 Обзор китов]] · [[🕸 Связи/🕸 Карта связей]] · [[01 📊 Статистика]] · [[00 🏠 Главная]]",
            "",
        ]
        if items:
            md_lines.extend([
                "## История сигналов",
                "",
                "| Дата UTC | Сеть | Тикер | Сетап | Entry MC | ATH MC | Max × | Исход |",
                "|---|---|---|---|---:|---:|---:|---|",
            ])
            for it in sorted(items, key=lambda x: float(x.get("ts") or 0.0), reverse=True)[:25]:
                t_str = datetime.fromtimestamp(float(it.get("ts") or 0.0), tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
                md_lines.append(
                    f"| `{t_str}` | `{it.get('chain')}` | `${it.get('symbol')}` | `{it.get('setup')}` | "
                    f"{_fmt_usd(it.get('entry_mcap'))} | {_fmt_usd(it.get('peak_mcap'))} | "
                    f"×{float(it.get('max_mult') or 1.0):.2f} | `{it.get('outcome')}` |"
                )
            md_lines.append("")
        (whales_dir / f"{_safe_filename(disp)}.md").write_text("\n".join(md_lines), encoding="utf-8")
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
    return written


def _explorer_wallet_url(chain: str, addr: str) -> str:
    ch = str(chain or "solana").lower()
    if ch == "solana":
        return f"https://solscan.io/account/{addr}"
    if ch == "base":
        return f"https://basescan.org/address/{addr}"
    if ch == "bsc":
        return f"https://bscscan.com/address/{addr}"
    return f"https://etherscan.io/address/{addr}"


def sync_connections_graph(
    *,
    vault: Path,
    now_iso: str,
    private_state: dict[str, Any],
) -> int:
    """Builds Obsidian Graph View notes in 🕸 Связи/ for Funding Hops, Shared Funders, Insiders & Dev Circles."""
    conn_dir = vault / "🕸 Связи"
    conn_dir.mkdir(parents=True, exist_ok=True)

    hops = [h for h in (private_state.get("funding_hops") or []) if isinstance(h, dict) and h.get("child")]
    insiders = [r for r in (private_state.get("private_insiders") or []) if isinstance(r, dict) and r.get("wallet")]
    dev_graph = [g for g in (private_state.get("dev_insider_graph") or []) if isinstance(g, dict) and g.get("creator_wallet")]
    pre_dp = [p for p in (private_state.get("pre_dexpaid_graph") or []) if isinstance(p, dict) and p.get("wallet")]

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
        parent_node = f"Дев_{parent[:6]}" if p_role == "winner_dev" else f"Родитель_{parent[:6]}"
        child_node = f"Hop_{child[:6]}"
        fname = f"{child_node}.md"
        active_files.add(fname)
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

    # 2. Private Insiders & Shared Funders hub nodes
    donor_to_insiders: dict[str, list[str]] = defaultdict(list)
    for r in insiders[:50]:
        w = str(r.get("wallet") or "")
        ch = str(r.get("chain") or "solana")
        funder = str(r.get("funder") or "").strip()
        mvip = str(r.get("matched_vip") or "").strip()
        lbl = str(r.get("label") or w[:8])
        wins_cnt = len(r.get("runner_wins") or [])
        node_name = f"Инсайдер_{w[:6]}"
        fname = f"{node_name}.md"
        active_files.add(fname)
        links = ["[[🕸 Карта связей]]"]
        if funder:
            d_node = f"Донор_{funder[:6]}"
            donor_to_insiders[funder].append(node_name)
            links.append(f"[[{d_node}]]")
        if mvip and not mvip.startswith(("alt:", "donor:", "shadow:")):
            links.append(f"[[{_safe_filename(mvip)}|@{mvip}]]")
        (conn_dir / fname).write_text(
            "\n".join([
                "---",
                "tags: [hex-oracle, insider, graph, auto-generated]",
                f"chain: {ch}",
                f"status: {r.get('status') or 'candidate'}",
                f"wins: {wins_cnt}",
                f"updated: {now_iso}",
                "---",
                "",
                f"# 🕵️ {node_name} ({lbl})",
                "",
                f"- **Кошелёк:** [`{w}`]({_explorer_wallet_url(ch, w)})",
                f"- **Источник:** `{r.get('source') or 'unknown'}` · **Ранних ракет:** **{wins_cnt}** · **Co-buy:** **{int(r.get('co_buy_hits') or 0)}**",
                f"- **Связи:** {' · '.join(links)}",
                "",
            ]),
            encoding="utf-8",
        )
        written_nodes += 1

    for donor_addr, ins_nodes in donor_to_insiders.items():
        d_node = f"Донор_{donor_addr[:6]}"
        fname = f"{d_node}.md"
        active_files.add(fname)
        links_s = " · ".join(f"[[{n}]]" for n in ins_nodes)
        (conn_dir / fname).write_text(
            "\n".join([
                "---",
                "tags: [hex-oracle, donor, graph, auto-generated]",
                f"funded_count: {len(ins_nodes)}",
                f"updated: {now_iso}",
                "---",
                "",
                f"# 🏦 {d_node} (Shared Funder)",
                "",
                f"- **Кошелёк-донор:** [`{donor_addr}`]({_explorer_wallet_url('solana', donor_addr)})",
                f"- **Зафондил инсайдеров ({len(ins_nodes)}):** {links_s}",
                "- Навигация: [[🕸 Карта связей]]",
                "",
            ]),
            encoding="utf-8",
        )
        written_nodes += 1

    # 3. Dev Circles (grouped by creator_wallet -> top 12 devs)
    by_dev: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for g in dev_graph:
        by_dev[str(g["creator_wallet"])].append(g)
    ranked_devs = sorted(
        by_dev.items(),
        key=lambda kv: (sum(1 for x in kv[1] if int(x.get("hits") or 0) >= 2), len(kv[1])),
        reverse=True,
    )[:12]
    for dev_addr, entries in ranked_devs:
        ch = str(entries[0].get("chain") or "solana")
        syms = sorted({str(x.get("last_symbol") or "") for x in entries if x.get("last_symbol")})
        d_node = f"Дев_{dev_addr[:6]}"
        fname = f"{d_node}.md"
        active_files.add(fname)
        b_lines = []
        for e in sorted(entries, key=lambda x: int(x.get("hits") or 0), reverse=True)[:15]:
            bw = str(e.get("wallet") or "")
            bhits = int(e.get("hits") or 1)
            badge = " 🔥 **REPEAT**" if bhits >= 2 else ""
            b_lines.append(f"- [`{bw[:6]}..{bw[-4:]}`]({_explorer_wallet_url(ch, bw)}) — **{bhits}** токен(ов), последний `${e.get('last_symbol')}`{badge}")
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
        written_nodes += 1

    # Prune stale auto-generated notes in 🕸 Связи/
    for old_md in conn_dir.glob("*.md"):
        if old_md.name in active_files:
            continue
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
        "> Открой **Graph View** (`Ctrl+G`) в Obsidian, чтобы увидеть кластеры доноров, девов и их новых кошельков.",
        "",
        "Навигация: [[00 🏠 Главная]] · [[01 📊 Статистика]] · [[🐋 Киты/🐋 Обзор китов]]",
        "",
        f"## 🔀 Активные Funding Hops (`A → B`, TTL 72ч) — {len(hops)}",
        "",
    ]
    if hops:
        idx.append("| Родитель | Роль | Новый кош (Hop) | SOL | Глубина | Нода |")
        idx.append("|---|---|---|---:|---:|---|")
        for h in hops[:30]:
            p = str(h.get("parent") or "")
            c = str(h.get("child") or "")
            ch = str(h.get("chain") or "solana")
            idx.append(
                f"| `{p[:6]}..{p[-4:]}` ({h.get('parent_label') or ''}) | `{h.get('parent_role')}` | "
                f"[`{c[:6]}..{c[-4:]}`]({_explorer_wallet_url(ch, c)}) | {float(h.get('sol_amount') or 0):.2f} | "
                f"{int(h.get('hop_depth') or 1)} | [[Hop_{c[:6]}]] |"
            )
    else:
        idx.append("_Пока 0 активных переездов в D1 — как только `winner_dev` / VIP / инсайдер перекинет SOL на свежий кош, связь появится здесь автоматически._")

    idx.extend(["", f"## 🕵️ Подтверждённые инсайдеры и Shared Funders — {len(insiders)}", ""])
    if insiders:
        idx.append("| Нода | Сеть | Статус | Связь (VIP / Донор) | Ракет | Co-buy |")
        idx.append("|---|---|---|---|---:|---:|")
        for r in insiders[:30]:
            w = str(r.get("wallet") or "")
            idx.append(
                f"| [[Инсайдер_{w[:6]}]] | `{r.get('chain')}` | `{r.get('status')}` | "
                f"`{r.get('matched_vip') or r.get('funder') or '—'}` | {len(r.get('runner_wins') or [])} | "
                f"{int(r.get('co_buy_hits') or 0)} |"
            )
    else:
        idx.append("_Пока 0 подтверждённых инсайдеров — `Reverse-Miner` и `Pre-VIP` копят совпадения._")

    idx.extend(["", f"## 🏆 Dev-круги (`Dev ↔ Ранние покупатели`) — {len(by_dev)} девов / {len(dev_graph)} связей", ""])
    if ranked_devs:
        idx.append("| Дев | Сеть | Токены | Ранних пок. | Повторных (2+) |")
        idx.append("|---|---|---|---:|---:|")
        for dev_addr, entries in ranked_devs:
            ch = str(entries[0].get("chain") or "solana")
            syms = ", ".join("$" + s for s in sorted({str(x.get("last_symbol") or "") for x in entries if x.get("last_symbol")})[:3])
            rep_c = sum(1 for x in entries if int(x.get("hits") or 0) >= 2)
            idx.append(f"| [[Дев_{dev_addr[:6]}]] | `{ch}` | {syms or '—'} | {len(entries)} | **{rep_c}** |")
    else:
        idx.append("_Пусто._")

    if pre_dp:
        idx.extend(["", f"## 💎 Pre-DexPaid входы — {len(pre_dp)}", ""])
        for p in pre_dp[:15]:
            pw = str(p.get("wallet") or "")
            pch = str(p.get("chain") or "solana")
            idx.append(f"- `{pch}` [`{pw[:6]}..{pw[-4:]}`]({_explorer_wallet_url(pch, pw)}) (`{p.get('label') or ''}`) — хитов: **{int(p.get('hits') or 1)}**")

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

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    day_str = now_utc.strftime("%Y-%m-%d")

    setup_rows = aggregate_setup_ev(ledger)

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
        ),
        encoding="utf-8",
    )

    audit_path = audits_dir / f"{day_str}.md"
    audit_path.write_text(
        build_daily_audit_md(
            day_str=day_str, now_iso=now_iso, telemetry=telemetry, ledger=ledger, setup_rows=setup_rows
        ),
        encoding="utf-8",
    )
    whales_cnt = sync_whales_folder(vault=vault, now_iso=now_iso, ledger=ledger, private_state=private_state)
    graph_cnt = sync_connections_graph(vault=vault, now_iso=now_iso, private_state=private_state)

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
