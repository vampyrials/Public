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
            bq: list[str] = ["<b>🌐 EVM (Base · BSC · ETH):</b>"]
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

    if tab == "macro":
        macro_s = digest.get("macro_snap") if isinstance(digest.get("macro_snap"), dict) else {}
        pm_sum = digest.get("pm_summary") if isinstance(digest.get("pm_summary"), dict) else {}
        lines = [
            f"🌐 <b>REPORT · MACRO &amp; POLYMARKET ({date_str})</b>",
            "",
        ]
        # 1. Hyperliquid Top-25 Whales
        hl_bias = macro_s.get("hl_coin_bias") if isinstance(macro_s.get("hl_coin_bias"), dict) else {}
        hl_lines: list[str] = []
        for coin in ("BTC", "ETH", "SOL"):
            rec = hl_bias.get(coin)
            if not isinstance(rec, dict):
                continue
            lu = float(rec.get("long_usd") or 0.0)
            su = float(rec.get("short_usd") or 0.0)
            tot = lu + su
            if tot <= 0.0:
                continue
            dom_s = f"{int(round(lu / tot * 100))}% L" if lu >= su else f"{int(round(su / tot * 100))}% S"
            hl_lines.append(f"• <b>{coin}:</b> <code>{dom_s}</code> · <code>{format_usd(tot)}</code>")
        mags = macro_s.get("hl_liq_magnets") if isinstance(macro_s.get("hl_liq_magnets"), list) else []
        if mags and isinstance(mags[0], dict):
            m0 = mags[0]
            px_s = f"${float(m0.get('liq_px') or 0.0):,.0f}" if float(m0.get("liq_px") or 0.0) >= 100 else f"${float(m0.get('liq_px') or 0.0):.2f}"
            hl_lines.append(
                f"🧲 <b>Magnet:</b> {html.escape(str(m0.get('coin') or ''))} {format_usd(float(m0.get('notional') or 0.0))} "
                f"{str(m0.get('side') or '').lower()}s @ <code>{px_s}</code>"
            )
        carry = macro_s.get("top_carry") if isinstance(macro_s.get("top_carry"), dict) else None
        if carry and float(carry.get("spread_apr") or 0.0) >= 20.0:
            hl_lines.append(
                f"⚡ <b>Carry:</b> ${html.escape(str(carry.get('coin') or ''))} "
                f"<code>{float(carry.get('spread_apr') or 0.0):.0f}% APR</code> "
                f"({html.escape(str(carry.get('short_v') or ''))}/{html.escape(str(carry.get('long_v') or ''))})"
            )
        if hl_lines:
            hl_sum = digest.get("hl_summary") if isinstance(digest.get("hl_summary"), dict) else None
            if hl_sum:
                hw = int(hl_sum.get("wins") or 0)
                hl_l = int(hl_sum.get("losses") or 0)
                ho = int(hl_sum.get("open") or 0)
                hnet = float(hl_sum.get("net_pnl_usd") or 0.0)
                if (hw + hl_l) > 0:
                    hwr = int(round(100.0 * hw / (hw + hl_l)))
                    ns = "+" if hnet >= 0 else "-"
                    hl_lines.append(
                        f"<b>7d Record:</b> <code>{hw}W / {hl_l}L</code> ({hwr}% WR · {ns}{format_usd(abs(hnet))}) · <code>{ho}</code> live"
                    )
                elif ho > 0:
                    hl_lines.append(f"<b>Live Tracked:</b> <code>{ho}</code> whale trades")
            lines.append("<blockquote><b>Hyperliquid Top-40 Whales</b>\n" + "\n".join(hl_lines) + "</blockquote>")
        else:
            lines.append("<blockquote><b>Hyperliquid:</b> <i>No snapshot cached yet.</i></blockquote>")

        # 2. Polymarket 7d Tracker
        pm_w = int(pm_sum.get("wins") or 0)
        pm_l = int(pm_sum.get("losses") or 0)
        pm_o = int(pm_sum.get("open") or 0)
        pm_avg = float(pm_sum.get("avg_roi") or 0.0)
        pm_lines: list[str] = []
        if (pm_w + pm_l) > 0:
            pm_wr = int(round(100.0 * pm_w / (pm_w + pm_l)))
            pm_lines.append(f"<b>7d Record:</b> <code>{pm_w}W / {pm_l}L</code> ({pm_wr}% WR · avg <code>{pm_avg:+.0f}%</code>)")
        pm_lines.append(f"<b>Open Tracked:</b> <code>{pm_o}</code> bets")
        open_bets = macro_s.get("pm_open_bets") if isinstance(macro_s.get("pm_open_bets"), list) else []
        for b in open_bets[:3]:
            if not isinstance(b, dict):
                continue
            bt = html.escape(str(b.get("title") or "")[:36])
            bo = html.escape(str(b.get("outcome") or "YES").upper()[:6])
            be = int(round(float(b.get("entry_px") or 0.5) * 100.0))
            pm_lines.append(f"• {bt} · <code>{bo} {be}¢</code>")
        lines.append("")
        lines.append("<blockquote><b>🎯 Polymarket</b>\n" + "\n".join(pm_lines) + "</blockquote>")

        # 3. Brutal Edge Advisor (D1 7d)
        learn = digest.get("learning_7d") if isinstance(digest.get("learning_7d"), dict) else None
        if learn and isinstance(learn.get("buckets"), dict):
            scored_b = []
            for bk, bval in learn["buckets"].items():
                if not isinstance(bval, dict):
                    continue
                bn = int(bval.get("n") or 0)
                bw = int(bval.get("w2") or 0)
                if bn >= 5:
                    scored_b.append((bw / bn, bn, bw, str(bk)))
            if scored_b:
                scored_b.sort(reverse=True)
                best = scored_b[0]
                worst = scored_b[-1]
                edge_msg = f"Best MC <b>{html.escape(best[3])}</b> ({int(round(best[0]*100))}% 2x, {best[2]}/{best[1]})"
                if worst[3] != best[3]:
                    edge_msg += f" · Avoid <b>{html.escape(worst[3])}</b> ({int(round(worst[0]*100))}%)"
                lines.append("")
                lines.append(f"🧠 <b>7d Edge:</b> {edge_msg}")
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
    runners = [
        item
        for item in (digest.get("top_runners") or [])
        if str(item.get("chain_id") or item.get("chain") or "").lower() not in ("elysium", "ely", "")
    ][:6]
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
    hl_sum_c = digest.get("hl_summary") if isinstance(digest.get("hl_summary"), dict) else None
    if hl_sum_c:
        hw_c = int(hl_sum_c.get("wins") or 0)
        hl_c = int(hl_sum_c.get("losses") or 0)
        ho_c = int(hl_sum_c.get("open") or 0)
        hnet_c = float(hl_sum_c.get("net_pnl_usd") or 0.0)
        if (hw_c + hl_c) > 0:
            hwr_c = int(round(100.0 * hw_c / (hw_c + hl_c)))
            ns_c = "+" if hnet_c >= 0 else "-"
            lines.append(
                f"📈 <b>HL Whales 7d:</b> <code>{hw_c}W / {hl_c}L</code> ({hwr_c}% WR · {ns_c}{format_usd(abs(hnet_c))}) · <code>{ho_c}</code> live"
            )
        elif pm_o > 0:
            lines.append(f"🎯 <b>Polymarket:</b> <code>{pm_o}</code> active tracked bets")

    # Daily Brutal Edge Advisor (7d D1 learning summary)
    learn = digest.get("learning_7d") if isinstance(digest.get("learning_7d"), dict) else None
    if learn and int(learn.get("alerted_total") or 0) >= 3:
        al_tot = int(learn.get("alerted_total") or 0)
        al_2x = int(learn.get("alerted_2x") or 0)
        al_wr = int(round(100.0 * al_2x / max(al_tot, 1)))
        b_bk = str(learn.get("best_bucket") or "")
        b_wr = int(learn.get("best_bucket_wr") or 0)
        r_devs = int(learn.get("rugger_devs_count") or 0)
        bits: list[str] = [f"2x+ <b>{al_2x}/{al_tot} ({al_wr}%)</b>"]
        if b_bk:
            bits.append(f"best <code>{html.escape(b_bk)}</code> ({b_wr}%)")
        if r_devs > 0:
            bits.append(f"ruggers <code>{r_devs}</code>")
        lines.append("")
        lines.append(f"🧠 <b>7d Edge:</b> " + " · ".join(bits))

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
