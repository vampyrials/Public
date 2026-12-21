from __future__ import annotations

from datetime import datetime, timezone
import html
from typing import Any, Callable

from alpha_hunter import AlphaHunter
from formatting_ui import _trim_caption_html, format_usd

_EMOJI_FN: Callable[[str], str] | None = None
_FOMO_TOKEN_URL_FN: Callable[[str, str], str] | None = None
_FOMO_PROFILE_URL_FN: Callable[[str], str] | None = None


def bind_digest_ui_providers(
    emoji_fn: Callable[[str], str],
    fomo_token_url_fn: Callable[[str, str], str],
    fomo_profile_url_fn: Callable[[str], str],
) -> None:
    global _EMOJI_FN, _FOMO_TOKEN_URL_FN, _FOMO_PROFILE_URL_FN
    _EMOJI_FN = emoji_fn
    _FOMO_TOKEN_URL_FN = fomo_token_url_fn
    _FOMO_PROFILE_URL_FN = fomo_profile_url_fn


def _ui_emoji(slot: str) -> str:
    if _EMOJI_FN is not None:
        return _EMOJI_FN(slot)
    return {"vip": "👑", "mute": "🔇", "combo": "🔥", "brain": "⚙️"}.get(slot, "🔥")


def _fomo_token_url(chain_id: str, address: str) -> str:
    if _FOMO_TOKEN_URL_FN is not None:
        return _FOMO_TOKEN_URL_FN(chain_id, address)
    return f"https://fomo.family/token/{address}"


def _fomo_profile_url(handle: str) -> str:
    if _FOMO_PROFILE_URL_FN is not None:
        return _FOMO_PROFILE_URL_FN(handle)
    return f"https://fomo.family/profile/{handle.lstrip('@')}"


def format_digest_tab_caption(
    tab: str,
    digest: dict[str, Any],
    alpha_hunter: AlphaHunter | None = None,
) -> str:
    """Компактная объединённая HTML-подпись отчёта по ВСЕМ сетям (EVM + Elysium + Solana)."""
    date_str = html.escape(str(digest.get("date_str") or datetime.now(timezone.utc).strftime("%d.%m.%Y")))
    total = int(digest.get("total_tokens") or 0)
    green = int(digest.get("green_count") or 0)
    rugs = int(digest.get("rugs") or 0)
    avg_peak = float(digest.get("avg_peak_mult") or 0.0)

    def _short_ch(ch_raw: str) -> str:
        c = str(ch_raw or "elysium").lower()
        return {"ethereum": "ETH", "eth": "ETH", "bsc": "BSC", "bnb": "BSC", "base": "BASE", "solana": "SOL", "sol": "SOL", "elysium": "ELYS"}.get(c, c.upper()[:4])

    if tab == "traders":
        lines = [
            f"{_ui_emoji('vip')} <b>REPORT · TRADERS ({date_str})</b>",
            "",
        ]
        multi_d = digest.get("multichain") if isinstance(digest.get("multichain"), dict) else None
        evm_snipers = (multi_d.get("top_snipers") or [])[:5] if multi_d else (digest.get("top_snipers") or [])[:5]
        if evm_snipers:
            bq: list[str] = ["<b>🌐 EVM + Elysium:</b>"]
            for i, t in enumerate(evm_snipers, 1):
                h = str(t.get("handle") or "")
                h_lbl = (h[:12] + "…") if len(h) > 13 else h
                p_url = html.escape(_fomo_profile_url(h), quote=True)
                rugs_t = int(t.get("rugs") or 0)
                rug_s = f" ({rugs_t}r)" if rugs_t else ""
                bq.append(
                    f'{i}. <a href="{p_url}"><b>@{html.escape(h_lbl)}</b></a> · '
                    f'<code>×{float(t.get("avg_mult") or 0.0):.1f}</code> · '
                    f'{int(t.get("n") or 0)} calls{rug_s}'
                )
            lines.append("<blockquote>" + "\n".join(bq) + "</blockquote>")
        else:
            lines.append("<blockquote><i>Not enough closed trades for ranking yet.</i></blockquote>")

        muted = (multi_d.get("auto_muted") or [])[:3] if multi_d else (digest.get("auto_muted") or [])[:3]
        if muted:
            m_str = ", ".join(f'@{html.escape(str(t.get("handle") or ""))}' for t in muted)
            lines.append(f"{_ui_emoji('mute')} <b>Auto-Mute EVM:</b> {m_str}")

        sol_d = digest.get("solana") if isinstance(digest.get("solana"), dict) else None
        sol_snipers = (sol_d.get("top_snipers") or [])[:3] if sol_d else []
        sol_muted = (sol_d.get("auto_muted") or [])[:2] if sol_d else []
        if sol_snipers:
            lines.append("")
            lines.append("<b>🟢 Solana:</b>")
            for i, t in enumerate(sol_snipers, 1):
                h = str(t.get("handle") or "")
                h_lbl = (h[:12] + "…") if len(h) > 13 else h
                p_url = html.escape(_fomo_profile_url(h), quote=True)
                rugs_t = int(t.get("rugs") or 0)
                rug_s = f" ({rugs_t}r)" if rugs_t else ""
                lines.append(
                    f'{i}. <a href="{p_url}"><b>@{html.escape(h_lbl)}</b></a> · '
                    f'<code>×{float(t.get("avg_mult") or 0.0):.1f}</code> · '
                    f'{int(t.get("n") or 0)} calls{rug_s}'
                )
        if sol_muted:
            sm_str = ", ".join(f'@{html.escape(str(t.get("handle") or ""))}' for t in sol_muted)
            lines.append(f"{_ui_emoji('mute')} <b>Auto-Mute SOL:</b> {sm_str}")
        return _trim_caption_html("\n".join(lines), limit=1000)

    # tab == "coins" (default) — unified report across ALL chains
    bq_lines = [
        f"<b>All Chains 24h:</b> <code>{total} calls</code> · <b>Win/Rug:</b> <code>{green}/{rugs}</code>",
        f"<b>Avg Peak:</b> <code>×{avg_peak:.1f}</code>" if total else "<b>Avg Peak:</b> <code>—</code>",
    ]
    lines = [
        f"{_ui_emoji('combo')} <b>HEX // 00 REPORT · {date_str}</b>",
        "",
        "<blockquote>" + "\n".join(bq_lines) + "</blockquote>",
    ]
    runners = (digest.get("top_runners") or [])[:6]
    if runners:
        for i, item in enumerate(runners, 1):
            sym = html.escape(str(item.get("symbol") or "TOKEN")[:12])
            ch = str(item.get("chain_id") or "elysium").lower()
            ch_lbl = _short_ch(ch)
            addr = str(item.get("raw_address") or item.get("token_address") or "")
            pm = float(item.get("peak_mult") or 0.0)
            em = float(item.get("entry_mcap") or 0.0)
            pk = float(item.get("peak_mcap") or 0.0)
            lm = float(item.get("last_mcap") or 0.0)
            is_rug = bool(item.get("is_rug"))
            end_mc = lm if (is_rug and lm > 0) else pk
            rug_tag = " ⚠️rug" if is_rug else ""
            dex_ch = {"eth": "ethereum", "sol": "solana", "bnb": "bsc"}.get(ch, ch)
            f_url = html.escape(_fomo_token_url(dex_ch, addr), quote=True)
            d_url = html.escape(f"https://dexscreener.com/{dex_ch}/{addr}", quote=True)
            lines.append(
                f'{i}. <a href="{f_url}"><b>${sym}</b></a> <i>{ch_lbl}</i> <code>×{pm:.1f}</code> '
                f'({format_usd(em)}→{format_usd(end_mc)}){rug_tag} · <a href="{d_url}">Dex</a>'
            )
    else:
        lines.append("<i>No signals in the last 24h.</i>")

    # Compact per-branch breakdown
    multi_d = digest.get("multichain") if isinstance(digest.get("multichain"), dict) else None
    sol_d = digest.get("solana") if isinstance(digest.get("solana"), dict) else None
    breakdown_lines: list[str] = []
    if multi_d and int(multi_d.get("total_tokens") or 0) > 0:
        breakdown_lines.append(
            f"🌐 <b>EVM:</b> <code>{int(multi_d.get('total_tokens') or 0)} calls</code> · "
            f"<code>{int(multi_d.get('green_count') or 0)}/{int(multi_d.get('rugs') or 0)}</code> · "
            f"peak <code>×{float(multi_d.get('avg_peak_mult') or 0.0):.1f}</code>"
        )
    if sol_d and int(sol_d.get("total_tokens") or 0) > 0:
        breakdown_lines.append(
            f"🟢 <b>SOL:</b> <code>{int(sol_d.get('total_tokens') or 0)} calls</code> · "
            f"<code>{int(sol_d.get('green_count') or 0)}/{int(sol_d.get('rugs') or 0)}</code> · "
            f"peak <code>×{float(sol_d.get('avg_peak_mult') or 0.0):.1f}</code>"
        )
    if breakdown_lines:
        lines.append("")
        lines.extend(breakdown_lines)

    # Compact Polymarket 7d W/L outcome summary
    pm_sum = digest.get("pm_summary") if isinstance(digest.get("pm_summary"), dict) else None
    if pm_sum:
        pm_w = int(pm_sum.get("wins") or 0)
        pm_l = int(pm_sum.get("losses") or 0)
        pm_o = int(pm_sum.get("open") or 0)
        pm_avg = float(pm_sum.get("avg_roi") or 0.0)
        if (pm_w + pm_l) > 0:
            pm_wr = int(round(100.0 * pm_w / (pm_w + pm_l)))
            lines.append(
                f"🎯 <b>Polymarket 7d:</b> <code>{pm_w}W / {pm_l}L</code> ({pm_wr}% WR · avg <code>{pm_avg:+.0f}%</code>) · <code>{pm_o}</code> open"
            )
        elif pm_o > 0:
            lines.append(f"🎯 <b>Polymarket:</b> <code>{pm_o}</code> active tracked bets")

    # Sunday 7d self-learning summary
    learn = digest.get("learning_7d") if isinstance(digest.get("learning_7d"), dict) else None
    if learn and int(learn.get("alerted_total") or 0) >= 3:
        al_tot = int(learn.get("alerted_total") or 0)
        al_2x = int(learn.get("alerted_2x") or 0)
        al_wr = int(round(100.0 * al_2x / max(al_tot, 1)))
        b_bk = str(learn.get("best_bucket") or "")
        b_wr = int(learn.get("best_bucket_wr") or 0)
        r_devs = int(learn.get("rugger_devs_count") or 0)
        bits: list[str] = [f"calls <code>{al_tot}</code>", f"2x+ <b>{al_2x} ({al_wr}%)</b>"]
        if b_bk:
            bits.append(f"best MC <code>{html.escape(b_bk)}</code> ({b_wr}%)")
        if r_devs > 0:
            bits.append(f"ruggers <code>{r_devs}</code>")
        lines.append("")
        lines.append(f"{_ui_emoji('brain')} <b>7d Learning:</b> " + " · ".join(bits))

    cal = digest.get("score_calibration") if isinstance(digest.get("score_calibration"), dict) else None
    if cal:
        hi_n = int(cal.get("hi_n") or 0)
        hi_w2 = int(cal.get("hi_w2") or 0)
        lo_n = int(cal.get("lo_n") or 0)
        lo_w2 = int(cal.get("lo_w2") or 0)
        if hi_n >= 3 and lo_n >= 3:
            hi_wr = int(round(100.0 * hi_w2 / hi_n))
            lo_wr = int(round(100.0 * lo_w2 / lo_n))
            lines.append(
                f"<i>Score 78+: {hi_wr}% 2x ({hi_w2}/{hi_n}) · &lt;78: {lo_wr}% ({lo_w2}/{lo_n})</i>"
            )
    return _trim_caption_html("\n".join(lines), limit=1000)
