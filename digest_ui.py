from __future__ import annotations

from datetime import datetime, timezone
import html
from typing import Any, Callable

from alpha_hunter import AlphaHunter
from formatting_ui import _trim_caption_html, format_gmgn_token_url, format_usd

_EMOJI_FN: Callable[[str], str] | None = None
_FOMO_TOKEN_URL_FN: Callable[[str, str], str] | None = None
_FOMO_PROFILE_URL_FN: Callable[[str], str] | None = None
_WALLET_LOOKUP_FN: Callable[[str, str], tuple[str, str]] | None = None


def bind_digest_ui_providers(
    emoji_fn: Callable[[str], str],
    fomo_token_url_fn: Callable[[str, str], str],
    fomo_profile_url_fn: Callable[[str], str],
    wallet_lookup_fn: Callable[[str, str], tuple[str, str]] | None = None,
) -> None:
    global _EMOJI_FN, _FOMO_TOKEN_URL_FN, _FOMO_PROFILE_URL_FN, _WALLET_LOOKUP_FN
    _EMOJI_FN = emoji_fn
    _FOMO_TOKEN_URL_FN = fomo_token_url_fn
    _FOMO_PROFILE_URL_FN = fomo_profile_url_fn
    _WALLET_LOOKUP_FN = wallet_lookup_fn


def _ui_emoji(slot: str) -> str:
    if _EMOJI_FN is not None:
        return _EMOJI_FN(slot)
    return {"vip": "👑", "mute": "🔇", "combo": "🔥", "brain": "⚙️"}.get(slot, "🔥")


def _fomo_token_url(chain_id: str, address: str) -> str:
    return format_gmgn_token_url(chain_id, address)


def _fomo_profile_url(handle: str) -> str:
    # Item #1: Zero fabricated fomo.family or guessed x.com links
    _ = handle
    return ""


def _trader_label_html(handle: str, wallet: str = "", chain: str = "", *, bold: bool = True) -> str:
    h_clean = str(handle or "").strip().lstrip("@")
    h_lbl = (h_clean[:14] + "…") if len(h_clean) > 15 else h_clean
    w = str(wallet or "").strip()
    ch = str(chain or "").strip().lower()
    if not w and _WALLET_LOOKUP_FN is not None and h_clean:
        try:
            rw, rch = _WALLET_LOOKUP_FN(h_clean, ch)
            if rw:
                w, ch = str(rw).strip(), str(rch or ch).strip().lower()
        except Exception:
            pass
    if w:
        slug = {"sol": "sol", "solana": "sol", "base": "base", "bsc": "bsc", "bnb": "bsc", "eth": "eth", "ethereum": "eth", "xlayer": "xlayer", "x-layer": "xlayer", "ink": "ink"}.get(ch, "")
        if slug and ((slug == "sol" and not w.startswith("0x") and len(w) >= 32) or (slug != "sol" and w.lower().startswith("0x") and len(w) == 42)):
            inner = f"<b>@{html.escape(h_lbl)}</b>" if bold else f"@{html.escape(h_lbl)}"
            return f'<a href="{html.escape(f"https://gmgn.ai/{slug}/address/{w}", quote=True)}">{inner}</a>'
    # Never emit bare '@handle' without <a> — Telegram auto-links it to non-existent t.me/handle!
    return f"<b>{html.escape(h_lbl)}</b>" if bold else html.escape(h_lbl)


def format_digest_tab_caption(
    tab: str,
    digest: dict[str, Any],
    alpha_hunter: AlphaHunter | None = None,
) -> str:
    """Clean X-style HTML caption across active chains (SOL · BASE · BSC · ETH · XLAYER · INK — zero Elysium, zero FOMO links)."""
    _ = alpha_hunter
    date_str = html.escape(str(digest.get("date_str") or datetime.now(timezone.utc).strftime("%d.%m.%Y")))
    total = int(digest.get("total_tokens") or 0)
    green = int(digest.get("green_count") or 0)
    rugs = int(digest.get("rugs") or 0)
    avg_peak = float(digest.get("avg_peak_mult") or 0.0)

    def _short_ch(ch_raw: str) -> str:
        c = str(ch_raw or "solana").lower()
        return {"ethereum": "ETH", "eth": "ETH", "bsc": "BSC", "bnb": "BSC", "base": "BASE", "xlayer": "XLAYER", "x-layer": "XLAYER", "ink": "INK", "solana": "SOL", "sol": "SOL"}.get(c, c.upper()[:4])

    if tab == "traders":
        lines = [
            f"<b>HEX // ORACLE · TRADERS</b> · <code>{date_str}</code>",
            "",
        ]
        multi_d = digest.get("multichain") if isinstance(digest.get("multichain"), dict) else None
        evm_snipers = (multi_d.get("top_snipers") or [])[:5] if multi_d else (digest.get("top_snipers") or [])[:5]
        if evm_snipers:
            bq: list[str] = ["<b>EVM (Base · BSC · ETH · XL · Ink)</b>"]
            for i, t in enumerate(evm_snipers, 1):
                h = str(t.get("handle") or "")
                rugs_t = int(t.get("rugs") or 0)
                n_t = int(t.get("n") or 0)
                rug_s = f" · {rugs_t}r" if rugs_t else ""
                wr_v = t.get("wr_2x")
                if wr_v is None and n_t > 0 and t.get("wins_2x") is not None:
                    wr_v = float(t.get("wins_2x") or 0) / float(n_t) * 100.0
                wr_s = f"<code>{int(round(float(wr_v)))}% 2x</code> · " if wr_v is not None else ""
                bq.append(
                    f"{i}. {_trader_label_html(h, str(t.get('wallet') or ''), str(t.get('chain_id') or 'base'))} · "
                    f"{wr_s}<code>×{float(t.get('avg_mult') or 0.0):.1f}</code> · "
                    f"{n_t}c{rug_s}"
                )
            lines.append("<blockquote>" + "\n".join(bq) + "</blockquote>")
        else:
            lines.append("<blockquote><i>Building sample for EVM ranking.</i></blockquote>")

        muted = [
            t for t in ((multi_d.get("auto_muted") or []) if multi_d else (digest.get("auto_muted") or []))
            if not str(t.get("handle") or "").strip().lower().startswith(("_", "0x"))
        ][:3]
        if muted:
            m_str = ", ".join(
                _trader_label_html(str(t.get("handle") or ""), str(t.get("wallet") or ""), str(t.get("chain_id") or "base"), bold=False)
                for t in muted
            )
            lines.append(f"<b>Fade EVM:</b> {m_str}")

        sol_d = digest.get("solana") if isinstance(digest.get("solana"), dict) else None
        sol_snipers = (sol_d.get("top_snipers") or [])[:5] if sol_d else []
        sol_muted = [
            t for t in ((sol_d.get("auto_muted") or []) if sol_d else [])
            if not str(t.get("handle") or "").strip().lower().startswith(("_", "0x"))
        ][:3]
        if sol_snipers:
            lines.append("")
            sbq: list[str] = ["<b>SOLANA</b>"]
            for i, t in enumerate(sol_snipers, 1):
                h = str(t.get("handle") or "")
                rugs_t = int(t.get("rugs") or 0)
                n_t = int(t.get("n") or 0)
                rug_s = f" · {rugs_t}r" if rugs_t else ""
                wr_v = t.get("wr_2x")
                if wr_v is None and n_t > 0 and t.get("wins_2x") is not None:
                    wr_v = float(t.get("wins_2x") or 0) / float(n_t) * 100.0
                wr_s = f"<code>{int(round(float(wr_v)))}% 2x</code> · " if wr_v is not None else ""
                sbq.append(
                    f"{i}. {_trader_label_html(h, str(t.get('wallet') or ''), 'solana')} · "
                    f"{wr_s}<code>×{float(t.get('avg_mult') or 0.0):.1f}</code> · "
                    f"{n_t}c{rug_s}"
                )
            lines.append("<blockquote>" + "\n".join(sbq) + "</blockquote>")
        if sol_muted:
            sm_str = ", ".join(
                _trader_label_html(str(t.get("handle") or ""), str(t.get("wallet") or ""), "solana", bold=False)
                for t in sol_muted
            )
            lines.append(f"<b>Fade SOL:</b> {sm_str}")
        return _trim_caption_html("\n".join(lines), limit=1000)

    if tab == "macro":
        macro_s = digest.get("macro_snap") if isinstance(digest.get("macro_snap"), dict) else {}
        pm_sum = digest.get("pm_summary") if isinstance(digest.get("pm_summary"), dict) else {}
        lines = [
            f"<b>HEX // ORACLE · MACRO &amp; PM</b> · <code>{date_str}</code>",
            "",
        ]
        live_m = macro_s.get("live_macro") if isinstance(macro_s.get("live_macro"), dict) else {}
        lm_lines: list[str] = []
        majors = live_m.get("majors") if isinstance(live_m.get("majors"), dict) else {}
        for coin in ("BTC", "ETH", "SOL"):
            md = majors.get(coin)
            if not isinstance(md, dict) or float(md.get("mark_px") or 0.0) <= 0.0:
                continue
            px = float(md["mark_px"])
            px_s = f"${px:,.0f}" if px >= 1000 else f"${px:,.2f}"
            chg = float(md.get("chg_24h") or 0.0)
            oi_v = float(md.get("oi_usd") or 0.0)
            oi_bit = f" · OI <code>{format_usd(oi_v)}</code>" if oi_v > 0 else ""
            lm_lines.append(f"<b>{coin}</b> <code>{px_s}</code> (<code>{chg:+.1f}%</code>){oi_bit}")
        meta_bits: list[str] = []
        if float(live_m.get("btc_d") or 0.0) > 0:
            meta_bits.append(f"BTC.D <code>{float(live_m['btc_d']):.1f}%</code>")
        if float(live_m.get("eth_d") or 0.0) > 0:
            meta_bits.append(f"ETH.D <code>{float(live_m['eth_d']):.1f}%</code>")
        if live_m.get("fng_value") is not None:
            meta_bits.append(f"F&amp;G <code>{int(live_m['fng_value'])} {html.escape(str(live_m.get('fng_label') or ''))}</code>")
        if meta_bits:
            lm_lines.append(" · ".join(meta_bits))
        if lm_lines:
            lines.append("<blockquote><b>MARKET</b>\n" + "\n".join(lm_lines) + "</blockquote>")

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
            hl_lines.append(f"<b>{coin}:</b> <code>{dom_s}</code> · <code>{format_usd(tot)}</code>")
        carries = macro_s.get("top_carries") if isinstance(macro_s.get("top_carries"), list) else []
        if not carries and isinstance(macro_s.get("top_carry"), dict):
            carries = [macro_s["top_carry"]]
        for c in carries[:3]:
            if isinstance(c, dict) and float(c.get("spread_apr") or 0.0) >= 15.0:
                hl_lines.append(
                    f"Carry <b>${html.escape(str(c.get('coin') or ''))}</b> "
                    f"<code>{float(c.get('spread_apr') or 0.0):.0f}% APR</code> "
                    f"({html.escape(str(c.get('short_v') or ''))}/{html.escape(str(c.get('long_v') or ''))})"
                )
        if hl_lines:
            hl_sum = digest.get("hl_summary") if isinstance(digest.get("hl_summary"), dict) else None
            if hl_sum:
                hw = int(hl_sum.get("wins") or 0)
                hl_l = int(hl_sum.get("losses") or 0)
                ho = int(hl_sum.get("open") or 0)
                if (hw + hl_l) > 0:
                    hwr = int(round(100.0 * hw / (hw + hl_l)))
                    hl_lines.append(f"7d: <code>{hw}W/{hl_l}L</code> ({hwr}%) · {ho} live")
            lines.append("<blockquote><b>HYPERLIQUID WHALES</b>\n" + "\n".join(hl_lines) + "</blockquote>")

        pm_w = int(pm_sum.get("wins") or 0)
        pm_l = int(pm_sum.get("losses") or 0)
        pm_o = int(pm_sum.get("open") or 0)
        pm_avg = float(pm_sum.get("avg_roi") or 0.0)
        pm_lines: list[str] = []
        if (pm_w + pm_l) > 0:
            pm_wr = int(round(100.0 * pm_w / (pm_w + pm_l)))
            pm_lines.append(f"7d: <code>{pm_w}W/{pm_l}L</code> ({pm_wr}% WR · avg <code>{pm_avg:+.0f}%</code>)")
        pm_lines.append(f"Open: <code>{pm_o}</code> bets")
        open_bets = macro_s.get("pm_open_bets") if isinstance(macro_s.get("pm_open_bets"), list) else []
        for b in open_bets[:3]:
            if not isinstance(b, dict):
                continue
            bt = html.escape(str(b.get("title") or "")[:36])
            bo = html.escape(str(b.get("outcome") or "YES").upper()[:6])
            be = int(round(float(b.get("entry_px") or 0.5) * 100.0))
            pm_lines.append(f"• {bt} · <code>{bo} {be}¢</code>")
        lines.append("<blockquote><b>POLYMARKET</b>\n" + "\n".join(pm_lines) + "</blockquote>")
        return _trim_caption_html("\n".join(lines), limit=1000)

    # tab == "coins" (default) — ALL top calls for 24h (up to caption budget)
    bq_lines = [
        f"<b>24h Calls:</b> <code>{total}</code> · <b>Win/Rug:</b> <code>{green}/{rugs}</code> · <b>Avg Peak:</b> <code>×{avg_peak:.1f}</code>"
        if total
        else "<b>24h Calls:</b> <code>0</code>"
    ]
    lines = [
        f"<b>HEX // ORACLE · REPORT</b> · <code>{date_str}</code>",
        "<blockquote>" + "\n".join(bq_lines) + "</blockquote>",
    ]
    runners = [
        item
        for item in (digest.get("top_runners") or [])
        if str(item.get("chain_id") or item.get("chain") or "").lower() not in ("elysium", "ely", "")
    ][:15]
    if runners:
        for i, item in enumerate(runners, 1):
            sym = html.escape(str(item.get("symbol") or "TOKEN")[:12])
            ch = str(item.get("chain_id") or "solana").lower()
            ch_lbl = _short_ch(ch)
            addr = str(item.get("raw_address") or item.get("token_address") or "")
            pm = float(item.get("peak_mult") or 0.0)
            em = float(item.get("entry_mcap") or 0.0)
            pk = float(item.get("peak_mcap") or 0.0)
            lm = float(item.get("last_mcap") or 0.0)
            is_rug = bool(item.get("is_rug"))
            end_mc = lm if (is_rug and lm > 0) else pk
            rug_tag = " rug" if is_rug else ""
            g_url = html.escape(format_gmgn_token_url(ch, addr), quote=True)
            lines.append(
                f'{i}. <a href="{g_url}"><b>${sym}</b></a> <code>{ch_lbl}</code> <b>×{pm:.1f}</b> '
                f'<code>{format_usd(em)}→{format_usd(end_mc)}</code>{rug_tag}'
            )
    else:
        lines.append("<i>No signals in the last 24h.</i>")

    multi_d = digest.get("multichain") if isinstance(digest.get("multichain"), dict) else None
    sol_d = digest.get("solana") if isinstance(digest.get("solana"), dict) else None
    bits_br: list[str] = []
    if sol_d and int(sol_d.get("total_tokens") or 0) > 0:
        bits_br.append(f"SOL <code>{int(sol_d['total_tokens'])}</code> ({int(sol_d.get('green_count') or 0)}/{int(sol_d.get('rugs') or 0)})")
    if multi_d and int(multi_d.get("total_tokens") or 0) > 0:
        bits_br.append(f"EVM <code>{int(multi_d['total_tokens'])}</code> ({int(multi_d.get('green_count') or 0)}/{int(multi_d.get('rugs') or 0)})")
    if bits_br:
        lines.append(" · ".join(bits_br))
    return _trim_caption_html("\n".join(lines), limit=1000)
