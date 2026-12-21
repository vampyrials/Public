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


def fetch_edge_data(base_url: str, secret: str) -> tuple[dict[str, Any], dict[str, Any]]:
    hdr = {"Authorization": f"Bearer {secret}", "Accept": "application/json"}
    state: dict[str, Any] = {}
    learning_7d: dict[str, Any] = {}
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
    return state, learning_7d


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


def build_scoreboard_md(
    *,
    now_iso: str,
    ledger: dict[str, Any],
    setup_rows: list[dict[str, Any]],
    learning_7d: dict[str, Any],
) -> str:
    lines: list[str] = [
        "---",
        "tags: [hex-oracle, scoreboard, ev, auto-generated]",
        f"updated: {now_iso}",
        "---",
        "",
        "# 03 — Setup EV Scoreboard (Live Ground Truth)",
        "",
        f"> Автоматически рассчитано скриптом `tools/pull_learning_snapshot.py` из приватного Cloudflare Edge KV/D1 (**0 LLM-выдумок**).  ",
        f"> Обновлено: `{now_iso}` · Отслеживаемых сигналов в ledger: **{len(ledger)}**",
        "",
        "Связанные заметки: [[00-INDEX]] · [[04-Experiments]] · [[02-Pitfalls-AntiHallucination]]",
        "",
        "## Таблица эффективности сетапов (Setup EV)",
        "",
    ]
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
        f"# Daily Audit — {day_str}",
        "",
        f"> Снимок снят: `{now_iso}` (сухие факты из Edge KV, 0 сообщений в группу).",
        f"> Навигация: [[00-INDEX]] · [[03-Setup-Scoreboard]] · [[04-Experiments]]",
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
) -> int:
    """Generates/updates per-whale Markdown notes in 06-Whales/ with YAML properties (Dataview + Graph View)."""
    whales_dir = vault / "06-Whales"
    whales_dir.mkdir(parents=True, exist_ok=True)

    by_whale: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in (ledger or {}).values():
        if not isinstance(rec, dict):
            continue
        lead = str(rec.get("lead") or "").strip().lstrip("@")
        if lead:
            by_whale[lead.lower()].append(rec)

    written = 0
    for h_low, items in sorted(by_whale.items(), key=lambda kv: len(kv[1]), reverse=True)[:60]:
        disp = str(items[0].get("lead") or h_low).strip().lstrip("@")
        n = len(items)
        wins_2x = sum(1 for x in items if float(x.get("max_mult") or 1.0) >= 2.0)
        rugs = sum(1 for x in items if str(x.get("outcome") or "") == "rug")
        avg_m = sum(float(x.get("max_mult") or 1.0) for x in items) / max(n, 1)
        wr = (wins_2x / max(n, 1)) * 100.0
        chains = sorted({str(x.get("chain") or "") for x in items if x.get("chain")})
        status = "core" if (wins_2x >= 2 and rugs == 0) else ("fade" if (n >= 3 and wins_2x == 0) else "watching")

        md_lines = [
            "---",
            "tags: [hex-oracle, whale]",
            f"handle: {disp}",
            f"status: {status}",
            f"signals: {n}",
            f"wins_2x: {wins_2x}",
            f"rugs: {rugs}",
            f"wr_pct: {wr:.0f}",
            f"avg_ath: {avg_m:.2f}",
            f"chains: [{', '.join(chains)}]",
            f"updated: {now_iso}",
            "---",
            "",
            f"# 🐋 @{disp}",
            "",
            f"- **Статус:** `{status}` · **Сигналов:** **{n}** · **WR 2x+:** **{wr:.0f}%** · **Avg ATH:** **×{avg_m:.2f}** · **Раги:** **{rugs}**",
            f"- **Профиль:** [FOMO](https://fomo.family/profile/{disp}) · [X](https://x.com/{disp})",
            "- Навигация: [[00-Whales-Overview]] · [[03-Setup-Scoreboard]] · [[00-INDEX]]",
            "",
            "## История сигналов",
            "",
            "| Дата UTC | Сеть | Тикер | Сетап | Entry MC | ATH MC | Max × | Исход |",
            "|---|---|---|---|---:|---:|---:|---|",
        ]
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
        "# 🐋 06 — Whales & Insiders Graph",
        "",
        f"> Автоматически обновляется из `learning_ledger` (**{written}** активных профилей). Навигация: [[00-INDEX]] · [[03-Setup-Scoreboard]]",
        "",
        "## Живая таблица китов (Dataview)",
        "",
        "```dataview",
        "TABLE status AS Status, signals AS Calls, wr_pct + \"%\" AS WR, \"×\" + avg_ath AS \"Avg ATH\", rugs AS Rugs, chains AS Chains",
        "FROM \"06-Whales\" AND #whale",
        "SORT wr_pct DESC, avg_ath DESC",
        "```",
        "",
    ]
    (whales_dir / "00-Whales-Overview.md").write_text("\n".join(overview), encoding="utf-8")
    return written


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

    state, learning_7d = fetch_edge_data(base_url, secret)
    dedup_state = state.get("dedup_state") if isinstance(state.get("dedup_state"), dict) else {}
    telemetry = dedup_state.get("telemetry") if isinstance(dedup_state.get("telemetry"), dict) else {}
    ledger = dedup_state.get("learning_ledger") if isinstance(dedup_state.get("learning_ledger"), dict) else {}

    now_utc = datetime.now(timezone.utc)
    now_iso = now_utc.strftime("%Y-%m-%d %H:%M UTC")
    day_str = now_utc.strftime("%Y-%m-%d")

    setup_rows = aggregate_setup_ev(ledger)

    vault: Path = args.vault
    audits_dir = vault / "05-Audits"
    audits_dir.mkdir(parents=True, exist_ok=True)

    scoreboard_path = vault / "03-Setup-Scoreboard.md"
    scoreboard_path.write_text(
        build_scoreboard_md(now_iso=now_iso, ledger=ledger, setup_rows=setup_rows, learning_7d=learning_7d),
        encoding="utf-8",
    )

    audit_path = audits_dir / f"{day_str}.md"
    audit_path.write_text(
        build_daily_audit_md(
            day_str=day_str, now_iso=now_iso, telemetry=telemetry, ledger=ledger, setup_rows=setup_rows
        ),
        encoding="utf-8",
    )
    whales_cnt = sync_whales_folder(vault=vault, now_iso=now_iso, ledger=ledger)

    if args.print_summary:
        counts = telemetry.get("counts") if isinstance(telemetry.get("counts"), dict) else {}
        print(f"Vault updated: {vault}")
        print(f"Ledger alerts: {len(ledger)} | Setup buckets: {len(setup_rows)} | Whales notes: {whales_cnt}")
        print(f"Helius WS: {counts.get('helius_ws', {})}")
        print(f"EVM WSS ev: {counts.get('evm_wss_ev', {})} | drop: {counts.get('evm_wss_drop', {})}")
        print(f"Alerts sent: {counts.get('alerts_sent', {})}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
