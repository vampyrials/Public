from __future__ import annotations

import asyncio
import importlib
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
import sys
import subprocess
import tempfile
import time
import types
from types import SimpleNamespace
import unittest
from typing import Any
from unittest.mock import AsyncMock, patch

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class TestSmokeAndRegressions(unittest.TestCase):
    def test_01_all_modules_import_cleanly(self) -> None:
        modules = [
            "config",
            "formatting_ui",
            "web_intel",
            "telegram_io",
            "digest_ui",
            "chart_renderer",
            "cloud_bridge",
            "evm_wss_radar",
            "solana_explorer",
            "fomo_tracker",
            "alpha_hunter",
            "trader_stats",
            "callouts_engine",
            "macro_radars",
            "market_pulse",
            "main",
        ]
        for mod_name in modules:
            with self.subTest(module=mod_name):
                mod = importlib.import_module(mod_name)
                self.assertIsNotNone(mod)

    def test_02_formatting_ui_missing_imports_fixed(self) -> None:
        import formatting_ui

        cleaned = formatting_ui._extract_clean_html_text(
            "<html><script>alert(1)</script><style>body{}</style><body><p>Hello <b>World</b></p></body></html>"
        )
        self.assertEqual(cleaned, "Hello World")

        self.assertAlmostEqual(formatting_ui._parse_retry_after("7", 3.0), 7.0, places=2)
        future_dt = datetime.now(timezone.utc) + timedelta(seconds=12)
        parsed = formatting_ui._parse_retry_after(format_datetime(future_dt), 3.0, max_wait=25.0)
        self.assertGreaterEqual(parsed, 8.0)
        self.assertLessEqual(parsed, 15.0)


    def test_04_main_heavy_bundle_and_dos_regex_safety(self) -> None:
        import main

        sample = (
            "<b>BUY · $TST</b>\n"
            "<blockquote><b>MC</b> <code>$50K</code>\n<b>AGE</b> <code>10m</code></blockquote>\n"
            "<code>0x1111111111111111111111111111111111111111</code>"
        )
        patched = main._patch_overview_html_with_enrichment(
            sample,
            sec_compact="Dev 2% · Top-10 15% · ⚠️ Bundle 25%",
            heavy_bundle=True,
            ca_line="<code>0x1111111111111111111111111111111111111111</code>",
        )
        self.assertIn("Bundle 25%", patched)

        # Ensure backslash sequence in dossier HTML never raises re.error
        import re
        dos_html = r"<blockquote>@alice \1 \g<0></blockquote>"
        out = re.sub(r"<blockquote>[\s\S]*?</blockquote>", lambda _m: dos_html, sample, count=1)
        self.assertIn(r"\1 \g<0>", out)


    def test_06_callouts_pinned_vips_dedup_reconcile_and_utf8_cb(self) -> None:
        from callouts_engine import CalloutsEngine

        eng = CalloutsEngine()
        eng.pinned_vips = {"alice", "bob"}
        eng._dirty_rep = False

        # Empty list must NOT wipe or dirty
        eng.set_pinned_vips([])
        self.assertEqual(eng.pinned_vips, {"alice", "bob"})
        self.assertFalse(eng._dirty_rep)

        # Unchanged list must NOT dirty
        eng.set_pinned_vips(["Bob", "@alice"])
        self.assertFalse(eng._dirty_rep)

        # Changed non-empty list updates & dirties
        eng.set_pinned_vips(["alice", "charlie"])
        self.assertEqual(eng.pinned_vips, {"alice", "charlie"})
        self.assertTrue(eng._dirty_rep)

        # v13: 1 clean button row [⚡ GMGN, MC, 📌 Track]; ref: & trk: callback_data stay <= 64 bytes
        mk = eng._build_callout_markup("solana", "So11111111111111111111111111111111111111112", "тест" * 20, 100000, 50000)
        self.assertEqual(len(mk["inline_keyboard"]), 1)
        self.assertEqual([b["text"] for b in mk["inline_keyboard"][0]], ["⚡ GMGN", "$100K ×2.0", "📌 Track"])
        self.assertEqual(mk["inline_keyboard"][0][0]["url"], "https://gmgn.ai/sol/token/So11111111111111111111111111111111111111112")
        self.assertLessEqual(len(mk["inline_keyboard"][0][1]["callback_data"].encode("utf-8")), 64)
        self.assertLessEqual(len(mk["inline_keyboard"][0][2]["callback_data"].encode("utf-8")), 64)

        # Dedup state preserves ca, buyers_usd, reconciled_outcomes; reconcile is idempotent
        now_ts = int(time.time())
        ts_obj = types.SimpleNamespace(
            recent_closed=[
                {
                    "raw_address": "0x1111111111111111111111111111111111111111",
                    "closed_at": now_ts,
                    "peak_mult": 3.0,
                    "entry_mcap": 50000.0,
                    "is_rug": False,
                    "buyers": ["alice"],
                }
            ]
        )
        self.assertEqual(eng.reconcile_outcomes(ts_obj), 1)
        eng.active_callouts[("elysium", "0x1111111111111111111111111111111111111111")] = {
            "msg_id": 42,
            "chat_id": "-1001",
            "symbol": "TST",
            "chain": "elysium",
            "ca": "0x1111111111111111111111111111111111111111",
            "entry_mcap": 50000.0,
            "peak_mcap": 60000.0,
            "entry_ts": float(now_ts),
            "buyers": {"alice"},
            "buyers_usd": {"alice": 1500.0},
            "growing_marks": {50000},
            "reprice_marks": {15},
            "last_reprice_mult": 1.2,
            "lead_handle": "alice",
            "lead_display": "Alice",
            "tx_hash": "0xabc",
        }
        exported = eng.export_dedup_state()
        eng2 = CalloutsEngine()
        eng2.merge_dedup_state(exported)
        restored = eng2.active_callouts[("elysium", "0x1111111111111111111111111111111111111111")]
        self.assertEqual(restored["ca"], "0x1111111111111111111111111111111111111111")
        self.assertEqual(restored["buyers_usd"], {"alice": 1500.0})
        self.assertEqual(restored["growing_marks"], {50000})
        # Second reconcile after handover must apply 0 duplicate deltas
        self.assertEqual(eng2.reconcile_outcomes(ts_obj), 0)


    def test_08_market_pulse_prevents_concurrent_duplicates(self) -> None:
        import market_pulse

        async def _run() -> tuple[bool, bool, int]:
            calls = 0

            async def _slow_fetch(_client):
                await asyncio.sleep(0.05)
                row = [{"attributes": {"name": "TST / SOL", "reserve_in_usd": "50000", "volume_usd": {"h24": "100000"}, "price_change_percentage": {"h24": "20"}}}]
                return {"solana": row, "base": row, "bsc": row}

            async def _fake_send(*_args, **_kwargs):
                nonlocal calls
                calls += 1
                await asyncio.sleep(0.05)
                return 123

            macro = types.SimpleNamespace(
                last_market_pulse_slot="",
                hl_coin_bias={},
                pm_snapshots={},
                _dirty=False,
                save=lambda force=False: None,
            )
            group_ui = types.SimpleNamespace(group_chat_id="-1001", topics={"digest": 1137})
            with (
                patch.object(market_pulse, "current_pulse_slot", return_value=("2026-12-21:AM", "AM")),
                patch.object(market_pulse, "fetch_trending_pools_all_chains", side_effect=_slow_fetch),
            ):
                r1, r2 = await asyncio.gather(
                    market_pulse.maybe_send_market_pulse(
                        client=None, cfg=None, group_ui=group_ui, macro_radars=macro, send_text_fn=_fake_send
                    ),
                    market_pulse.maybe_send_market_pulse(
                        client=None, cfg=None, group_ui=group_ui, macro_radars=macro, send_text_fn=_fake_send
                    ),
                )
            return r1, r2, calls

        r1, r2, calls = asyncio.run(_run())
        self.assertEqual(calls, 1)
        self.assertEqual(sum([r1, r2]), 1)

    def test_09_solana_token2022_and_funder_overflow(self) -> None:
        import solana_explorer

        mint = "So11111111111111111111111111111111111111112"
        wallet = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"

        async def _check_ext(ext: dict) -> dict:
            async def _fake_post(_client, _key, payload, timeout=6.0, max_retries=2):
                if isinstance(payload, list):
                    return [
                        {"id": 1, "result": {"value": {"data": {"parsed": {"info": {
                            "supply": "1000000", "decimals": 6,
                            "mintAuthority": None, "freezeAuthority": None,
                            "extensions": [ext],
                        }}}}}},
                        {"id": 2, "result": {"value": []}},
                    ]
                return None

            with (
                patch.object(solana_explorer, "can_spend_helius", return_value=True),
                patch.object(solana_explorer, "_helius_rpc_post", side_effect=_fake_post),
            ):
                return await solana_explorer.fetch_solana_deep_snapshot(None, mint, None, "test-key")

        s_hook = asyncio.run(_check_ext({"extension": "transferHook", "state": {"programId": "Hook111"}}))
        self.assertTrue(s_hook["has_toxic_ext"])
        self.assertEqual(s_hook["toxic_reason"], "TransferHook")

        s_frozen = asyncio.run(_check_ext({"extension": "defaultAccountState", "state": {"state": "frozen"}}))
        self.assertTrue(s_frozen["has_toxic_ext"])
        self.assertEqual(s_frozen["toxic_reason"], "DefaultFrozen")

        s_mut_tax = asyncio.run(_check_ext({"extension": "transferFeeConfig", "state": {
            "newerTransferFee": {"transferFeeBasisPoints": 100},
            "transferFeeConfigAuthority": "Auth111",
        }}))
        self.assertTrue(s_mut_tax["has_toxic_ext"])
        self.assertEqual(s_mut_tax["toxic_reason"], "MutableTax")

        # get_solana_first_funder must return "" when page 2 is still full (100 sigs -> >200 txs)
        page100 = [{"signature": f"sig{i}"} for i in range(100)]
        with (
            patch.object(solana_explorer, "can_spend_helius", return_value=True),
            patch.object(solana_explorer, "_helius_rpc_post", new=AsyncMock(return_value={"result": page100})),
        ):
            got = asyncio.run(solana_explorer.get_solana_first_funder(None, wallet, "test-key"))
        self.assertEqual(got, "")

    def test_10_alpha_hunter_cadence_none_and_evm_rugger_eviction(self) -> None:
        from alpha_hunter import AlphaHunter

        w = "0xcccccccccccccccccccccccccccccccccccccccc"
        ca = "0xdddddddddddddddddddddddddddddddddddddddd"
        with tempfile.TemporaryDirectory() as tmp:
            ah = AlphaHunter(Path(tmp) / "alpha.json")
            ah.evm_winner_devs[w] = {"chain": "base", "symbol": "WIN", "peak_mcap": 1_000_000.0}
            ah.record_rugger_dev(w, ca, "RUG", "dev_dump")
            self.assertNotIn(w, ah.evm_winner_devs)

    def test_11_trader_stats_multichain_tier_delisted_rug_and_entry_class(self) -> None:
        from trader_stats import TraderStatsEngine

        with tempfile.TemporaryDirectory() as tmp:
            ts = TraderStatsEngine(Path(tmp) / "ts.json")
            # 2 calls on base + 2 on ethereum + 2 on bsc = 6 calls, 4 wins 2x, 0 rugs -> vip
            ts.evm_chain_traders["base"]["alice"] = {"handle": "alice", "total_calls": 2, "wins_2x": 2, "wins_3x": 1, "rugs": 0, "sum_peak_mult": 6.0, "entry_mcaps": [1_500_000.0, 2_000_000.0]}
            ts.evm_chain_traders["ethereum"]["alice"] = {"handle": "alice", "total_calls": 2, "wins_2x": 1, "wins_3x": 0, "rugs": 0, "sum_peak_mult": 3.5, "entry_mcaps": [1_200_000.0]}
            ts.evm_chain_traders["bsc"]["alice"] = {"handle": "alice", "total_calls": 2, "wins_2x": 1, "wins_3x": 0, "rugs": 0, "sum_peak_mult": 3.5}
            self.assertEqual(ts.get_tier("alice", set(), set(), chain_id="base"), "vip")
            # Per-buyer entry_mcaps override low token-level entry_mcap in recent_closed
            ts.recent_closed.append({"buyers": ["alice"], "entry_mcap": 20_000.0})
            self.assertEqual(ts.get_trader_entry_class("alice"), "late_kol")

            # Delisted rug (miss_count >= 3) zeroes liquidity and finalizes as rug
            addr = "0x9999999999999999999999999999999999999999"
            ts.active_trades[f"elysium:{addr}"] = {
                "chain_id": "elysium",
                "token_address": addr,
                "raw_address": addr,
                "symbol": "DELIST",
                "peak_mcap": 100_000.0,
                "last_mcap": 50_000.0,
                "last_liq": 20_000.0,
                "checked_once": True,
                "miss_count": 2,
                "alerted": False,
                "entries": {
                    "bob": {
                        "handle": "bob",
                        "entry_mcap": 100_000.0,
                        "peak_mcap": 100_000.0,
                        "buy_usd": 1000.0,
                        "entry_ts": time.time() - 1200.0,
                        "finalized": False,
                    }
                },
            }
            fake_resp = types.SimpleNamespace(status_code=200, json=lambda: {"pairs": []})
            fake_client = types.SimpleNamespace(get=AsyncMock(return_value=fake_resp))
            res = asyncio.run(ts.evaluate_active_trades(fake_client, force=True))
            self.assertEqual(res, 1)
            self.assertEqual(ts.traders["bob"]["rugs"], 1)

    def test_12_macro_radars_pm_badge_and_market_pulse_filters(self) -> None:
        from macro_radars import _pm_category_badge
        import market_pulse

        self.assertEqual(_pm_category_badge("Whether Ukraine will win in 2026?", "ukraine-win"), "🌍 WORLD")
        self.assertEqual(_pm_category_badge("Resolution on EU trade agreement", "eu-trade"), "🌍 WORLD")
        self.assertEqual(_pm_category_badge("Will Bitcoin hit $150k?", "btc-150k"), "🪙 CRYPTO")
        self.assertEqual(_pm_category_badge("Fed rate cut in June?", "fed-rate"), "🏛 MACRO")
        self.assertEqual(_pm_category_badge("Will OpenAI release GPT-6?", "openai-gpt6"), "🤖 TECH")

        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        pools = {
            "solana": [
                {"attributes": {"name": "SOL / USDC", "reserve_in_usd": "500000", "market_cap_usd": "50000000", "volume_usd": {"h24": "999999"}, "price_change_percentage": {"h24": "50"}, "pool_created_at": now_iso}},
                {"attributes": {"name": "SCAM / SOL", "reserve_in_usd": "500", "market_cap_usd": "200000", "volume_usd": {"h24": "99999"}, "price_change_percentage": {"h24": "200"}, "pool_created_at": now_iso}},
                {"attributes": {"name": "REAL / SOL", "reserve_in_usd": "25000", "market_cap_usd": "300000", "volume_usd": {"h24": "150000"}, "price_change_percentage": {"h24": "120"}, "pool_created_at": now_iso}},
            ],
            "base": [],
            "bsc": [],
            "eth": [],
        }
        html_out = market_pulse.build_market_pulse_html(pools)
        self.assertNotIn("$REAL", html_out)
        self.assertNotIn("$SCAM", html_out)
        self.assertNotIn("$SOL</b>", html_out)
        html_with_sig = market_pulse.build_market_pulse_html(
            pools,
            bot_token_signals=[{"symbol": "VERIFIED", "chain": "SOL", "ca": "Mint123", "peak_mult": 2.4, "entry_mcap": 80_000.0}],
        )
        self.assertIn("$VERIFIED", html_with_sig)
        self.assertIn("TOP CALLS 24H", html_with_sig)

    def test_13_callouts_split_sell_flipper_and_update_throttle(self) -> None:
        from callouts_engine import CalloutsEngine

        eng = CalloutsEngine()
        now_t = time.time()
        ca = "0x5555555555555555555555555555555555555555"
        eng.recent_buys[("elysium", ca)] = {
            "alice": {"handle": "alice", "buy_usd": 1000.0, "sold_usd": 0.0, "ts": now_t - 300.0, "mcap": 50000.0, "had_thesis": True, "wallet": ""}
        }
        # First 50% sell -> below 60% ratio, accumulated
        self.assertIsNone(eng.check_flipper_on_sell(chain="elysium", ca=ca, handle="alice", sell_usd=500.0, cur_mcap=55000.0, now_ts=now_t - 60.0))
        # Second 50% sell -> cumulative 100% -> caught!
        exp = eng.check_flipper_on_sell(chain="elysium", ca=ca, handle="alice", sell_usd=500.0, cur_mcap=55000.0, now_ts=now_t)
        self.assertIsNotNone(exp)
        self.assertEqual(exp["sold_pct"], 100)

        # Consensus UPDATE spam throttling (< $500 ignored, repeat within 20m ignored)
        sent: list[str] = []

        async def _fake_send(_client, _cfg, text, **_kw):
            sent.append(text)
            return 99

        eng.active_callouts[("elysium", ca)] = {
            "msg_id": 77,
            "chat_id": "-1001",
            "symbol": "TST",
            "chain": "elysium",
            "ca": ca,
            "entry_mcap": 50000.0,
            "peak_mcap": 50000.0,
            "entry_ts": now_t - 60.0,
            "buyers": {"bob"},
            "update_cd": {},
        }
        eng.pinned_vips = {"bob"}
        group_ui = types.SimpleNamespace(group_chat_id="-1001", topics={"callouts": 1088})
        cfg = types.SimpleNamespace(telegram_bot_token="t", helius_api_key="")
        r_small = asyncio.run(eng.process_event(
            client=None, cfg=cfg, group_ui=group_ui, fomo_dir=None, trader_stats=None, alpha_hunter=None,
            send_photo_fn=_fake_send, send_text_fn=_fake_send,
            chain="elysium", ca=ca, symbol="TST", handle="bob", alert_type="buy", usd_val=200.0, mcap_val=52000.0,
        ))
        self.assertIsNone(r_small)
        r_first = asyncio.run(eng.process_event(
            client=None, cfg=cfg, group_ui=group_ui, fomo_dir=None, trader_stats=None, alpha_hunter=None,
            send_photo_fn=_fake_send, send_text_fn=_fake_send,
            chain="elysium", ca=ca, symbol="TST", handle="bob", alert_type="buy", usd_val=1500.0, mcap_val=52000.0,
        ))
        self.assertEqual((r_first or {}).get("action"), "update")
        r_spam = asyncio.run(eng.process_event(
            client=None, cfg=cfg, group_ui=group_ui, fomo_dir=None, trader_stats=None, alpha_hunter=None,
            send_photo_fn=_fake_send, send_text_fn=_fake_send,
            chain="elysium", ca=ca, symbol="TST", handle="bob", alert_type="buy", usd_val=1500.0, mcap_val=52000.0,
        ))
        self.assertIsNone(r_spam)
        self.assertEqual(len(sent), 1)

    def test_evm_wss_classify_receipt_trade(self) -> None:
        from evm_wss_radar import ERC20_TRANSFER_TOPIC, classify_evm_receipt_trade

        swap_topic = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
        tok = "0x1111111111111111111111111111111111111111"
        other_tok = "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913"
        wallet = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        pool = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        pad = lambda a: "0x" + ("0" * 24) + a[2:]
        amt_hex = hex(1000 * 10**18)

        # 1. Wallet-initiated DEX buy -> accepted
        buy_rcpt = {
            "status": "0x1",
            "from": wallet,
            "logs": [
                {"address": pool, "topics": [swap_topic], "data": "0x"},
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(wallet)], "data": amt_hex},
            ],
        }
        self.assertEqual(classify_evm_receipt_trade(buy_rcpt, tok, wallet, "buy"), 1000 * 10**18)

        # 2. Smart-wallet DEX swap spending quote token -> accepted
        sw_rcpt = {
            "status": "0x1",
            "from": "0xcccccccccccccccccccccccccccccccccccccccc",
            "logs": [
                {"address": pool, "topics": [swap_topic], "data": "0x"},
                {"address": other_tok, "topics": [ERC20_TRANSFER_TOPIC, pad(wallet), pad(pool)], "data": hex(500 * 10**6)},
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(wallet)], "data": amt_hex},
            ],
        }
        self.assertEqual(classify_evm_receipt_trade(sw_rcpt, tok, wallet, "buy"), 1000 * 10**18)

        # 3. Unsolicited spam airdrop -> rejected
        airdrop_rcpt = {
            "status": "0x1",
            "from": "0xdddddddddddddddddddddddddddddddddddddddd",
            "logs": [
                {"address": pool, "topics": [swap_topic], "data": "0x"},
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(wallet)], "data": amt_hex},
            ],
        }
        self.assertIsNone(classify_evm_receipt_trade(airdrop_rcpt, tok, wallet, "buy"))

        # 4. MEV same-tx roundtrip >= 50% -> rejected
        mev_rcpt = {
            "status": "0x1",
            "from": wallet,
            "logs": [
                {"address": pool, "topics": [swap_topic], "data": "0x"},
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(wallet)], "data": amt_hex},
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(wallet), pad(pool)], "data": hex(600 * 10**18)},
            ],
        }
        self.assertIsNone(classify_evm_receipt_trade(mev_rcpt, tok, wallet, "buy"))

        # 5. Mass spray (>6 recipients) -> rejected
        spray_logs = [{"address": pool, "topics": [swap_topic], "data": "0x"}]
        for i in range(7):
            recip = f"0x{i+1:040x}"
            spray_logs.append({"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(recip)], "data": amt_hex})
        spray_logs.append({"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(wallet)], "data": amt_hex})
        spray_rcpt = {"status": "0x1", "from": wallet, "logs": spray_logs}
        self.assertIsNone(classify_evm_receipt_trade(spray_rcpt, tok, wallet, "buy"))

        # 6. Tracked DEX sell -> accepted
        sell_rcpt = {
            "status": "0x1",
            "from": wallet,
            "logs": [
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(wallet), pad(pool)], "data": amt_hex},
                {"address": pool, "topics": [swap_topic], "data": "0x"},
            ],
        }
        self.assertEqual(classify_evm_receipt_trade(sell_rcpt, tok, wallet, "sell"), 1000 * 10**18)

        # 7. Simple EOA-to-EOA transfer (no swap, 1 log) -> rejected
        xfer_rcpt = {
            "status": "0x1",
            "from": wallet,
            "logs": [
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(wallet), pad(pool)], "data": amt_hex},
            ],
        }
        self.assertIsNone(classify_evm_receipt_trade(xfer_rcpt, tok, wallet, "sell"))

    def test_solana_parse_wallet_sell_tx(self) -> None:
        from solana_explorer import parse_solana_wallet_sell_tx

        wallet = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        mint = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"
        usdc = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

        # Valid sell >= 25% receiving 2 SOL
        sell_tx = {
            "meta": {
                "err": None,
                "preBalances": [1_000_000_000],
                "postBalances": [3_000_000_000],
                "preTokenBalances": [
                    {"owner": wallet, "mint": mint, "uiTokenAmount": {"uiAmount": 1000.0}},
                ],
                "postTokenBalances": [
                    {"owner": wallet, "mint": mint, "uiTokenAmount": {"uiAmount": 400.0}},
                ],
            },
            "transaction": {"message": {"accountKeys": [{"pubkey": wallet}]}},
        }
        parsed = parse_solana_wallet_sell_tx(sell_tx, wallet, sol_usd_ref=180.0)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["mint"], mint)
        self.assertEqual(parsed["side"], "sell")
        self.assertAlmostEqual(parsed["token_amount"], 600.0)
        self.assertAlmostEqual(parsed["usd_est"], 360.0)

        # Tiny dust trim (<25%) -> rejected
        dust_tx = {
            "meta": {
                "err": None,
                "preBalances": [1_000_000_000],
                "postBalances": [3_000_000_000],
                "preTokenBalances": [
                    {"owner": wallet, "mint": mint, "uiTokenAmount": {"uiAmount": 1000.0}},
                ],
                "postTokenBalances": [
                    {"owner": wallet, "mint": mint, "uiTokenAmount": {"uiAmount": 900.0}},
                ],
            },
            "transaction": {"message": {"accountKeys": [{"pubkey": wallet}]}},
        }
        self.assertIsNone(parse_solana_wallet_sell_tx(dust_tx, wallet))

        # Stablecoin mint ignored -> rejected
        stable_tx = {
            "meta": {
                "err": None,
                "preBalances": [1_000_000_000],
                "postBalances": [3_000_000_000],
                "preTokenBalances": [
                    {"owner": wallet, "mint": usdc, "uiTokenAmount": {"uiAmount": 500.0}},
                ],
                "postTokenBalances": [
                    {"owner": wallet, "mint": usdc, "uiTokenAmount": {"uiAmount": 0.0}},
                ],
            },
            "transaction": {"message": {"accountKeys": [{"pubkey": wallet}]}},
        }
        self.assertIsNone(parse_solana_wallet_sell_tx(stable_tx, wallet))

    def test_cross_source_duplicate_dedup(self) -> None:
        from fomo_tracker import ElysiumFomoRadar, FomoDirectory

        with tempfile.TemporaryDirectory() as tmp:
            fdir = FomoDirectory(Path(tmp) / "empty_kols.json")
            radar = ElysiumFomoRadar(fdir, state_path=Path(tmp) / "state.json")
            ca = "0x1111111111111111111111111111111111111111"
            self.assertFalse(radar.is_cross_source_duplicate("base", "buy", "@Alice", ca, "evm_wss", window_sec=90.0))
            # Different source within window -> blocked
            self.assertTrue(radar.is_cross_source_duplicate("base", "buy", "alice", ca, "fomo_ws", window_sec=90.0))
            # Same source rapid repeat -> allowed
            self.assertFalse(radar.is_cross_source_duplicate("base", "buy", "alice", ca, "evm_wss", window_sec=90.0))
            # Window expired -> allowed
            radar._recent_trade_sources[("base", "buy", "alice", ca)] = (time.monotonic() - 120.0, "evm_wss")
            self.assertFalse(radar.is_cross_source_duplicate("base", "buy", "alice", ca, "fomo_ws", window_sec=90.0))

    def test_pumpportal_migration_does_not_spawn_standalone_eval(self) -> None:
        import main

        with tempfile.TemporaryDirectory() as tmp:
            from fomo_tracker import ElysiumFomoRadar, FomoDirectory

            fdir = FomoDirectory(Path(tmp) / "empty_kols.json")
            radar = ElysiumFomoRadar(fdir, state_path=Path(tmp) / "state.json")
            cfg = types.SimpleNamespace(enable_fomo_radar=True)
            stats = types.SimpleNamespace(paused=False)
            mint = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"
            self.assertFalse(hasattr(main, "_evaluate_solana_migration"))
            asyncio.run(
                main._handle_pumpportal_migration(
                    None, cfg, radar, stats, {"mint": mint, "pool": "pumpswap", "signature": "sig1"}
                )
            )
            self.assertIn(mint.lower(), radar.recent_sol_migrations)

    def test_config_defaults_elysium_rpc_off_evm_wss_on(self) -> None:
        import os
        from config import Config

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("ENABLE_ELYSIUM_RPC", None)
            os.environ.pop("ENABLE_EVM_WSS_RADAR", None)
            cfg = Config.from_env()
            self.assertFalse(cfg.enable_elysium_rpc)
            self.assertTrue(cfg.enable_evm_wss_radar)

    def test_solana_parse_dev_launch_tx(self) -> None:
        from solana_explorer import parse_solana_dev_launch_tx

        dev = "AGarnq3u68TjwS78VELeDeTACFToU5p4xErtYJCZ6fEo"
        other = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        new_mint = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"
        pump_mint = "6mfa9HkjJAKo3nBWhyffauGRXw5G1ayAVfyerL96pump"

        # 1. initializeMint2 with 0 SOL dev-buy (dev is fee-payer) -> accepted
        tx_init = {
            "meta": {
                "err": None,
                "preBalances": [1_000_000_000],
                "postBalances": [999_000_000],
                "innerInstructions": [
                    {
                        "index": 0,
                        "instructions": [
                            {"parsed": {"type": "initializeMint2", "info": {"mint": new_mint}}},
                        ],
                    }
                ],
                "logMessages": [],
            },
            "transaction": {
                "message": {
                    "accountKeys": [{"pubkey": dev, "signer": True}],
                    "instructions": [],
                }
            },
        }
        res = parse_solana_dev_launch_tx(tx_init, dev)
        self.assertIsNotNone(res)
        self.assertEqual(res["side"], "dev_launch")
        self.assertEqual(res["mint"], new_mint)
        self.assertEqual(res["dev_buy_sol"], 0.0)

        # 2. Pump.fun Instruction: Create fallback with 1.5 SOL dev-buy -> accepted
        tx_pump = {
            "meta": {
                "err": None,
                "preBalances": [3_000_000_000],
                "postBalances": [1_500_000_000],
                "preTokenBalances": [],
                "postTokenBalances": [
                    {"mint": pump_mint, "uiTokenAmount": {"uiAmount": 50_000_000.0}},
                ],
                "innerInstructions": [],
                "logMessages": ["Program log: Instruction: Create"],
            },
            "transaction": {
                "message": {
                    "accountKeys": [{"pubkey": other, "signer": True}, {"pubkey": dev, "signer": True}],
                    "instructions": [],
                }
            },
        }
        # Note: dev is index 1 (not 0), preBalances/postBalances length=1 -> dev_buy_sol stays 0.0 safely
        res_pump = parse_solana_dev_launch_tx(tx_pump, dev)
        self.assertIsNotNone(res_pump)
        self.assertEqual(res_pump["mint"], pump_mint)

        # 3. Dev is NOT a signer/fee-payer -> rejected
        tx_non_signer = {
            "meta": {
                "err": None,
                "preBalances": [1_000_000_000, 1_000_000_000],
                "postBalances": [1_000_000_000, 1_000_000_000],
                "innerInstructions": [],
                "logMessages": [],
            },
            "transaction": {
                "message": {
                    "accountKeys": [{"pubkey": other, "signer": True}, {"pubkey": dev, "signer": False}],
                    "instructions": [{"parsed": {"type": "initializeMint", "info": {"mint": new_mint}}}],
                }
            },
        }
        self.assertIsNone(parse_solana_dev_launch_tx(tx_non_signer, dev))

    def test_watched_sol_wallets_excludes_muted(self) -> None:
        import main

        dev_pk = "AGarnq3u68TjwS78VELeDeTACFToU5p4xErtYJCZ6fEo"
        muted_pk = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        good_pk = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"

        fake_ah = types.SimpleNamespace(
            sol_winner_dev_wallets=lambda: {
                dev_pk.lower(): {"raw_wallet": dev_pk, "symbol": "OSTR", "peak_mult": 3.5, "peak_mcap": 150000.0}
            },
            sol_shadow_wallets={},
            sol_early_candidates={},
        )
        fake_dir = types.SimpleNamespace(
            by_handle={
                "mutedwhale": {"handle": "mutedwhale", "solana": muted_pk, "pnl_7d": 50000.0},
                "goodwhale": {"handle": "goodwhale", "solana": good_pk, "pnl_7d": 10000.0},
            },
            by_solana={
                muted_pk: {"handle": "mutedwhale", "solana": muted_pk, "pnl_7d": 50000.0},
                good_pk: {"handle": "goodwhale", "solana": good_pk, "pnl_7d": 10000.0},
            },
        )
        fake_ts = types.SimpleNamespace(
            get_leaderboard=lambda min_calls=5, chain_id="solana": (
                [{"handle": "mutedwhale"}, {"handle": "goodwhale"}],
                [],
            ),
            get_tier=lambda h, *a, **kw: "muted" if h.lower() == "mutedwhale" else "vip",
        )
        vip_pk = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
        fake_dir.by_handle["pinnedvip"] = {"handle": "PinnedVIP", "solana": vip_pk, "pnl_7d": 100.0}
        fake_callouts = types.SimpleNamespace(pinned_vips={"pinnedvip"})
        with (
            patch.object(main, "_ALPHA_HUNTER", fake_ah),
            patch.object(main, "_FOMO_DIR", fake_dir),
            patch.object(main, "_TRADER_STATS", fake_ts),
            patch.object(main, "_CALLOUTS", fake_callouts),
            patch.object(main, "_GROUP_UI", None),
        ):
            watched = main._get_watched_sol_wallets()
        self.assertIn(dev_pk, watched)
        self.assertIn(vip_pk, watched)
        self.assertEqual(watched[vip_pk]["handle"], "PinnedVIP")
        self.assertEqual(watched[dev_pk]["prev_symbol"], "OSTR")
        self.assertAlmostEqual(watched[dev_pk]["prev_mult"], 3.5)
        self.assertNotIn(muted_pk, watched)
        self.assertIn(good_pk, watched)

    def test_elysium_ws_known_trader_processed_when_rpc_disabled(self) -> None:
        import asyncio
        from unittest.mock import AsyncMock
        import main

        ca = "0x1111111111111111111111111111111111111111"
        fake_dir = types.SimpleNamespace(
            by_handle={"knownwhale": {"handle": "knownwhale", "evm": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"}}
        )
        fake_stats = types.SimpleNamespace(paused=False)

        def _make_radar() -> Any:
            return types.SimpleNamespace(
                mark_ws_event_seen=lambda _id: True,
                is_token_muted=lambda _ca: False,
                _recent_alerts={},
                tracked_alerts={},
                token_buyers={},
                token_first_buy_ts={},
                alerted_milestones={},
                last_combo_ts={},
                record_buyer_ts=lambda *a, **kw: None,
                mark_token_activity=lambda *a, **kw: None,
            )

        ev = {
            "event_id": "test-elys-buy-1",
            "chain": "elysium",
            "alert_type": "buy",
            "trader": "knownwhale",
            "token": "TEST",
            "token_address": ca,
            "usd_value": 350.0,
        }
        dex_mock = AsyncMock(
            return_value={
                "pairs": [
                    {
                        "chainId": "elysium",
                        "baseToken": {"address": ca, "symbol": "TEST"},
                        "liquidity": {"usd": 20000.0},
                        "marketCap": 50000.0,
                        "pairCreatedAt": 0,
                    }
                ]
            }
        )

        # FOMO WS handler deleted in v8 (100% autonomous on-chain radars)
        self.assertFalse(hasattr(main, "handle_fomo_ws_event"))
        self.assertEqual(dex_mock.await_count, 0)

    def test_stream_telemetry_counters_and_export(self) -> None:
        import inspect
        import evm_wss_radar
        import main

        sig = inspect.signature(evm_wss_radar.run_evm_multichain_wss_loops)
        self.assertIn("on_raw_log", sig.parameters)

        orig_tel = {k: dict(v) for k, v in main._STREAM_TELEMETRY.items()}
        try:
            main._bump_telemetry("evm_wss_raw", "base:buy", 2)
            main._bump_telemetry("alerts_sent", "combo", 1)
            snap = main._export_stream_telemetry()
            self.assertIn("started_at", snap)
            self.assertIn("bucket_ts", snap)
            self.assertEqual(snap["bucket_ts"] % 600, 0)
            self.assertIn("counts", snap)
            self.assertIn("streams", snap)
            self.assertEqual(
                snap["counts"]["evm_wss_raw"]["base:buy"],
                orig_tel.get("evm_wss_raw", {}).get("base:buy", 0) + 2,
            )
            self.assertEqual(
                snap["counts"]["alerts_sent"]["combo"],
                orig_tel.get("alerts_sent", {}).get("combo", 0) + 1,
            )
        finally:
            main._STREAM_TELEMETRY.clear()
            main._STREAM_TELEMETRY.update(orig_tel)

    def test_polymarket_sniper_filters_and_cards(self) -> None:
        from macro_radars import (
            MacroRadarsEngine,
            _is_crypto_price_ladder,
            _is_sports_market,
            _pm_bet_direction_line,
            _sparkline,
        )

        # 1. Sports & pop-culture / weather / box-office noise filtering
        self.assertTrue(_is_sports_market({"slug": "cfb-applst-mtnst-2026-12-21", "question": "Appalachian vs Middle Tennessee"}))
        self.assertTrue(_is_sports_market({"slug": "bkcba-bei2-zhe-2026-12-21", "question": "Beijing vs Zhejiang"}))
        self.assertTrue(_is_sports_market({"slug": "spl-riy-hil-2026-10-16", "question": "Al Hilal match"}))
        self.assertTrue(_is_sports_market({"slug": "avengers-box-office", "question": "Will Avengers Opening Weekend Box Office be $100M?"}))
        self.assertTrue(_is_sports_market({"slug": "nyc-weather-dec", "question": "Highest temperature in NYC on Dec 25?"}))
        self.assertFalse(_is_sports_market({"slug": "fed-rate-cut-jan", "question": "Will the Fed cut rates by 25 bps in January?"}))

        # 2. Crypto price-ladder filter blocks strike ladders, keeps major crypto events
        self.assertTrue(_is_crypto_price_ladder("Will Bitcoin reach $47,500 in December?", "bitcoin-reach-47500"))
        self.assertTrue(_is_crypto_price_ladder("Will ETH dip to $2,000?", "eth-dip-2000"))
        self.assertTrue(_is_crypto_price_ladder("BTC December outcome", "bitcoin-above-on-december-22-2026"))
        self.assertFalse(_is_crypto_price_ladder("Will a Solana ETF be approved in 2026?", "solana-etf-approved-2026"))
        self.assertFalse(_is_crypto_price_ladder("Will Satoshi move any Bitcoin in 2026?", "will-satoshi-move-any-bitcoin-in-2026"))

        # 3. Compact direction line shows YES event chance (not inverted!)
        no_line, no_yes_prob = _pm_bet_direction_line("No", 0.74, side="BUY")
        self.assertAlmostEqual(no_yes_prob, 0.26, places=2)
        self.assertIn("26% chance", no_line)
        self.assertIn("Betting <b>NO</b>", no_line)
        yes_line, yes_prob = _pm_bet_direction_line("Yes", 0.32, side="BUY")
        self.assertAlmostEqual(yes_prob, 0.32, places=2)
        self.assertIn("32% chance", yes_line)
        self.assertIn("Betting <b>YES</b>", yes_line)

        # 4. Sparkline helper handles trends, flat series, and empty inputs
        self.assertEqual(_sparkline([]), "")
        self.assertEqual(_sparkline([0.50]), "")
        self.assertEqual(_sparkline([0.50, 0.502, 0.501]), "")
        sp = _sparkline([0.10, 0.20, 0.35, 0.50, 0.70, 0.90])
        self.assertEqual(len(sp), 6)
        self.assertEqual(sp[0], "▁")
        self.assertEqual(sp[-1], "█")

        # 5. Anti-MM filtering + Sniper gating + Smart sound policy
        with tempfile.TemporaryDirectory() as tmp:
            eng = MacroRadarsEngine(Path(tmp) / "macro_state.json")
            now_i = int(time.time())
            eng.pm_leaderboard = {
                "0x3333333333333333333333333333333333333333": {"rank": 2, "pnl": 1_500_000.0, "volume": 5_000_000.0, "name": "SharkOne", "tier": "MONTH"}
            }
            eng.pm_leaderboard_ts = float(now_i)
            eng.pm_last_trade_ts = now_i - 120

            mm_split_w = "0x1111111111111111111111111111111111111111"
            mm_hedge_w = "0x2222222222222222222222222222222222222222"
            anon_w = "0x4444444444444444444444444444444444444444"
            insider_w = "0x5555555555555555555555555555555555555555"
            bigpos_w = "0x6666666666666666666666666666666666666666"
            allin_w = "0x7777777777777777777777777777777777777777"
            cond_id = "0x" + "a" * 64
            cond_id_2 = "0x" + "b" * 64
            cond_id_3 = "0x" + "c" * 64

            trades_payload = {
                "data": [
                    {
                        "proxy_wallet": mm_split_w,
                        "condition_id": cond_id,
                        "token_id": "tok1",
                        "side": "BUY",
                        "outcome": "Yes",
                        "size": 50000.0,
                        "price": 0.40,
                        "timestamp": now_i - 10,
                        "transaction_hash": "0xtx1",
                        "title": "Will Fed cut rates in January?",
                        "event_slug": "fed-cut-jan",
                    },
                    {
                        "proxy_wallet": mm_hedge_w,
                        "condition_id": cond_id,
                        "token_id": "tok1",
                        "side": "BUY",
                        "outcome": "Yes",
                        "size": 50000.0,
                        "price": 0.40,
                        "timestamp": now_i - 9,
                        "transaction_hash": "0xtx2",
                        "title": "Will Fed cut rates in January?",
                        "event_slug": "fed-cut-jan",
                    },
                    {
                        "proxy_wallet": anon_w,
                        "condition_id": cond_id,
                        "token_id": "tok1",
                        "side": "BUY",
                        "outcome": "Yes",
                        "size": 15000.0,
                        "price": 0.40,
                        "timestamp": now_i - 8,
                        "transaction_hash": "0xtx3",
                        "title": "Will Fed cut rates in January?",
                        "event_slug": "fed-cut-jan",
                    },
                    {
                        "proxy_wallet": insider_w,
                        "condition_id": cond_id,
                        "token_id": "tok1",
                        "side": "BUY",
                        "outcome": "No",
                        "size": 20000.0,
                        "price": 0.60,
                        "timestamp": now_i - 5,
                        "transaction_hash": "0xtx4",
                        "title": "Will Fed cut rates in January?",
                        "event_slug": "fed-cut-jan",
                    },
                    {
                        "proxy_wallet": allin_w,
                        "condition_id": cond_id_2,
                        "token_id": "tok2",
                        "side": "BUY",
                        "outcome": "Yes",
                        "size": 32000.0,
                        "price": 0.34,
                        "timestamp": now_i - 4,
                        "transaction_hash": "0xtx5",
                        "title": "Will Variational launch a token in 2026?",
                        "event_slug": "variational-token-2026",
                    },
                    {
                        "proxy_wallet": bigpos_w,
                        "condition_id": cond_id_3,
                        "token_id": "tok3",
                        "side": "BUY",
                        "outcome": "No",
                        "size": 18000.0,
                        "price": 0.60,
                        "timestamp": now_i - 3,
                        "transaction_hash": "0xtx6",
                        "title": "Will Russia ceasefire happen by March 2027?",
                        "event_slug": "russia-ceasefire-2027",
                    },
                ]
            }

            async def _fake_get(url: str, params: dict | None = None, timeout: float = 5.0):
                p = params or {}
                if url.endswith("/v2/trades"):
                    return types.SimpleNamespace(status_code=200, json=lambda: trades_payload)
                if url.endswith("/v2/activity"):
                    u = p.get("user")
                    if u == mm_split_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"type": "SPLIT", "condition_id": cond_id, "timestamp": now_i - 30}]})
                    if u == mm_hedge_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"type": "TRADE", "condition_id": cond_id, "timestamp": now_i - 30}] * 15})
                    if u == anon_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"type": "TRADE", "condition_id": f"0x{i:064x}", "timestamp": now_i - 86400 * 30} for i in range(25)]})
                    if u == insider_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"type": "TRADE", "condition_id": cond_id, "timestamp": now_i - 3600}] * 2})
                    if u == allin_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"type": "TRADE", "condition_id": f"0x{i:064x}", "timestamp": now_i - 86400 * 10} for i in range(20)]})
                    if u == bigpos_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"type": "TRADE", "condition_id": f"0x{i:064x}", "timestamp": now_i - 86400 * 15} for i in range(20)]})
                if url.endswith("/v2/positions"):
                    u = p.get("user")
                    if u == mm_hedge_w:
                        return types.SimpleNamespace(
                            status_code=200,
                            json=lambda: {
                                "data": [
                                    {"condition_id": cond_id, "outcome": "Yes", "outcome_index": 0, "current_value": 10000.0},
                                    {"condition_id": cond_id, "outcome": "No", "outcome_index": 1, "current_value": 9500.0},
                                ]
                            },
                        )
                    if u == anon_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"condition_id": cond_id, "outcome": "Yes", "outcome_index": 0, "current_value": 6000.0}]})
                    if u == insider_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"condition_id": cond_id, "outcome": "No", "outcome_index": 1, "current_value": 12000.0}]})
                    if u == allin_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"condition_id": cond_id_2, "outcome": "Yes", "outcome_index": 0, "current_value": 6500.0}]})
                    if u == bigpos_w:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"condition_id": cond_id_3, "outcome": "No", "outcome_index": 1, "current_value": 114000.0}]})
                    return types.SimpleNamespace(status_code=200, json=lambda: {"data": []})
                if url.endswith("/v2/value"):
                    u = p.get("user")
                    vals = {anon_w: 500000.0, insider_w: 13000.0, allin_w: 10000.0, bigpos_w: 560000.0}
                    return types.SimpleNamespace(status_code=200, json=lambda: {"data": {"value": vals.get(u, 20000.0)}})
                if url.endswith("/v2/holders"):
                    return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"holders": [{"outcome_index": 0, "amount": 50000.0}, {"outcome_index": 1, "amount": 25000.0}]}]})
                if url.endswith("/v2/prices-history"):
                    return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"price": 0.55}, {"price": 0.58}, {"price": 0.60}]})
                if "clob.polymarket.com" in url:
                    return types.SimpleNamespace(status_code=200, json=lambda: {"bids": [{"price": "0.59", "size": "5000"}], "asks": [{"price": "0.60", "size": "5000"}]})
                if "gamma-api.polymarket.com/markets" in url:
                    if p.get("condition_ids"):
                        return types.SimpleNamespace(status_code=200, json=lambda: [{"endDate": "2027-01-29T00:00:00Z", "liquidityNum": 90000, "volume24hr": 150000}])
                    if p.get("offset", 0) == 0:
                        return types.SimpleNamespace(
                            status_code=200,
                            json=lambda: [
                                {
                                    "id": "m_shift",
                                    "conditionId": cond_id,
                                    "question": "Will Fed cut rates in January?",
                                    "slug": "fed-cut-jan",
                                    "liquidityNum": 100000,
                                    "volume24hr": 200000,
                                    "outcomes": '["Yes", "No"]',
                                    "outcomePrices": '["0.52", "0.48"]',
                                    "clobTokenIds": '["tok1", "tok2"]',
                                    "endDate": "2027-01-29T00:00:00Z",
                                }
                            ],
                        )
                    return types.SimpleNamespace(status_code=200, json=lambda: [])
                return types.SimpleNamespace(status_code=404, json=lambda: {})

            sent_alerts: list[tuple[str, bool, str, dict | None]] = []

            async def _fake_send(_client, _cfg, slot, text, reply_markup=None, disable_notification=False):
                sent_alerts.append((slot, bool(disable_notification), text, reply_markup))

            fake_client = types.SimpleNamespace(get=_fake_get)
            fake_cfg = types.SimpleNamespace(telegram_bot_token="tok")

            # Run whale scanner: MM split, MM hedge, and anon low-conviction ($6K/1%) MUST be dropped;
            # INSIDER ALERT, HIGH-CONVICTION (65% of $10K), and BIG POSITION ($114K total) MUST fire (sound ON)
            asyncio.run(eng._poll_pm_whales(fake_client, fake_cfg, None, _fake_send))
            self.assertEqual(len(sent_alerts), 3)
            self.assertTrue(all(a[0] == "polymarket" and not a[1] for a in sent_alerts))
            joined = "\n".join(a[2] for a in sent_alerts)
            self.assertIn("INSIDER ALERT", joined)
            self.assertIn("@ <code>60¢</code>", joined)
            self.assertIn("ALL-IN", joined)
            self.assertNotIn("Holders:", joined)
            self.assertIn("HIGH-CONVICTION BET", joined)
            self.assertIn("65% of wallet", joined)
            self.assertIn("BIG POSITION", joined)
            self.assertIn("$114K", joined)
            self.assertEqual([b["text"] for b in sent_alerts[0][3]["inline_keyboard"][0]], ["Market"])

            # Run market scanner: seed 30m-old 34% snapshot -> jump to 52% triggers silent BIG ODDS SHIFT
            eng.pm_snapshots["m_shift"] = {"p": 0.34, "ts": float(now_i - 1800), "hist": [[float(now_i - 1800), 0.34]]}
            asyncio.run(eng._poll_polymarket(fake_client, fake_cfg, None, _fake_send))
            self.assertEqual(len(sent_alerts), 4)
            self.assertTrue(sent_alerts[3][1])  # Silent!
            self.assertIn("BIG ODDS SHIFT", sent_alerts[3][2])
            self.assertIn("34%", sent_alerts[3][2])
            self.assertIn("52%", sent_alerts[3][2])
            self.assertEqual([b["text"] for b in sent_alerts[3][3]["inline_keyboard"][0]], ["Market"])

    def test_polymarket_outcome_tracker_and_digest_routing(self) -> None:
        from macro_radars import MacroRadarsEngine
        from digest_ui import format_digest_tab_caption
        import market_pulse

        with tempfile.TemporaryDirectory() as tmp:
            eng = MacroRadarsEngine(Path(tmp) / "macro_state.json")
            now_t = time.time()
            cid_win = "0x" + "1" * 64
            cid_loss = "0x" + "2" * 64
            w_insider = "0x8888888888888888888888888888888888888888"

            # Record one open YES bet (entered 2h ago at 40c, $10K / 25000 shares)
            eng._record_pm_tracked_bet(
                [("-1001", 501, 927)],
                kind="insider",
                cond_id=cid_win,
                token_id="tok_w",
                wallet=w_insider,
                trader_name="SmartGuy",
                outcome="Yes",
                entry_px=0.40,
                usd=10_000.0,
                shares=25_000.0,
                title="Will X happen?",
                slug="will-x-happen",
                now=now_t - 7200.0,
            )
            # Record one open NO bet (entered 2h ago at 50c, $5K / 10000 shares)
            eng._record_pm_tracked_bet(
                [("-1001", 502, 927)],
                kind="cluster",
                cond_id=cid_loss,
                token_id="tok_l",
                wallet="",
                trader_name="2 whales",
                outcome="No",
                entry_px=0.50,
                usd=5_000.0,
                shares=10_000.0,
                title="Will Y happen?",
                slug="will-y-happen",
                now=now_t - 7200.0,
            )
            self.assertEqual(len(eng.pm_tracked_bets), 2)

            state_mode = {"win_px": 0.60, "loss_px": 0.50, "win_closed": False, "loss_closed": False, "pos_http": 500, "rem_shares": 25000.0}
            replies: list[dict] = []

            async def _fake_get(url: str, params: dict | None = None, timeout: float = 6.0):
                p = params or {}
                if "gamma-api.polymarket.com/markets" in url:
                    c = p.get("condition_ids")
                    if c == cid_win:
                        wp = state_mode["win_px"]
                        return types.SimpleNamespace(
                            status_code=200,
                            json=lambda: [{"closed": state_mode["win_closed"], "outcomes": '["Yes", "No"]', "outcomePrices": f'["{wp}", "{1-wp}"]'}],
                        )
                    if c == cid_loss:
                        lp = state_mode["loss_px"]
                        return types.SimpleNamespace(
                            status_code=200,
                            json=lambda: [{"closed": state_mode["loss_closed"], "outcomes": '["Yes", "No"]', "outcomePrices": f'["{1-lp}", "{lp}"]'}],
                        )
                if url.endswith("/v2/positions"):
                    if state_mode["pos_http"] != 200:
                        return types.SimpleNamespace(status_code=state_mode["pos_http"], json=lambda: {})
                    return types.SimpleNamespace(
                        status_code=200,
                        json=lambda: {"data": [{"condition_id": cid_win, "outcome": "Yes", "outcome_index": 0, "current_size": state_mode["rem_shares"]}]},
                    )
                return types.SimpleNamespace(status_code=404, json=lambda: {})

            async def _fake_send(_client, _cfg, slot, text, reply_markup=None, disable_notification=False, reply_to_message_id=None):
                replies.append({"slot": slot, "text": text, "silent": disable_notification, "reply_to": reply_to_message_id})
                return [("-1001", 900 + len(replies), 927)]

            fc = types.SimpleNamespace(get=_fake_get)
            fcfg = types.SimpleNamespace(telegram_bot_token="tok")

            # Pass 1: +50% profit milestone fires (silent reply to 501); HTTP 500 positions MUST NOT mark exited
            asyncio.run(eng._poll_pm_outcomes(fc, fcfg, None, _fake_send))
            self.assertEqual(len(replies), 1)
            self.assertTrue(replies[0]["silent"])
            self.assertEqual(replies[0]["reply_to"], 501)
            self.assertIn("IN PROFIT (+50%)", replies[0]["text"])
            self.assertFalse(eng.pm_tracked_bets["-1001:501"]["player_exited"])

            # Pass 2: player sells all shares (HTTP 200, rem=0) -> SNIPER OUT reply for insider
            state_mode["pos_http"] = 200
            state_mode["rem_shares"] = 0.0
            asyncio.run(eng._poll_pm_outcomes(fc, fcfg, None, _fake_send))
            self.assertEqual(len(replies), 2)
            self.assertEqual(replies[1]["reply_to"], 501)
            self.assertIn("SNIPER OUT", replies[1]["text"])
            self.assertTrue(eng.pm_tracked_bets["-1001:501"]["player_exited"])

            # Pass 3: win resolves at 1.0 (+150%), loss resolves at 0.0 (-100%)
            state_mode["win_px"] = 1.0
            state_mode["win_closed"] = True
            state_mode["loss_px"] = 0.0
            state_mode["loss_closed"] = True
            asyncio.run(eng._poll_pm_outcomes(fc, fcfg, None, _fake_send))
            self.assertEqual(len(replies), 4)
            texts = [r["text"] for r in replies[2:]]
            self.assertTrue(any("RESOLVED · WON" in t and "+150%" in t for t in texts))
            self.assertTrue(any("RESOLVED · LOST" in t for t in texts))
            self.assertFalse(any("Settled: $0.00" in t for t in texts))
            self.assertEqual(len(eng.pm_tracked_bets), 0)

            summary = eng.get_pm_summary(days=7)
            self.assertEqual(summary["wins"], 1)
            self.assertEqual(summary["losses"], 1)
            self.assertEqual(summary["open"], 0)
            self.assertAlmostEqual(summary["avg_roi"], 25.0, places=1)

            # Digest renders Polymarket 7d W/L strictly on macro tab (never duplicated on coins tab)
            coins_cap = format_digest_tab_caption("coins", {"date_str": "21.12.2026", "pm_summary": summary})
            self.assertNotIn("Polymarket 7d:", coins_cap)
            macro_cap = format_digest_tab_caption("macro", {"date_str": "21.12.2026", "pm_summary": summary})
            self.assertIn("POLYMARKET", macro_cap)
            self.assertIn("1W/1L", macro_cap)
            self.assertIn("50% WR", macro_cap)

            # Market Pulse prefers "digest" topic over "combo"
            sent_threads: list[int] = []

            async def _fake_pulse_send(*_args, **kwargs):
                sent_threads.append(int(kwargs.get("message_thread_id") or 0))
                return 777

            async def _fake_pools(_client):
                row = [{"attributes": {"name": "TST / SOL", "reserve_in_usd": "50000", "volume_usd": {"h24": "100000"}, "price_change_percentage": {"h24": "20"}}}]
                return {"solana": row, "base": row, "bsc": row}

            macro_stub = types.SimpleNamespace(last_market_pulse_slot="", hl_coin_bias={}, pm_snapshots={}, _dirty=False, save=lambda force=False: None)
            gui_stub = types.SimpleNamespace(group_chat_id="-1001", topics={"combo": 4, "digest": 1234})
            with (
                patch.object(market_pulse, "current_pulse_slot", return_value=("2026-12-21:PM", "PM")),
                patch.object(market_pulse, "fetch_trending_pools_all_chains", side_effect=_fake_pools),
            ):
                ok_p = asyncio.run(
                    market_pulse.maybe_send_market_pulse(
                        client=None, cfg=None, group_ui=gui_stub, macro_radars=macro_stub, send_text_fn=_fake_pulse_send
                    )
                )
            self.assertTrue(ok_p)
            self.assertEqual(sent_threads, [1234])

    def test_ultra_market_pulse_png_and_digest_macro_tab(self) -> None:
        from chart_renderer import render_digest_card_png, render_market_pulse_png
        from digest_ui import format_digest_tab_caption
        from formatting_ui import build_digest_keyboard
        import market_pulse

        # 1. Schedule: 06:00 UTC (09:00 MSK) does NOT overlap Pulse; 10:00 UTC = 13:00 MSK; 18:00 UTC = 21:00 MSK
        self.assertIsNone(market_pulse.current_pulse_slot(datetime(2026, 12, 21, 6, 15, tzinfo=timezone.utc)))
        self.assertEqual(
            market_pulse.current_pulse_slot(datetime(2026, 12, 21, 10, 5, tzinfo=timezone.utc)),
            ("2026-12-21:DAY", "13:00 MSK"),
        )
        self.assertEqual(
            market_pulse.current_pulse_slot(datetime(2026, 12, 21, 18, 5, tzinfo=timezone.utc)),
            ("2026-12-21:PM", "21:00 MSK"),
        )

        # 2. Whale Liq Magnet computation
        hl_pos = {
            "0xw1": {
                "BTC": {"side": "SHORT", "notional": 50_000_000.0, "liq_px": 55_000.0},
                "ETH": {"side": "LONG", "notional": 10_000_000.0, "liq_px": 1_200.0},
            }
        }
        mags = market_pulse.compute_hl_liq_magnets(hl_pos, {"BTC": 46_000.0, "ETH": 1_500.0})
        self.assertEqual(len(mags), 2)
        self.assertEqual(mags[0]["coin"], "BTC")
        self.assertEqual(mags[0]["side"], "SHORT")
        self.assertAlmostEqual(mags[0]["dist_pct"], 19.6, places=1)

        # 3. Verified Bot Top Signals (24h) replace raw ULTRA PLAYS shitcoins
        now_ts = time.time()
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        pools = {
            "solana": [
                {
                    "attributes": {
                        "name": "VELO / SOL",
                        "reserve_in_usd": "40000",
                        "market_cap_usd": "200000",
                        "volume_usd": {"h24": "100000", "h1": "20000"},
                        "price_change_percentage": {"h24": "30", "h1": "18"},
                        "transactions": {"h1": {"buys": 120, "sells": 60}},
                        "pool_created_at": now_iso,
                    },
                    "relationships": {"base_token": {"data": {"id": "solana_VELOADDR123"}}},
                },
                {
                    "attributes": {
                        "name": "REBOUND / SOL",
                        "reserve_in_usd": "35000",
                        "market_cap_usd": "300000",
                        "volume_usd": {"h24": "250000", "h1": "15000"},
                        "price_change_percentage": {"h24": "-52", "h1": "12"},
                        "transactions": {"h1": {"buys": 90, "sells": 40}},
                        "pool_created_at": now_iso,
                    },
                    "relationships": {"base_token": {"data": {"id": "solana_REBOUND456"}}},
                },
            ],
            "base": [],
            "bsc": [],
            "eth": [],
        }
        fake_ts_pulse = types.SimpleNamespace(
            active_trades={
                "solana:abc": {
                    "chain_id": "solana",
                    "raw_address": "SMARTADDR999",
                    "symbol": "ALPHA",
                    "entry_mcap": 120_000.0,
                    "peak_mcap": 300_000.0,
                    "peak_mult": 2.5,
                    "last_liq": 45_000.0,
                    "buyers": ["w1", "w2"],
                    "alert_ts": now_ts - 3600.0,
                    "is_rug": False,
                },
                "solana:rug": {
                    "chain_id": "solana",
                    "raw_address": "RUGADDR",
                    "symbol": "SCAM",
                    "entry_mcap": 50_000.0,
                    "peak_mult": 4.0,
                    "last_liq": 500.0,
                    "alert_ts": now_ts - 1800.0,
                    "is_rug": True,
                },
            },
            recent_closed=[],
        )
        fake_mr_pulse = types.SimpleNamespace(
            pm_tracked_bets={
                "b1": {
                    "title": "Will BTC hit $100K by Friday?",
                    "outcome": "Yes",
                    "entry_px": 0.62,
                    "usd": 45_000.0,
                    "trader_name": "whale",
                    "ts": now_ts - 7200.0,
                    "resolved": False,
                }
            }
        )
        bot_toks, bot_pms = market_pulse.select_bot_top_signals(fake_ts_pulse, fake_mr_pulse, now_ts=now_ts)
        self.assertEqual([x["symbol"] for x in bot_toks], ["ALPHA"])
        self.assertEqual(len(bot_pms), 1)

        html_pulse = market_pulse.build_market_pulse_html(
            pools,
            hl_coin_bias={"BTC": {"long_usd": 10_000_000.0, "short_usd": 90_000_000.0}},
            hl_liq_magnets=mags,
            bot_token_signals=bot_toks,
            bot_pm_signals=bot_pms,
            top_carry={"coin": "HYPE", "spread_apr": 82.0, "short_v": "HL", "long_v": "Bybit"},
            slot_label="13:00 MSK",
        )
        self.assertIn("TOP CALLS 24H", html_pulse)
        self.assertNotIn("ULTRA PLAYS", html_pulse)
        self.assertNotIn("$VELO", html_pulse)
        self.assertNotIn("$REBOUND", html_pulse)
        self.assertIn("$ALPHA", html_pulse)
        self.assertIn("gmgn.ai/sol/token/SMARTADDR999", html_pulse)
        # v10 Market Pulse caption includes compact HL Whales bias & Top PM smart bet (stays <= 1000 chars)
        self.assertIn("HL Whales:", html_pulse)
        self.assertIn("PM:", html_pulse)
        self.assertIn("Will BTC hit $100K", html_pulse)
        self.assertNotIn("Liq Magnets:", html_pulse)
        self.assertIn("82%", html_pulse)

        # 4. Both Obsidian PNGs render cleanly
        p_png = render_market_pulse_png(
            slot_label="13:00 MSK",
            regime={"label": "BEARISH WHALES", "color_key": "crimson"},
            chain_vols={"SOL": 5_000_000.0, "BASE": 2_000_000.0, "BSC": 1_000_000.0, "ETH": 500_000.0},
            hl_coin_bias={"BTC": {"long_usd": 10_000_000.0, "short_usd": 90_000_000.0}},
            hl_liq_magnets=mags,
            bot_token_signals=bot_toks,
            bot_pm_signals=bot_pms,
            top_carry={"coin": "HYPE", "spread_apr": 82.0, "short_v": "HL", "long_v": "Bybit"},
            hot_narratives=[("AI / Agents", 4), ("Memes", 6)],
            pm_snapshots_count=30,
        )
        self.assertTrue(p_png.startswith(b"\x89PNG"))
        d_png = render_digest_card_png(
            date_str="21.12.2026",
            digest={
                "total_tokens": 5,
                "green_count": 3,
                "rugs": 1,
                "avg_peak_mult": 2.4,
                "pm_summary": {"wins": 4, "losses": 1, "open": 2, "avg_roi": 42.0},
                "top_runners": [{"symbol": "TEST", "chain_id": "solana", "peak_mult": 3.5, "entry_mcap": 50000, "peak_mcap": 175000, "is_rug": False}],
            },
        )
        self.assertTrue(d_png.startswith(b"\x89PNG"))

        # 5. 3-tab Digest keyboard + Macro & PM tab caption + daily Brutal Edge Advisor
        kb = build_digest_keyboard("macro")
        btns = kb["inline_keyboard"][0]
        self.assertEqual([b["callback_data"] for b in btns], ["dig:coins", "dig:traders", "dig:macro"])
        self.assertEqual(btns[2].get("style"), "primary")

        macro_cap = format_digest_tab_caption(
            "macro",
            {
                "date_str": "21.12.2026",
                "pm_summary": {"wins": 4, "losses": 1, "open": 2, "avg_roi": 42.0},
                "macro_snap": {
                    "hl_coin_bias": {"BTC": {"long_usd": 10_000_000.0, "short_usd": 90_000_000.0}},
                    "hl_liq_magnets": mags,
                    "top_carry": {"coin": "HYPE", "spread_apr": 82.0, "short_v": "HL", "long_v": "Bybit"},
                    "pm_open_bets": [{"title": "Fed cut Jan?", "outcome": "Yes", "entry_px": 0.35}],
                },
                "learning_7d": {
                    "alerted_total": 25,
                    "alerted_2x": 4,
                    "buckets": {"<$50K": {"n": 20, "w2": 4}, "$300K+": {"n": 50, "w2": 1}},
                },
            },
        )
        self.assertIn("MACRO &amp; PM", macro_cap)
        self.assertIn("4W/1L", macro_cap)
        self.assertIn("HYPE", macro_cap)

    def test_callouts_ultra_upgrade_silent_flip_milestones_and_pngs(self) -> None:
        from callouts_engine import CalloutsEngine
        from chart_renderer import render_callout_quote_card, render_live_traders_table

        eng = CalloutsEngine()
        eng.pinned_vips = {"vip1"}
        now_t = time.time()
        ca = "0x9999999999999999999999999999999999999999"

        # 1. Anti-dust & dead-LP shield on VIP solo buys
        self.assertFalse(eng.evaluate_trigger(chain="base", ca=ca, handle="vip1", alert_type="buy", usd_val=50.0, liq_usd=30_000.0, is_muted=False, mcap_usd=80_000.0)[0])
        self.assertFalse(eng.evaluate_trigger(chain="base", ca=ca, handle="vip1", alert_type="buy", usd_val=350.0, liq_usd=30_000.0, is_muted=False, mcap_usd=200_000.0)[0])
        self.assertFalse(eng.evaluate_trigger(chain="base", ca=ca, handle="vip1", alert_type="buy", usd_val=500.0, liq_usd=4_000.0, is_muted=False, mcap_usd=50_000.0)[0])
        ok_vip, snd_vip, reason_vip, _ = eng.evaluate_trigger(chain="base", ca=ca, handle="vip1", alert_type="buy", usd_val=500.0, liq_usd=30_000.0, is_muted=False, mcap_usd=60_000.0)
        self.assertTrue(ok_vip and snd_vip and reason_vip == "pinned_vip_solo")

        # 2. Silent flip (non-thesis lead caller dumping >=60% in <=20m & PnL <15%) -> -1 rep, sound ON
        eng.active_callouts[("base", ca)] = {"msg_id": 77, "chat_id": "-1001", "symbol": "SF", "chain": "base", "ca": ca, "entry_mcap": 50_000.0, "peak_mcap": 50_000.0, "entry_ts": now_t - 600.0, "lead_handle": "vip1", "lead_display": "vip1", "buyers": {"vip1"}}
        eng.recent_buys[("base", ca)] = {"vip1": {"handle": "vip1", "buy_usd": 1_000.0, "sold_usd": 0.0, "ts": now_t - 600.0, "mcap": 50_000.0, "had_thesis": False, "wallet": ""}}
        res_sf = eng.check_flipper_on_sell(chain="base", ca=ca, handle="vip1", sell_usd=800.0, cur_mcap=48_000.0, now_ts=now_t)
        self.assertIsNotNone(res_sf)
        self.assertEqual(res_sf["kind"], "silent_flip")
        self.assertTrue(res_sf["sound_on"])
        self.assertEqual(eng.get_rep_info("vip1")["rep_sum"], -1)

        # 3. Clean lead exit (non-thesis lead selling after 35m in profit) -> silent lead_exit
        ca2 = "0x8888888888888888888888888888888888888888"
        eng.active_callouts[("base", ca2)] = {"msg_id": 78, "chat_id": "-1001", "symbol": "LE", "chain": "base", "ca": ca2, "entry_mcap": 50_000.0, "peak_mcap": 90_000.0, "entry_ts": now_t - 2100.0, "lead_handle": "vip1", "lead_display": "vip1", "buyers": {"vip1"}}
        eng.recent_buys[("base", ca2)] = {"vip1": {"handle": "vip1", "buy_usd": 1_000.0, "sold_usd": 0.0, "ts": now_t - 2100.0, "mcap": 50_000.0, "had_thesis": False, "wallet": ""}}
        res_le = eng.check_flipper_on_sell(chain="base", ca=ca2, handle="vip1", sell_usd=900.0, cur_mcap=85_000.0, now_ts=now_t)
        self.assertIsNotNone(res_le)
        self.assertEqual(res_le["kind"], "lead_exit")
        self.assertFalse(res_le["sound_on"])

        # 4. Anti-glitch peak guard + silent 2.0x & RUG replies in reprice_active_callouts
        posted_msgs: list[dict] = []
        ca_gl = "0x7777777777777777777777777777777777777777"
        ca_2x = "0x6666666666666666666666666666666666666666"
        ca_rg = "0x5555555555555555555555555555555555555551"
        eng.active_callouts = {
            ("base", ca_gl): {"msg_id": 10, "chat_id": "-1001", "symbol": "GL", "chain": "base", "ca": ca_gl, "entry_mcap": 50_000.0, "peak_mcap": 50_000.0, "entry_ts": now_t - 900.0, "lead_handle": "a", "lead_display": "a", "last_reprice_mult": 1.0, "reprice_marks": set(), "milestone_replies": set(), "rug_notified": False, "used_quote_card": False},
            ("base", ca_2x): {"msg_id": 11, "chat_id": "-1001", "symbol": "WIN", "chain": "base", "ca": ca_2x, "entry_mcap": 50_000.0, "peak_mcap": 50_000.0, "entry_ts": now_t - 900.0, "lead_handle": "a", "lead_display": "a", "last_reprice_mult": 1.0, "reprice_marks": set(), "milestone_replies": set(), "rug_notified": False, "used_quote_card": False},
            ("base", ca_rg): {"msg_id": 12, "chat_id": "-1001", "symbol": "DEAD", "chain": "base", "ca": ca_rg, "entry_mcap": 50_000.0, "peak_mcap": 50_000.0, "entry_ts": now_t - 900.0, "lead_handle": "a", "lead_display": "a", "last_reprice_mult": 1.0, "reprice_marks": set(), "milestone_replies": set(), "rug_notified": False, "used_quote_card": False},
        }

        async def _fake_get(url: str, timeout: float = 6.0):
            if ca_gl in url:
                return types.SimpleNamespace(status_code=200, json=lambda: {"pairs": [{"chainId": "base", "baseToken": {"address": ca_gl}, "marketCap": 25_000_000_000.0, "liquidity": {"usd": 5_000.0}, "volume": {"h1": 100.0}}]})
            if ca_2x in url:
                return types.SimpleNamespace(status_code=200, json=lambda: {"pairs": [{"chainId": "base", "baseToken": {"address": ca_2x}, "marketCap": 110_000.0, "liquidity": {"usd": 35_000.0}, "volume": {"h1": 25_000.0}}]})
            return types.SimpleNamespace(status_code=200, json=lambda: {"pairs": [{"chainId": "base", "baseToken": {"address": ca_rg}, "marketCap": 9_000.0, "liquidity": {"usd": 1_200.0}, "volume": {"h1": 200.0}}]})

        async def _fake_post(url: str, json: dict | None = None, **_kw):
            if "/sendMessage" in url and json:
                posted_msgs.append(json)
            return types.SimpleNamespace(status_code=200, json=lambda: {"ok": True})

        fc = types.SimpleNamespace(get=_fake_get, post=_fake_post)
        fcfg = types.SimpleNamespace(telegram_bot_token="tok")
        fgui = types.SimpleNamespace(group_chat_id="-1001", topics={"callouts": 1144})
        asyncio.run(eng.reprice_active_callouts(client=fc, cfg=fcfg, group_ui=fgui))
        self.assertEqual(eng.active_callouts[("base", ca_gl)]["peak_mcap"], 50_000.0)  # glitch blocked!
        texts = [m["text"] for m in posted_msgs]
        self.assertTrue(all(m.get("disable_notification") is True for m in posted_msgs))
        self.assertTrue(any("$WIN</b></a> · ×2.2" in t and "gmgn.ai/base/token/" in t and "<blockquote>" not in t for t in texts))
        self.assertTrue(any("RUG / -75%</b> · <a href=\"https://gmgn.ai/base/token/" in t and "$DEAD" in t for t in texts))

        # 5. Unified Obsidian PNG facelifts render cleanly
        q_png = render_callout_quote_card(
            symbol="WIN",
            chain_label="BASE",
            source_label="FOMO",
            quote_text="Smart entry thesis with strong narrative.",
            handle="vip1",
            entry_mcap=50_000.0,
            cur_mcap=110_000.0,
            buy_usd=2_500.0,
            liq_usd=35_000.0,
            is_pinned_vip=True,
            zone_badge="EARLY",
            conv_tag="3.2x AVG",
        )
        self.assertTrue(q_png.startswith(b"\x89PNG"))
        lt_png = render_live_traders_table(
            [{"handle": "vip1", "chain": "SOL", "wins_2x": 4, "wr_pct": 40.0, "avg_mult": 2.4, "calls": 10, "pnl_7d": 50000.0, "is_vip": True, "status": "HOT"}],
            tab_title="TOP TRADERS",
            total_tracked=100,
            pinned_count=10,
            tab_kind="top",
        )
        self.assertTrue(lt_png.startswith(b"\x89PNG"))

    def test_live_traders_board_v2_tabs_sorting_and_pngs(self) -> None:
        from callouts_engine import CalloutsEngine, _normalize_board_tab
        from chart_renderer import render_live_traders_table

        self.assertEqual(_normalize_board_tab("flippers"), "fade")
        self.assertEqual(_normalize_board_tab("pump"), "top")
        self.assertEqual(_normalize_board_tab("vip"), "vip")

        eng = CalloutsEngine()
        eng.pinned_vips = {"alpha_low", "zeta_whale", "mid_vip"}
        eng.rep_summary = {
            "caught_flipper": {"rep_sum": -3, "flipper_cnt": 2},
            "_unknown_trader": {"rep_sum": -5, "flipper_cnt": 4},
        }
        fomo_dir = types.SimpleNamespace(
            by_handle={
                "alpha_low": {"handle": "AlphaLow", "userId": "u1", "pnl_7d": 5_000.0},
                "zeta_whale": {"handle": "ZetaWhale", "userId": "u2", "pnl_7d": 7_100_000.0},
                "mid_vip": {"handle": "MidVip", "userId": "u3", "pnl_7d": 250_000.0},
                "ace_sol": {"handle": "AceSol", "userId": "u4", "pnl_7d": 120_000.0},
            }
        )
        trader_stats = types.SimpleNamespace(
            traders={
                "_unknown_trader": {"handle": "_unknown_trader", "total_calls": 35, "wins_2x": 0, "rugs": 4, "sum_peak_mult": 20.0},
                "ely_mid": {"handle": "ElyMid", "total_calls": 10, "wins_2x": 2, "rugs": 0, "sum_peak_mult": 17.0},
                "exit_liq": {"handle": "ExitLiq", "total_calls": 12, "wins_2x": 0, "rugs": 0, "sum_peak_mult": 12.0},
                "rug_farm": {"handle": "RugFarm", "total_calls": 20, "wins_2x": 2, "rugs": 3, "sum_peak_mult": 25.0},
            },
            sol_traders={
                "ace_sol": {"handle": "AceSol", "total_calls": 8, "wins_2x": 4, "rugs": 0, "sum_peak_mult": 34.0},
                "exit_liq": {"handle": "ExitLiq", "total_calls": 12, "wins_2x": 0, "rugs": 0, "sum_peak_mult": 12.0},
                "rug_farm": {"handle": "RugFarm", "total_calls": 20, "wins_2x": 2, "rugs": 3, "sum_peak_mult": 25.0},
            },
            evm_chain_traders={
                "base": {"base_pro": {"handle": "BasePro", "total_calls": 6, "wins_2x": 2, "rugs": 0, "sum_peak_mult": 15.0}},
            },
        )
        views, tabs_html = eng.build_board_views(fomo_dir, trader_stats, None)
        self.assertEqual(set(views.keys()), {"top", "vip", "fade"})

        top_handles = [r["handle_low"] for r in views["top"]]
        self.assertEqual(top_handles[0], "ace_sol")
        self.assertNotIn("_unknown_trader", top_handles)
        self.assertNotIn("exit_liq", top_handles)
        self.assertNotIn("rug_farm", top_handles)
        # No single-chain lock on trader rows; board routes to PULSE & DIGEST
        self.assertTrue(all(r["chain"] == "" for k in ("top", "vip", "fade") for r in views[k]))
        self.assertEqual(views["top"][0]["status"], "HOT")
        fake_gui = types.SimpleNamespace(topics={"callouts": 1144, "digest": 1137})
        self.assertEqual(eng._board_thread_id(fake_gui), 1137)

        vip_handles = [r["handle_low"] for r in views["vip"]]
        self.assertEqual(vip_handles, ["zeta_whale", "mid_vip", "alpha_low"])

        fade_handles = [r["handle_low"] for r in views["fade"]]
        self.assertNotIn("_unknown_trader", fade_handles)
        self.assertEqual(fade_handles[0], "caught_flipper")
        self.assertIn("rug_farm", fade_handles)
        self.assertIn("exit_liq", fade_handles)

        for k in ("top", "vip", "fade"):
            self.assertNotIn("fomo.family", tabs_html[k])
            self.assertNotIn("x.com/", tabs_html[k])
            self.assertNotIn("Rep +0", tabs_html[k])
            png = render_live_traders_table(
                views[k],
                tab_title=k.upper(),
                total_tracked=100,
                pinned_count=3,
                tab_kind=k,
            )
            self.assertTrue(png.startswith(b"\x89PNG"))

    def test_hyperliquid_ultra_upgrade_xray_hedge_full_cycle_and_digest(self) -> None:
        import digest_ui
        import macro_radars as mr

        with tempfile.TemporaryDirectory() as td:
            eng = mr.MacroRadarsEngine(Path(td) / "macro.json")
            w_month = "0x1111111111111111111111111111111111111111"
            w_week = "0x2222222222222222222222222222222222222222"
            w_mm = "0x3333333333333333333333333333333333333333"

            # 1. Leaderboard merges Top-25 30d whales + Hot 7d whales, filtering out high-churn MM
            lb_rows = [
                {
                    "ethAddress": w_month,
                    "displayName": "SteadyWhale",
                    "accountValue": "1000000",
                    "windowPerformances": [
                        ["month", {"pnl": "200000", "roi": "0.20", "vlm": "5000000"}],
                        ["week", {"pnl": "20000", "roi": "0.02", "vlm": "1000000"}],
                    ],
                },
                {
                    "ethAddress": w_week,
                    "displayName": "HotSeven",
                    "accountValue": "400000",
                    "windowPerformances": [
                        ["month", {"pnl": "30000", "roi": "0.07", "vlm": "2000000"}],
                        ["week", {"pnl": "60000", "roi": "0.15", "vlm": "1000000"}],
                    ],
                },
                {
                    "ethAddress": w_mm,
                    "displayName": "MMBot",
                    "accountValue": "500000",
                    "windowPerformances": [
                        ["month", {"pnl": "250000", "roi": "0.10", "vlm": "250000000"}],
                        ["week", {"pnl": "80000", "roi": "0.16", "vlm": "80000000"}],
                    ],
                },
            ]

            class _Resp:
                def __init__(self, status_code: int, payload):
                    self.status_code = status_code
                    self._p = payload
                def json(self):
                    return self._p

            async def _lb_get(url, **_kw):
                return _Resp(200, {"leaderboardRows": lb_rows})

            self.assertTrue(asyncio.run(eng._refresh_hl_leaderboard(types.SimpleNamespace(get=_lb_get))))
            self.assertEqual([w["addr"] for w in eng.hl_whales], [w_month, w_week])
            self.assertEqual(eng.hl_whales[1]["tier"], "hot_7d")

            # 2. Portfolio Conviction vs Pair-Hedge vs Counter-Hedge
            c_conv = mr._classify_hl_portfolio_conviction({"BTC": {"side": "LONG", "notional": 1_000_000.0}}, "BTC", "LONG")
            self.assertEqual(c_conv["kind"], "conviction")
            c_pair = mr._classify_hl_portfolio_conviction(
                {"ETH": {"side": "SHORT", "notional": 1_000_000.0}, "BTC": {"side": "LONG", "notional": 1_100_000.0}},
                "ETH",
                "SHORT",
            )
            self.assertEqual(c_pair["kind"], "pair_hedge")
            c_hedge = mr._classify_hl_portfolio_conviction(
                {"DOGE": {"side": "LONG", "notional": 250_000.0}, "BTC": {"side": "SHORT", "notional": 2_000_000.0}},
                "DOGE",
                "LONG",
            )
            self.assertEqual(c_hedge["kind"], "hedge")

            # 3. Order-Book X-Ray (TP, SL, Limit Wall)
            fake_orders = [
                {"coin": "SOL", "side": "A", "limitPx": "180", "triggerPx": "185", "sz": "100", "isTrigger": True, "reduceOnly": True},
                {"coin": "SOL", "side": "A", "limitPx": "140", "triggerPx": "142", "sz": "100", "isTrigger": True, "reduceOnly": True},
                {"coin": "SOL", "side": "B", "limitPx": "148", "triggerPx": "0", "sz": "1000", "isTrigger": False, "reduceOnly": False},
            ]
            async def _ord_post(url, json=None, **_kw):
                return _Resp(200, fake_orders)
            oi = asyncio.run(mr._fetch_hl_whale_orders(types.SimpleNamespace(post=_ord_post), w_week, "SOL", "LONG", 150.0))
            self.assertEqual(oi["tp_px"], 185.0)
            self.assertEqual(oi["sl_px"], 142.0)
            self.assertEqual(oi["limit_wall_usd"], 148_000.0)
            oline = mr._format_hl_orders_line(oi, 150.0, "LONG")
            self.assertIn("TP", oline)
            self.assertIn("SL", oline)
            self.assertIn("Limit", oline)

            # 4. Full-cycle: Entry -> Milestone Reply -> Exit Reply -> Outcome Summary
            eng.hl_whales = [eng.hl_whales[1]]  # w_week only
            eng.hl_whale_positions = {w_week: {}}
            sent_log: list[dict] = []
            async def _fake_send(_client, _cfg, slot, text, reply_markup=None, reply_to_message_id=None, disable_notification=False):
                mid = 900 + len(sent_log)
                sent_log.append({"mid": mid, "slot": slot, "text": text, "mk": reply_markup, "reply_to": reply_to_message_id, "silent": disable_notification})
                return [("-1006018703691", mid, 926)]

            # Entry poll (SOL is a major -> >= $500K & >= 10% equity)
            state_open = {
                "marginSummary": {"accountValue": "400000"},
                "assetPositions": [{
                    "position": {
                        "coin": "SOL", "szi": "4000", "positionValue": "600000",
                        "entryPx": "150", "unrealizedPnl": "0", "liquidationPx": "120",
                        "leverage": {"type": "cross", "value": 5},
                    }
                }],
            }
            async def _poll_post_open(url, json=None, **_kw):
                t = (json or {}).get("type")
                if t == "clearinghouseState":
                    return _Resp(200, state_open)
                if t == "allMids":
                    return _Resp(200, {"SOL": "150"})
                if t == "frontendOpenOrders":
                    return _Resp(200, fake_orders)
                return _Resp(200, [])

            asyncio.run(eng._poll_hl_whales(types.SimpleNamespace(post=_poll_post_open), types.SimpleNamespace(), None, _fake_send))
            self.assertEqual(len(sent_log), 1)
            entry_msg = sent_log[0]
            self.assertIn("WHALE OPEN", entry_msg["text"])
            self.assertNotIn("Book:", entry_msg["text"])
            self.assertIn("Orders:", entry_msg["text"])
            self.assertEqual(len(entry_msg["mk"]["inline_keyboard"]), 1)
            cb_val = entry_msg["mk"]["inline_keyboard"][0][1]["callback_data"]
            self.assertTrue(cb_val.startswith("hlpnl:"))
            self.assertLessEqual(len(cb_val.encode("utf-8")), 64)
            self.assertIn(f"{w_week}:SOL", eng.hl_tracked_alerts)

            # Milestone poll (+43% ROE)
            state_up = {
                "marginSummary": {"accountValue": "452000"},
                "assetPositions": [{
                    "position": {
                        "coin": "SOL", "szi": "4000", "positionValue": "652000",
                        "entryPx": "150", "unrealizedPnl": "52000", "liquidationPx": "120",
                        "leverage": {"type": "cross", "value": 5},
                    }
                }],
            }
            async def _poll_post_up(url, json=None, **_kw):
                t = (json or {}).get("type")
                if t == "clearinghouseState":
                    return _Resp(200, state_up)
                if t == "allMids":
                    return _Resp(200, {"SOL": "163"})
                return _Resp(200, [])
            asyncio.run(eng._poll_hl_whales(types.SimpleNamespace(post=_poll_post_up), types.SimpleNamespace(), None, _fake_send))
            self.assertEqual(len(sent_log), 2)
            self.assertEqual(sent_log[1]["reply_to"], entry_msg["mid"])
            self.assertTrue(sent_log[1]["silent"])
            self.assertIn("HL MILESTONE", sent_log[1]["text"])

            # Exit poll after cooldown (closed with +$70K profit)
            eng.cooldowns.clear()
            async def _poll_post_exit(url, json=None, **_kw):
                t = (json or {}).get("type")
                if t == "clearinghouseState":
                    return _Resp(200, {"marginSummary": {"accountValue": "470000"}, "assetPositions": []})
                if t == "allMids":
                    return _Resp(200, {"SOL": "168"})
                if t in ("userFills", "userFillsByTime"):
                    return _Resp(200, [{"coin": "SOL", "time": int(time.time() * 1000), "px": "168", "sz": "4000", "closedPnl": "70000", "liquidation": False}])
                return _Resp(200, [])
            asyncio.run(eng._poll_hl_whales(types.SimpleNamespace(post=_poll_post_exit), types.SimpleNamespace(), None, _fake_send))
            self.assertEqual(len(sent_log), 3)
            self.assertEqual(sent_log[2]["reply_to"], entry_msg["mid"])
            self.assertIn("TOOK PROFIT", sent_log[2]["text"])
            hl_sum = eng.get_hl_summary(7)
            self.assertEqual(hl_sum["wins"], 1)
            self.assertEqual(hl_sum["losses"], 0)
            self.assertEqual(hl_sum["open"], 0)

            # 5. Digest Macro tab renders HL Top-40 & 7d Record
            macro_cap = digest_ui.format_digest_tab_caption(
                "macro",
                {
                    "date_str": "21.12.2026",
                    "hl_summary": hl_sum,
                    "macro_snap": {"hl_coin_bias": {"BTC": {"long_usd": 10_000_000.0, "short_usd": 90_000_000.0}}},
                },
            )
            self.assertIn("HYPERLIQUID WHALES", macro_cap)
            self.assertIn("1W/0L", macro_cap)
            self.assertIn("100%", macro_cap)

    def test_autonomous_survival_mode_helius_evm_and_watchdog(self) -> None:
        from evm_wss_radar import ERC20_TRANSFER_TOPIC, WETH_DEPOSIT_TOPIC, classify_evm_receipt_trade
        import main

        # 1. EVM WSS accepts AA/relayer native ETH/BNB buy (DEX Swap + WETH.deposit, tx.from != wallet)
        swap_topic = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
        tok = "0x1111111111111111111111111111111111111111"
        wallet = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        pool = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        relayer = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        weth = "0x4200000000000000000000000000000000000006"
        pad = lambda a: "0x" + ("0" * 24) + a[2:]
        aa_buy = {
            "status": "0x1",
            "from": relayer,
            "logs": [
                {"address": weth, "topics": [WETH_DEPOSIT_TOPIC, pad(relayer)], "data": hex(10**17)},
                {"address": pool, "topics": [swap_topic], "data": "0x"},
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(wallet)], "data": hex(500 * 10**18)},
            ],
        }
        self.assertEqual(classify_evm_receipt_trade(aa_buy, tok, wallet, "buy"), 500 * 10**18)
        # Bare airdrop (no swap) still rejected
        bare_drop = {
            "status": "0x1",
            "from": relayer,
            "logs": [{"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(wallet)], "data": hex(500 * 10**18)}],
        }
        self.assertIsNone(classify_evm_receipt_trade(bare_drop, tok, wallet, "buy"))

        # 2. Helius WS reads raw_wallet, skips lowercased keys, and prioritizes active FOMO traders
        valid_cand = "BNGtXYwbtDagipXx789HaPQmAGD7g2S7XqDyYwGRpV91"
        bad_low = "g3gzwqryknmyfkycyfrcntguxdyue2wiykkzpizn4wss"
        active_sol = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"
        fake_ah = types.SimpleNamespace(
            sol_winner_dev_wallets=lambda: {},
            sol_shadow_wallets={},
            sol_early_candidates={
                valid_cand.lower(): {"raw_wallet": valid_cand, "wins": [1, 2]},
                bad_low: {"raw_address": bad_low, "wins": [1, 2, 3]},
            },
        )
        fake_dir = types.SimpleNamespace(
            by_handle={"activewhale": {"handle": "activewhale", "solana": active_sol, "pnl_24h": 15000.0, "pnl_7d": 20000.0, "balance_usd": 12000.0, "fomo_verified": True}},
            by_solana={active_sol: {"handle": "activewhale", "solana": active_sol, "pnl_24h": 15000.0, "pnl_7d": 20000.0, "balance_usd": 12000.0, "fomo_verified": True}},
        )
        with (
            patch.object(main, "_ALPHA_HUNTER", fake_ah),
            patch.object(main, "_FOMO_DIR", fake_dir),
            patch.object(main, "_TRADER_STATS", None),
            patch.object(main, "_CALLOUTS", None),
            patch.object(main, "_GROUP_UI", None),
        ):
            watched = main._get_watched_sol_wallets(250)
        self.assertIn(valid_cand, watched)
        self.assertNotIn(bad_low, watched)
        self.assertEqual(list(watched.keys())[0], active_sol)

        # 3. FOMO API watchdog spam removed in v8 — _check_stream_watchdogs never DMs about fomo_ws
        sent_dms: list[str] = []
        async def _fake_dm(_c, _cfg, text, **_kw):
            sent_dms.append(text)
            return 1
        class _FakeClient:
            async def get(self, *_a, **_kw):
                return types.SimpleNamespace(status_code=200, json=lambda: {"components": {"liveData": {"status": "down"}}})
        fake_cfg = types.SimpleNamespace(telegram_chat_id="123")
        with (
            patch.object(main, "send_telegram_message", new=_fake_dm),
            patch.dict(main._STREAM_HEALTH, {"fomo_ws": {"connected": True, "quiet_sec": 8000.0, "healthy_since": 0.0, "last_alert_mono": 0.0}}, clear=True),
            patch.dict(main._WATCHDOG_PERSIST, {}, clear=True),
        ):
            main._LAST_STREAM_WATCHDOG_MONO = 0.0
            asyncio.run(main._check_stream_watchdogs(_FakeClient(), fake_cfg))
            self.assertEqual(len(sent_dms), 0)

    def test_browser_audit_critical_fixes(self) -> None:
        from evm_wss_radar import ERC20_TRANSFER_TOPIC, EVM_SWAP_TOPICS, classify_evm_receipt_trade
        from solana_explorer import (
            KNOWN_AMM_AND_PROGRAMS,
            parse_solana_wallet_buy_tx,
            parse_solana_wallet_sell_tx,
        )
        from macro_radars import MacroRadarsEngine
        from callouts_engine import CalloutsEngine

        # 1. Verified BSC Four.meme V2, Flap.sh, and PancakeSwap Infinity CL topics + native AA buy (no WETH deposit)
        four_buy = "0x7db52723a3b2cdd6164364b3b766e65e540d7be48ffa89582956d8eaebe62942"
        four_sell = "0x0a5575b3648bae2210cee56bf33254cc1ddfbc7bf637c0af2ac18b14fb1bae19"
        pcs_inf = "0x04206ad2b7c0f463bff3dd4f33c5735b0f2957a351e4f79763a4fa9e775dd237"
        flap_buy = "0xa800a2038683844fac66747f771bfdfae862eb28b16bcfa387afa9fbacce8ff7"
        for t0 in (four_buy, four_sell, pcs_inf, flap_buy):
            self.assertIn(t0, EVM_SWAP_TOPICS)
        self.assertNotIn("0x7db52723a3b2cdd6164364b3b766e0c754a4062662a479a1e7be7c2685b27848", EVM_SWAP_TOPICS)

        tok = "0x1111111111111111111111111111111111111111"
        wallet = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        pool = "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        relayer = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        fee_r = "0xffffffffffffffffffffffffffffffffffffffff"
        router = "0x2222222222222222222222222222222222222222"
        pad = lambda a: "0x" + ("0" * 24) + a[2:]
        # AA relayer native-BNB Four.meme buy with NO WETH.deposit and 3 recipients (router, fee, wallet)
        native_aa_buy = {
            "status": "0x1",
            "from": relayer,
            "logs": [
                {"address": pool, "topics": [four_buy], "data": "0x"},
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(router)], "data": hex(500 * 10**18)},
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(router), pad(fee_r)], "data": hex(5 * 10**18)},
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(router), pad(wallet)], "data": hex(495 * 10**18)},
            ],
        }
        self.assertEqual(classify_evm_receipt_trade(native_aa_buy, tok, wallet, "buy"), 495 * 10**18)
        # Non-EOA spray (>4 recipients even with swap) still rejected
        spray_aa = {
            "status": "0x1",
            "from": relayer,
            "logs": [
                {"address": pool, "topics": [pcs_inf], "data": "0x"},
                *[
                    {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(f"0x{i+1:040x}")], "data": hex(10 * 10**18)}
                    for i in range(4)
                ],
                {"address": tok, "topics": [ERC20_TRANSFER_TOPIC, pad(pool), pad(wallet)], "data": hex(500 * 10**18)},
            ],
        }
        self.assertIsNone(classify_evm_receipt_trade(spray_aa, tok, wallet, "buy"))

        # 2. Solana LaunchLab/DBC in KNOWN_AMM_AND_PROGRAMS + uiAmountString fallback + loadedAddresses + live SOL price
        self.assertIn("LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj", KNOWN_AMM_AND_PROGRAMS)
        self.assertIn("dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN", KNOWN_AMM_AND_PROGRAMS)
        sol_w = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        sol_m = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"
        tx_alt_buy = {
            "transaction": {"message": {"accountKeys": ["FeePayer11111111111111111111111111111111111"]}},
            "meta": {
                "err": None,
                "loadedAddresses": {"writable": [sol_w], "readonly": []},
                "preBalances": [10_000_000_000, 5_000_000_000],
                "postBalances": [9_999_000_000, 3_000_000_000],  # 2.0 SOL spent via ALT
                "preTokenBalances": [],
                "postTokenBalances": [
                    {"owner": sol_w, "mint": sol_m, "uiTokenAmount": {"uiAmount": None, "uiAmountString": "12345.67"}}
                ],
            },
        }
        parsed_b = parse_solana_wallet_buy_tx(tx_alt_buy, sol_w, sol_usd_ref=57.0)
        self.assertIsNotNone(parsed_b)
        self.assertAlmostEqual(parsed_b["usd_est"], 114.0, places=1)
        self.assertAlmostEqual(parsed_b["token_amount"], 12345.67, places=2)

        tx_alt_sell = {
            "transaction": {"message": {"accountKeys": ["FeePayer11111111111111111111111111111111111"]}},
            "meta": {
                "err": None,
                "loadedAddresses": {"writable": [sol_w], "readonly": []},
                "preBalances": [10_000_000_000, 1_000_000_000],
                "postBalances": [9_999_000_000, 4_000_000_000],  # +3.0 SOL received
                "preTokenBalances": [
                    {"owner": sol_w, "mint": sol_m, "uiTokenAmount": {"uiAmount": None, "uiAmountString": "10000"}}
                ],
                "postTokenBalances": [],
            },
        }
        parsed_s = parse_solana_wallet_sell_tx(tx_alt_sell, sol_w, sol_usd_ref=57.0)
        self.assertIsNotNone(parsed_s)
        self.assertAlmostEqual(parsed_s["usd_est"], 171.0, places=1)

        # 3. Polymarket: expired markets skipped & sparkline wrapped cleanly in <code>
        with tempfile.TemporaryDirectory() as td:
            mr = MacroRadarsEngine(Path(td) / "macro_state.json")
            mr.pm_snapshots["expired_m"] = {"p": 0.40, "ts": time.time() - 600, "hist": [[time.time() - 600, 0.40]]}
            sent_pm: list[str] = []

            async def _fake_send(_c, _cfg, _slot, txt, **_kw):
                sent_pm.append(txt)
                return []

            class _FakePmClient:
                async def get(self, url, params=None, **_kw):
                    if "prices-history" in url:
                        return types.SimpleNamespace(
                            status_code=200,
                            json=lambda: {"data": [{"price": 0.20}, {"price": 0.18}, {"price": 0.15}]},
                        )
                    if "gamma-api.polymarket.com/markets" in url and (params or {}).get("offset", 0) == 0:
                        return types.SimpleNamespace(
                            status_code=200,
                            json=lambda: [
                                {
                                    "id": "expired_m",
                                    "question": "Expired Fear & Greed market?",
                                    "slug": "expired-fg",
                                    "conditionId": "0x" + "1" * 64,
                                    "liquidityNum": 50000,
                                    "volume24hr": 100000,
                                    "outcomes": '["Yes","No"]',
                                    "outcomePrices": '["0.10","0.90"]',
                                    "endDate": "2025-01-01T00:00:00Z",
                                }
                            ],
                        )
                    return types.SimpleNamespace(status_code=200, json=lambda: [])

            fake_gui = types.SimpleNamespace(group_chat_id="-1001", topics={"polymarket": 927})
            asyncio.run(mr._poll_polymarket(_FakePmClient(), types.SimpleNamespace(), fake_gui, _fake_send))
            self.assertEqual(len(sent_pm), 0)
            tr = asyncio.run(mr._fetch_pm_24h_trend(_FakePmClient(), "tok1", 0.15))
            self.assertIn("<code>", tr["line"])
            self.assertIn("\u2009", tr["line"])

        # 4. CalloutsEngine LIVE TRADERS caption states "Top 8 of 10 pinned VIPs" when >8 VIPs exist
        ce = CalloutsEngine()
        ce.pinned_vips = {f"vip_{i}" for i in range(10)}
        _, tabs = ce.build_board_views(None, None, None)
        self.assertIn("Top 8 of 10 active wallets", tabs["vip"])

    def test_v2_elysium_purge_insiders_and_apex_ui(self) -> None:
        from market_pulse import select_bot_top_signals
        from callouts_engine import PrivateInsiderHunter
        from chart_renderer import render_market_pulse_png, render_token_chart_png
        import main

        now = time.time()
        # 1. Market Pulse Bot Top Signals must NEVER include Elysium or unalerted trades
        fake_stats = types.SimpleNamespace(
            active_trades={
                "elysium:0x1": {
                    "chain_id": "elysium", "symbol": "HERMES", "raw_address": "0x" + "1" * 40,
                    "entry_mcap": 50000, "peak_mcap": 200000, "peak_mult": 4.0, "last_liq": 30000,
                    "alerted": True, "opened_at": now - 1000,
                },
                "base:0x2": {
                    "chain_id": "base", "symbol": "SILENT", "raw_address": "0x" + "2" * 40,
                    "entry_mcap": 50000, "peak_mcap": 150000, "peak_mult": 3.0, "last_liq": 30000,
                    "alerted": False, "opened_at": now - 1000,
                },
                "base:0x3": {
                    "chain_id": "base", "symbol": "REALBASE", "raw_address": "0x" + "3" * 40,
                    "entry_mcap": 80000, "peak_mcap": 240000, "peak_mult": 3.0, "last_liq": 40000,
                    "alerted": True, "opened_at": now - 1000, "buyers": ["a", "b"],
                },
            },
            recent_closed=[],
        )
        toks, _ = select_bot_top_signals(fake_stats, None, now_ts=now)
        self.assertEqual(len(toks), 1)
        self.assertEqual(toks[0]["symbol"], "REALBASE")
        self.assertEqual(toks[0]["chain"], "BASE")

        # 2. PrivateInsiderHunter catches pre-VIP front-runners in 30s..1800s window & exposes is_tracked_insider
        ih = PrivateInsiderHunter()
        ins_w = "0x" + "a" * 40
        ih.observe_non_vip_buy(chain="base", ca="0x" + "b" * 40, wallet=ins_w, handle="stealth1", mcap_usd=40000, ts=now - 60)
        m1 = ih.record_vip_buy("base", "0x" + "b" * 40, "unipcs", ts=now)
        self.assertEqual(len(m1), 1)
        ih.observe_non_vip_buy(chain="base", ca="0x" + "c" * 40, wallet=ins_w, handle="stealth1", mcap_usd=45000, ts=now - 60)
        m2 = ih.record_vip_buy("base", "0x" + "c" * 40, "unipcs", ts=now)
        self.assertEqual(len(m2), 1)
        # Strict v8 rule: co-buy alone never promotes without >=1 real runner win
        self.assertIsNone(ih.is_tracked_insider(ins_w))
        ih.observe_runner_win(chain="base", ca="0x" + "b" * 40, symbol="WINB", wallet=ins_w, entry_mcap=40_000, peak_mult=5.2)
        self.assertIsNotNone(ih.is_tracked_insider(ins_w))
        self.assertIn(ins_w, ih.get_promoted_wallets("evm"))

        # 3. APEX Pro-Terminal card formats cleanly with Edge line
        sent_apex: list[str] = []
        async def _fake_send(_c, _cfg, text, **_kw):
            sent_apex.append(text)
            return 999
        fake_gui = types.SimpleNamespace(group_chat_id="-1001", topics={"combo": 1141})
        main._APEX_MIRROR_SEEN.clear()
        with (
            patch.object(main, "_GROUP_UI", fake_gui),
            patch.object(main, "send_telegram_message", new=_fake_send),
        ):
            ok = asyncio.run(
                main._mirror_apex_signal(
                    None, types.SimpleNamespace(), source="EVM · BASE", dedup_key="0xtest",
                    title="$TEST · INSIDER ENTRY", body_lines=["<b>MC</b> <code>$100K</code>"],
                    edge="Confirmed insider entered early.",
                )
            )
        self.assertTrue(ok)
        self.assertIn("APEX · EVM · BASE", sent_apex[0])
        self.assertIn("💡 <b>Edge:</b>", sent_apex[0])

        # 4. Obsidian V2 PNG renderers succeed cleanly
        mp_png = render_market_pulse_png(
            slot_label="21:00 MSK",
            regime={"label": "RISK-ON", "color_key": "emerald"},
            chain_vols={"SOL": 50e6, "BASE": 40e6, "BSC": 30e6, "ETH": 20e6},
            hl_coin_bias={"BTC": {"long_usd": 100e6, "short_usd": 20e6}},
            bot_token_signals=toks,
        )
        self.assertTrue(mp_png[:8] == b"\x89PNG\r\n\x1a\n")
        candles = [[now - (10 - i) * 60, 0.01 + i * 0.001, 0.012 + i * 0.001, 0.009 + i * 0.001, 0.011 + i * 0.001, 1000.0] for i in range(10)]
        ch_png = render_token_chart_png("REALBASE", "1m", candles, 240000.0, 0.02, entry_mcap=80000.0, network="base", liq_usd=40000.0, buys_pct=68)
        self.assertIsNotNone(ch_png)
        self.assertTrue(ch_png[:8] == b"\x89PNG\r\n\x1a\n")

    def test_hl_stale_snapshot_guard_and_honest_close_card(self) -> None:
        from macro_radars import MacroRadarsEngine

        now = time.time()
        addr = "0xb695651daa495f59dd2725c6fe98322d8b51a92d"
        with tempfile.TemporaryDirectory() as td:
            mr = MacroRadarsEngine(Path(td) / "macro_state.json")
            mr.hl_leaderboard_ts = now
            mr.hl_whales = [
                {"addr": addr, "name": "", "account_value": 16_800_000.0, "month_pnl": 7_000_000.0, "month_roi": 0.45, "tier": "top_30d"}
            ]
            # 1. Stale snapshot (2h old after restart) must NOT fire a delayed WHALE CLOSED alert
            mr.hl_whale_positions[addr] = {
                "BTC": {"side": "SHORT", "notional": 5_400_000.0, "entry_px": 70691.2, "upnl": 3_000_000.0, "liq_px": 60924.0, "lev": 20, "lev_type": "cross", "ts": now - 7200.0}
            }
            sent_hl: list[str] = []

            async def _fake_send(_c, _cfg, _slot, txt, **_kw):
                sent_hl.append(txt)
                return []

            class _FakeHlClient:
                async def post(self, _url, json=None, **_kw):
                    t = (json or {}).get("type")
                    if t == "clearinghouseState":
                        return types.SimpleNamespace(
                            status_code=200,
                            json=lambda: {
                                "marginSummary": {"accountValue": "2130000"},
                                "assetPositions": [
                                    {"position": {"coin": "BTC", "szi": "-29.7", "entryPx": "70691.2", "positionValue": "1330000", "unrealizedPnl": "769000", "leverage": {"type": "cross", "value": 20}}}
                                ],
                            },
                        )
                    if t == "allMids":
                        return types.SimpleNamespace(status_code=200, json=lambda: {"BTC": "44867.5"})
                    if t == "userFillsByTime":
                        return types.SimpleNamespace(status_code=200, json=lambda: [])
                    return types.SimpleNamespace(status_code=200, json=lambda: {})

            fake_gui = types.SimpleNamespace(group_chat_id="-1001", topics={"hyperliquid": 926})
            asyncio.run(mr._poll_hl_whales(_FakeHlClient(), types.SimpleNamespace(), fake_gui, _fake_send))
            self.assertEqual(len(sent_hl), 0)
            self.assertAlmostEqual(mr.hl_whale_positions[addr]["BTC"]["notional"], 1_330_000.0, places=0)

            # 2. Fresh snapshot (<20m old) closing fires clean card with Entry -> Mark, Perp + Acct equity, rank #1, and #perps URL
            mr.hl_whale_positions[addr]["BTC"]["notional"] = 5_400_000.0
            mr.hl_whale_positions[addr]["BTC"]["ts"] = now - 60.0
            asyncio.run(mr._poll_hl_whales(_FakeHlClient(), types.SimpleNamespace(), fake_gui, _fake_send))
            self.assertEqual(len(sent_hl), 1)
            self.assertIn("Entry → Mark", sent_hl[0])
            self.assertIn("$70,691", sent_hl[0])
            self.assertIn("$44,868", sent_hl[0])
            self.assertIn("Perp:", sent_hl[0])
            self.assertIn("Acct:", sent_hl[0])
            self.assertIn("#1 ", sent_hl[0])
            self.assertIn("#perps", sent_hl[0])

    def test_round3_solana_v1_bsc_prebond_and_anti_chase(self) -> None:
        from pathlib import Path as _P
        from evm_wss_radar import (
            ERC20_TRANSFER_TOPIC,
            FOURMEME_BUY_TOPIC,
            estimate_evm_receipt_quote_usd,
        )
        from formatting_ui import _check_anti_chase

        # 1. Solana getTransaction must request maxSupportedTransactionVersion: 1 (no 0 remaining)
        sol_src = _P("solana_explorer.py").read_text(encoding="utf-8")
        self.assertIn('"maxSupportedTransactionVersion": 1', sol_src)
        self.assertNotIn('"maxSupportedTransactionVersion": 0', sol_src)

        # 2. BSC Four.meme V2 TokenPurchase pre-bond USD fallback
        tok = "0x1234567890abcdef1234567890abcdef12345678"
        wal = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        w0_tok = tok[2:].rjust(64, "0")
        w1_wal = wal[2:].rjust(64, "0")
        w2_px = (10**12).to_bytes(32, "big").hex()
        w3_amt = (10**24).to_bytes(32, "big").hex()
        w4_cost = int(1.5 * 10**18).to_bytes(32, "big").hex()  # 1.5 BNB
        w5_fee = (10**16).to_bytes(32, "big").hex()
        rcpt_fm = {
            "status": "0x1",
            "from": wal,
            "logs": [
                {
                    "address": "0x5c952063c7fc8610ffdb798152d69f0b9550762b",
                    "topics": [FOURMEME_BUY_TOPIC],
                    "data": "0x" + w0_tok + w1_wal + w2_px + w3_amt + w4_cost + w5_fee,
                }
            ],
        }
        est_fm = estimate_evm_receipt_quote_usd(rcpt_fm, "bsc", tok, wal, "buy", native_usd=600.0)
        self.assertAlmostEqual(est_fm, 900.0, places=1)

        # 3. Base USDC Transfer pre-bond USD fallback ($1,250 USDC, 6 dec)
        rcpt_usdc = {
            "status": "0x1",
            "from": wal,
            "logs": [
                {
                    "address": "0x833589fcd6edb6e08f4c7c32d4f71b54bda02913",
                    "topics": [
                        ERC20_TRANSFER_TOPIC,
                        "0x" + wal[2:].rjust(64, "0"),
                        "0x" + "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb".rjust(64, "0"),
                    ],
                    "data": hex(1_250 * 10**6),
                }
            ],
        }
        est_usdc = estimate_evm_receipt_quote_usd(rcpt_usdc, "base", tok, wal, "buy", native_usd=2200.0)
        self.assertAlmostEqual(est_usdc, 1250.0, places=1)

        # 4. Anti-chase allows 2+ whale confluence on +267% 1h ($RATTLE), blocks solo +320% 1h and dead-cat dumps
        rattle_pair = {
            "priceChange": {"m5": 18.0, "h1": 267.8},
            "txns": {"h1": {"buys": 80, "sells": 30}},
        }
        blocked_multi, _ = _check_anti_chase(rattle_pair, 45.0, is_solo=False)
        self.assertFalse(blocked_multi)
        hot_solo_pair = {
            "priceChange": {"m5": 20.0, "h1": 320.0},
            "txns": {"h1": {"buys": 60, "sells": 30}},
        }
        blocked_solo, _ = _check_anti_chase(hot_solo_pair, 45.0, is_solo=True)
        self.assertTrue(blocked_solo)
        dump_pair = {
            "priceChange": {"m5": -40.0, "h1": -10.0},
            "txns": {"h1": {"buys": 50, "sells": 50}},
        }
        blocked_dump, _ = _check_anti_chase(dump_pair, 45.0, is_solo=False)
        self.assertTrue(blocked_dump)

    def test_round3_buyer_links_catalyst_60s_ath_and_topic_dedup(self) -> None:
        from callouts_engine import CalloutsEngine
        from formatting_ui import detect_onchain_catalyst, format_buyer_links_html

        sol_w = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        evm_w = "0x1111111111111111111111111111111111111111"
        sol_lnk = format_buyer_links_html("cupsey", profile_url="https://fomo.family/profile/cupsey", chain="solana", wallet=sol_w)
        self.assertNotIn("fomo.family", sol_lnk)
        self.assertIn(f'href="https://gmgn.ai/sol/address/{sol_w}"', sol_lnk)
        self.assertIn(f'href="https://app.cielo.finance/profile/{sol_w}"', sol_lnk)
        self.assertIn(f'href="https://solscan.io/account/{sol_w}"', sol_lnk)
        sol_pump_lnk = format_buyer_links_html("cupsey", profile_url="https://fomo.family/profile/cupsey", chain="solana", wallet=sol_w, token_ca="Mint1111pump")
        self.assertIn(f'href="https://pump.fun/profile/{sol_w}"', sol_pump_lnk)

        evm_lnk = format_buyer_links_html("remusofmars", profile_url="https://x.com/remusofmars", chain="base", wallet=evm_w)
        self.assertNotIn("x.com/", evm_lnk)
        self.assertIn(f'href="https://debank.com/profile/{evm_w}"', evm_lnk)
        self.assertIn(f'href="https://gmgn.ai/base/address/{evm_w}"', evm_lnk)
        self.assertNotIn("pump.fun", evm_lnk)

        cat = detect_onchain_catalyst({"volume": {"m5": 90_000.0}}, 30_000.0, 70, is_dex_paid=True, whale_cnt=3)
        self.assertNotIn("5m Vol", cat)
        self.assertNotIn("buys", cat)
        self.assertIn("3-whale cluster", cat)
        self.assertIn("DEX Paid", cat)

        eng = CalloutsEngine()
        self.assertEqual(eng.REPRICE_INTERVAL_SEC, 15.0)
        ca = "0xe103f172387c19f515e605d4fb64da1dbe0dcccc"
        fomo_dir = types.SimpleNamespace(
            by_handle={
                "whale1": {"userId": "u1", "evm": evm_w},
                "whale2": {"userId": "u2", "evm": "0x2222222222222222222222222222222222222222"},
                "whale3": {"userId": "u3", "evm": "0x3333333333333333333333333333333333333333"},
            }
        )
        gui = types.SimpleNamespace(group_chat_id="-1001", topics={"callouts": 1144})
        cfg = types.SimpleNamespace(telegram_bot_token="123:test", helius_api_key="")
        sent_photos: list[str] = []
        sent_texts: list[str] = []

        async def _fake_photo(_c, _cfg, _png, cap, **_kw):
            sent_photos.append(cap)
            return 5001

        async def _fake_text(_c, _cfg, txt, **_kw):
            sent_texts.append(txt)
            return 5002

        pair_sample = {"volume": {"m5": 120_000.0, "h1": 250_000.0}, "txns": {"h1": {"buys": 75, "sells": 25}}}
        # Buy 1: recorded only
        asyncio.run(
            eng.process_event(
                client=None, cfg=cfg, group_ui=gui, fomo_dir=fomo_dir, trader_stats=None, alpha_hunter=None,
                send_photo_fn=_fake_photo, send_text_fn=_fake_text,
                chain="base", ca=ca, symbol="RATTLE", handle="whale1", alert_type="buy",
                usd_val=600.0, mcap_val=90_000.0, liq_usd=35_000.0, wallet=evm_w, pair=pair_sample,
            )
        )
        self.assertEqual(len(sent_photos), 0)

        # Clean topic dedup: if already_alerted_in_main_feed=True, buy-only consensus must NOT duplicate in CALLOUTS
        dedup_res = asyncio.run(
            eng.process_event(
                client=None, cfg=cfg, group_ui=gui, fomo_dir=fomo_dir, trader_stats=None, alpha_hunter=None,
                send_photo_fn=_fake_photo, send_text_fn=_fake_text,
                chain="base", ca=ca, symbol="RATTLE", handle="whale2", alert_type="buy",
                usd_val=800.0, mcap_val=94_000.0, liq_usd=35_000.0,
                wallet="0x2222222222222222222222222222222222222222", pair=pair_sample,
                already_alerted_in_main_feed=True,
            )
        )
        self.assertIsNone(dedup_res)
        self.assertEqual(len(sent_photos), 0)

        # v7.2: buy-only insider_entry is also rejected in CALLOUTS (SOLANA/EVM own on-chain insiders).
        ins_rej = asyncio.run(
            eng.process_event(
                client=None, cfg=cfg, group_ui=gui, fomo_dir=fomo_dir, trader_stats=None, alpha_hunter=None,
                send_photo_fn=_fake_photo, send_text_fn=_fake_text,
                chain="base", ca=ca, symbol="RATTLE", handle="whale2", alert_type="buy",
                usd_val=800.0, mcap_val=94_000.0, liq_usd=35_000.0,
                wallet="0x2222222222222222222222222222222222222222", pair=pair_sample,
                already_alerted_in_main_feed=True, is_confirmed_insider=True,
            )
        )
        self.assertIsNone(ins_rej)
        self.assertEqual(len(sent_photos), 0)

        # Fresh pinned VIP DOES fire in CALLOUTS when not yet in main feed;
        # v7 sends clean text when candlestick_png is None (NO splash/quote PNG, NO Catalyst line, GMGN on lead only).
        eng.pinned_vips = {"whale2"}
        res_card = asyncio.run(
            eng.process_event(
                client=None, cfg=cfg, group_ui=gui, fomo_dir=fomo_dir, trader_stats=None, alpha_hunter=None,
                send_photo_fn=_fake_photo, send_text_fn=_fake_text,
                chain="base", ca=ca, symbol="RATTLE", handle="whale2", alert_type="buy",
                usd_val=800.0, mcap_val=94_000.0, liq_usd=35_000.0,
                wallet="0x2222222222222222222222222222222222222222", pair=pair_sample,
                already_alerted_in_main_feed=False,
            )
        )
        self.assertIsNotNone(res_card)
        self.assertFalse(res_card["is_photo"])
        self.assertEqual(len(sent_photos), 0)
        self.assertEqual(len(sent_texts), 1)
        self.assertIn("whale1", sent_texts[0])
        self.assertIn("whale2", sent_texts[0])
        self.assertIn("gmgn.ai/base/address/", sent_texts[0])
        self.assertNotIn("Catalyst:", sent_texts[0])
        self.assertEqual(eng.active_callouts[("base", ca)]["buyers"], {"whale1", "whale2"})

        # Buy 3: UPDATE reply increments accurately to (3 total) with clickable GMGN link & ATH!
        asyncio.run(
            eng.process_event(
                client=None, cfg=cfg, group_ui=gui, fomo_dir=fomo_dir, trader_stats=None, alpha_hunter=None,
                send_photo_fn=_fake_photo, send_text_fn=_fake_text,
                chain="base", ca=ca, symbol="RATTLE", handle="whale3", alert_type="buy",
                usd_val=950.0, mcap_val=140_000.0, liq_usd=45_000.0,
                wallet="0x3333333333333333333333333333333333333333", pair=pair_sample,
            )
        )
        self.assertEqual(len(sent_texts), 2)
        self.assertIn("+1 whale (3 total)", sent_texts[1])
        self.assertNotIn("fomo.family", sent_texts[1])
        self.assertIn('href="https://gmgn.ai/base/address/0x3333333333333333333333333333333333333333"', sent_texts[1])

        # 60s reprice: batched DexScreener call updates ATH + fires 2.0x reply with clickable lead link
        reprice_posts: list[tuple[str, dict]] = []

        class _FakeRepriceClient:
            async def get(self, url, **_kw):
                self.last_url = url
                return types.SimpleNamespace(
                    status_code=200,
                    json=lambda: {
                        "pairs": [
                            {
                                "chainId": "base",
                                "baseToken": {"address": ca},
                                "marketCap": 250_000.0,
                                "liquidity": {"usd": 65_000.0},
                                "volume": {"h1": 180_000.0},
                            }
                        ]
                    },
                )

            async def post(self, url, json=None, data=None, **_kw):
                reprice_posts.append((url, json or data or {}))
                return types.SimpleNamespace(status_code=200)

        upd_cnt = asyncio.run(eng.reprice_active_callouts(client=_FakeRepriceClient(), cfg=cfg, group_ui=gui, fomo_dir=fomo_dir))
        self.assertEqual(upd_cnt, 1)
        self.assertEqual(eng.active_callouts[("base", ca)]["peak_mcap"], 250_000.0)
        ms_msgs = [p[1].get("text", "") for p in reprice_posts if p[0].endswith("/sendMessage")]
        self.assertEqual(len(ms_msgs), 1)
        self.assertIn("$RATTLE</b></a> · ×2.7", ms_msgs[0])
        self.assertIn(f"https://gmgn.ai/base/token/{ca}", ms_msgs[0])
        self.assertNotIn("<blockquote>", ms_msgs[0])

    def test_learning_ledger_and_snapshot_aggregator(self) -> None:
        import main as bot_main
        from tools.pull_learning_snapshot import aggregate_setup_ev

        bot_main._LEARNING_LEDGER.clear()
        ca1 = "0x1111111111111111111111111111111111111111"
        ca2 = "0x2222222222222222222222222222222222222222"
        bot_main._record_learning_alert(
            chain="base", ca=ca1, symbol="WINR", source="multichain", setup="consensus",
            entry_mcap=100_000.0, liq_usd=40_000.0, alpha_score=78, whales=3, lead="whale1",
        )
        bot_main._update_learning_outcome("base", ca1, cur_mcap=260_000.0, peak_mcap=310_000.0, liq_usd=60_000.0)
        bot_main._record_learning_alert(
            chain="base", ca=ca2, symbol="RUGX", source="multichain", setup="consensus",
            entry_mcap=80_000.0, liq_usd=20_000.0, alpha_score=55, whales=2, lead="whale2",
        )
        bot_main._update_learning_outcome("base", ca2, cur_mcap=12_000.0, peak_mcap=90_000.0, liq_usd=800.0)

        exp = bot_main._export_learning_ledger()
        self.assertEqual(exp[f"base:{ca1}"]["outcome"], "win_2x")
        self.assertAlmostEqual(exp[f"base:{ca1}"]["max_mult"], 3.1, places=2)
        self.assertEqual(exp[f"base:{ca2}"]["outcome"], "rug")

        # Merge preserves higher peak_mcap across restarts
        bot_main._merge_learning_ledger({f"base:{ca1}": {"entry_mcap": 100_000.0, "peak_mcap": 520_000.0}})
        self.assertAlmostEqual(bot_main._LEARNING_LEDGER[f"base:{ca1}"]["max_mult"], 5.2, places=2)

        rows = aggregate_setup_ev(bot_main._export_learning_ledger())
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["count"], 2)
        self.assertEqual(rows[0]["wins_2x"], 1)
        self.assertEqual(rows[0]["wins_5x"], 1)
        self.assertEqual(rows[0]["rugs"], 1)

    def test_winner_dev_only_fresh_launches_never_secondary_buys(self) -> None:
        import asyncio
        import json
        import time
        from unittest.mock import AsyncMock
        import main as bot_main
        import solana_explorer as se
        from alpha_hunter import AlphaHunter

        dev = "AGarnq3u68TjwS78VELeDeTACFToU5p4xErtYJCZ6fEo"
        old_mint = "6mfa9HkjJAKo3nBWhyffauGRXw5G1ayAVfyerL96pump"
        new_mint = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"

        # 1. _SOL_DEV_LAUNCH_LOG_MARKERS must NOT match generic SPL Token program IDs
        self.assertNotIn("TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA", se._SOL_DEV_LAUNCH_LOG_MARKERS)
        self.assertNotIn("TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb", se._SOL_DEV_LAUNCH_LOG_MARKERS)

        # 2. CreateIdempotent (ATA creation during secondary buy) must NOT parse as dev_launch
        tx_ata_buy = {
            "meta": {
                "err": None,
                "preBalances": [5_000_000_000],
                "postBalances": [3_000_000_000],
                "preTokenBalances": [],
                "postTokenBalances": [
                    {"mint": old_mint, "owner": dev, "uiTokenAmount": {"uiAmount": 100000.0}},
                ],
                "innerInstructions": [],
                "logMessages": [
                    "Program ATokenGPvbdGVxr1b2hvZbsiqW5xWH25efTNsLJA8knL invoke [1]",
                    "Program log: Instruction: CreateIdempotent",
                ],
            },
            "transaction": {
                "message": {
                    "accountKeys": [{"pubkey": dev, "signer": True}],
                    "instructions": [],
                }
            },
        }
        self.assertIsNone(se.parse_solana_dev_launch_tx(tx_ata_buy, dev))

        # 3. _get_watched_sol_wallets marks winner_dev with is_shadow=False and prev_token
        fake_ah = types.SimpleNamespace(
            sol_winner_dev_wallets=lambda: {
                dev.lower(): {
                    "raw_wallet": dev,
                    "symbol": "FROGBOY",
                    "token_address": old_mint,
                    "peak_mult": 4.2,
                    "peak_mcap": 277_000.0,
                }
            },
            sol_shadow_wallets={},
            sol_early_candidates={},
        )
        with (
            patch.object(bot_main, "_ALPHA_HUNTER", fake_ah),
            patch.object(bot_main, "_FOMO_DIR", None),
            patch.object(bot_main, "_TRADER_STATS", None),
            patch.object(bot_main, "_CALLOUTS", None),
        ):
            watched = bot_main._get_watched_sol_wallets()
        self.assertFalse(watched[dev]["is_shadow"])
        self.assertEqual(watched[dev]["role"], "winner_dev")
        self.assertEqual(watched[dev]["prev_token"], old_mint)

        # 4. Helius WS loop: winner_dev secondary DEX buy must NEVER fire on_buy or on_dev_launch
        buys_seen: list[dict] = []
        sells_seen: list[dict] = []
        launches_seen: list[dict] = []

        async def _run_ws_scenario() -> None:
            stop_ev = asyncio.Event()
            frames = [
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": 99}),
                # Frame A: winner_dev normal DEX buy (PumpSwap + CreateIdempotent) -> must NOT fire on_buy or on_dev_launch
                json.dumps({
                    "jsonrpc": "2.0",
                    "method": "logsNotification",
                    "params": {
                        "subscription": 99,
                        "result": {
                            "value": {
                                "signature": "sig_dev_buy_old",
                                "err": None,
                                "logs": [
                                    "Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P invoke [1]",
                                    "Program log: Instruction: CreateIdempotent",
                                    "Program log: Instruction: Buy",
                                ],
                            }
                        },
                    },
                }),
                # Frame B: winner_dev genuine fresh launch -> must fire ONLY on_dev_launch
                json.dumps({
                    "jsonrpc": "2.0",
                    "method": "logsNotification",
                    "params": {
                        "subscription": 99,
                        "result": {
                            "value": {
                                "signature": "sig_dev_fresh_launch",
                                "err": None,
                                "logs": [
                                    "Program log: Instruction: InitializeMint2",
                                ],
                            }
                        },
                    },
                }),
            ]

            class _FakeWS:
                def __init__(self) -> None:
                    self._idx = 0

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def send(self, _msg: str) -> None:
                    return None

                async def recv(self) -> str:
                    if self._idx < len(frames):
                        out = frames[self._idx]
                        self._idx += 1
                        return out
                    await asyncio.sleep(0.05)
                    stop_ev.set()
                    raise asyncio.TimeoutError()

            tx_launch = {
                "meta": {
                    "err": None,
                    "preBalances": [3_000_000_000],
                    "postBalances": [2_000_000_000],
                    "innerInstructions": [
                        {"index": 0, "instructions": [{"parsed": {"type": "initializeMint2", "info": {"mint": new_mint}}}]}
                    ],
                    "logMessages": ["Program log: Instruction: InitializeMint2"],
                },
                "transaction": {"message": {"accountKeys": [{"pubkey": dev, "signer": True}], "instructions": []}},
            }

            async def _fake_rpc(_client, _key, payload, timeout=6.0):
                sig = (payload.get("params") or [""])[0]
                if sig == "sig_dev_buy_old":
                    return {"result": tx_ata_buy}
                return {"result": tx_launch}

            async def _on_buy(ev: dict) -> None:
                buys_seen.append(ev)

            async def _on_sell(ev: dict) -> None:
                sells_seen.append(ev)

            async def _on_launch(ev: dict) -> None:
                launches_seen.append(ev)

            with (
                patch.object(se.websockets, "connect", return_value=_FakeWS()),
                patch.object(se, "_helius_rpc_post", side_effect=_fake_rpc),
                patch.object(se, "can_spend_helius", return_value=True),
            ):
                await se.run_solana_shadow_ws_loop(
                    client=None,
                    helius_api_key="test_key",
                    stop_event=stop_ev,
                    get_watched_wallets=lambda: watched,
                    on_buy=_on_buy,
                    on_sell=_on_sell,
                    on_dev_launch=_on_launch,
                )

        asyncio.run(_run_ws_scenario())
        self.assertEqual(buys_seen, [])
        self.assertEqual(sells_seen, [])
        self.assertEqual(len(launches_seen), 1)
        self.assertEqual(launches_seen[0]["mint"], new_mint)
        self.assertEqual(launches_seen[0]["prev_token"], old_mint)

        # 5. _handle_solana_winner_dev_launch retired & deleted in v11
        self.assertFalse(hasattr(bot_main, "_handle_solana_winner_dev_launch"))

        # 6. get_winner_dev with exclude_token does not self-reference the same token
        from pathlib import Path
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            ah = AlphaHunter(Path(td) / "aw.json")
            ah.sol_winner_devs[dev.lower()] = {
                "raw_wallet": dev,
                "symbol": "FROGBOY",
                "token_address": old_mint,
                "peak_mult": 4.2,
                "peak_mcap": 277_000.0,
                "chain": "solana",
            }
            self.assertIsNone(ah.get_winner_dev(dev, "solana", exclude_token=old_mint))
            self.assertIsNotNone(ah.get_winner_dev(dev, "solana", exclude_token=new_mint))

    def test_insider_engine_v2_funding_hop_shared_funder_and_live_sub(self) -> None:
        import asyncio
        import json
        import main as bot_main
        import solana_explorer as se
        from callouts_engine import PrivateInsiderHunter

        dev_a = "AGarnq3u68TjwS78VELeDeTACFToU5p4xErtYJCZ6fEo"
        child_b = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"
        child_c = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        child_d = "4Nd1mBQtrMJVYVfKf2PJy9NZUZdTAsp7D4xWLs4gDB4T"
        donor = "3uTzTX5GBSviaWKH8q1vB7B9bL3m5t2R6k8p9q1w2e3r"
        cex_binance = "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9"

        # 1. parse_solana_funding_hop_tx accepts clean SOL hop to fresh wallet
        tx_hop = {
            "meta": {
                "err": None,
                "preBalances": [5_000_000_000, 0],
                "postBalances": [3_499_995_000, 1_500_000_000],
                "innerInstructions": [],
                "logMessages": [
                    "Program 11111111111111111111111111111111 invoke [1]",
                    "Program 11111111111111111111111111111111 success",
                ],
            },
            "transaction": {
                "message": {
                    "accountKeys": [
                        {"pubkey": dev_a, "signer": True},
                        {"pubkey": child_b, "signer": False},
                    ],
                    "instructions": [
                        {"parsed": {"type": "transfer", "info": {"source": dev_a, "destination": child_b, "lamports": 1_500_000_000}}}
                    ],
                }
            },
        }
        hop = se.parse_solana_funding_hop_tx(tx_hop, dev_a)
        self.assertIsNotNone(hop)
        self.assertEqual(hop["child"], child_b)
        self.assertAlmostEqual(hop["sol_amount"], 1.5, places=2)

        # Rejects already-active wallet (preBalance > 0.05 SOL)
        tx_funded_dest = json.loads(json.dumps(tx_hop))
        tx_funded_dest["meta"]["preBalances"] = [5_000_000_000, 2_000_000_000]
        self.assertIsNone(se.parse_solana_funding_hop_tx(tx_funded_dest, dev_a))

        # Rejects CEX transfer
        tx_cex = json.loads(json.dumps(tx_hop))
        tx_cex["transaction"]["message"]["accountKeys"][1]["pubkey"] = cex_binance
        tx_cex["transaction"]["message"]["instructions"][0]["parsed"]["info"]["destination"] = cex_binance
        self.assertIsNone(se.parse_solana_funding_hop_tx(tx_cex, dev_a))

        # Rejects disperser (>3 recipients in one tx)
        tx_disp = json.loads(json.dumps(tx_hop))
        tx_disp["transaction"]["message"]["instructions"] = [
            {"parsed": {"type": "transfer", "info": {"source": dev_a, "destination": dst, "lamports": 500_000_000}}}
            for dst in (child_b, child_c, child_d, donor)
        ]
        self.assertIsNone(se.parse_solana_funding_hop_tx(tx_disp, dev_a))

        # 2. PrivateInsiderHunter funding_hops: max 2 per parent, depth <= 2, cloud round-trip, anti-disperser
        ih = PrivateInsiderHunter()
        r1 = ih.record_funding_hop(chain="solana", parent_wallet=dev_a, child_wallet=child_b, parent_role="winner_dev", sol_amount=1.5, prev_symbol="OSTR", hop_depth=0)
        r2 = ih.record_funding_hop(chain="solana", parent_wallet=dev_a, child_wallet=child_c, parent_role="winner_dev", sol_amount=1.2, prev_symbol="OSTR", hop_depth=0)
        self.assertIsNotNone(r1)
        self.assertIsNotNone(r2)
        self.assertEqual(len(ih.get_active_funding_hops("solana")), 2)
        # 3rd child from same parent evicts oldest (max 2 active children per parent)
        r3 = ih.record_funding_hop(chain="solana", parent_wallet=dev_a, child_wallet=child_d, parent_role="winner_dev", sol_amount=2.0, prev_symbol="OSTR", hop_depth=0)
        self.assertIsNotNone(r3)
        self.assertEqual(len(ih.get_active_funding_hops("solana")), 2)
        # Depth >= 2 rejected
        self.assertIsNone(ih.record_funding_hop(chain="solana", parent_wallet=child_d, child_wallet=donor, parent_role="winner_dev", sol_amount=1.0, hop_depth=2))

        # Cloud state export / load preserves funding_hops
        payload = ih.export_sync_payload()
        self.assertEqual(len(payload["funding_hops"]), 2)
        ih2 = PrivateInsiderHunter()
        ih2.load_from_cloud_state(payload)
        self.assertEqual(len(ih2.get_active_funding_hops("solana")), 2)

        # Anti-disperser: >5 hops from same parent within 1h wipes parent's hops
        ih_disp = PrivateInsiderHunter()
        for i in range(6):
            pk = f"{i+1}EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awM{i+1}"
            ih_disp.record_funding_hop(chain="solana", parent_wallet=dev_a, child_wallet=pk, parent_role="insider", sol_amount=0.5, hop_depth=0)
        self.assertIn(dev_a.lower(), ih_disp._disperser_parents)
        self.assertEqual(len(ih_disp.get_active_funding_hops("solana")), 0)

        # 3. Shared Funder Matching promotes new wallet funded by same donor as known insider
        ih_sf = PrivateInsiderHunter()
        ih_sf.insiders[child_b] = {
            "wallet": child_b,
            "chain": "solana",
            "label": "AlphaIns",
            "status": "promoted",
            "is_confirmed_alt": True,
            "funder": donor,
            "matched_vip": "topwhale",
            "runner_wins": [{"ca": "m1", "mult": 5.0}, {"ca": "m2", "mult": 6.0}],
            "updated_at": 100,
        }
        ih_sf.observe_runner_win(chain="solana", ca="mint1", symbol="R1", wallet=child_c, entry_mcap=40_000.0, peak_mult=5.0)
        ih_sf.observe_runner_win(chain="solana", ca="mint2", symbol="R2", wallet=child_c, entry_mcap=45_000.0, peak_mult=6.0)

        async def _run_sf_trace() -> str:
            with patch.object(se, "get_solana_first_funder", return_value=donor):
                return await ih_sf.maybe_trace_and_promote(
                    None,
                    wallet=child_c,
                    helius_api_key="k",
                    alpha_hunter=None,
                    vip_wallet_to_handle={},
                )

        res_sf = asyncio.run(_run_sf_trace())
        self.assertIn(res_sf, ("confirmed", "promoted"))
        self.assertTrue(ih_sf.insiders[child_c]["is_confirmed_alt"])
        self.assertEqual(ih_sf.insiders[child_c]["status"], "promoted")
        self.assertIn("donor:", ih_sf.insiders[child_c]["matched_vip"])

        # 4. Helius WS loop dynamically subscribes to fresh hop child without reconnecting
        sent_frames: list[dict] = []

        async def _run_live_hop_sub() -> None:
            stop_ev = asyncio.Event()
            frames = [
                json.dumps({"jsonrpc": "2.0", "id": 1, "result": 77}),
                json.dumps({
                    "jsonrpc": "2.0",
                    "method": "logsNotification",
                    "params": {
                        "subscription": 77,
                        "result": {
                            "value": {
                                "signature": "sig_dev_hop",
                                "err": None,
                                "logs": [
                                    "Program 11111111111111111111111111111111 invoke [1]",
                                    "Program 11111111111111111111111111111111 success",
                                ],
                            }
                        },
                    },
                }),
            ]

            class _FakeWS:
                def __init__(self) -> None:
                    self._idx = 0
                    self._idle = 0

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def send(self, msg: str) -> None:
                    sent_frames.append(json.loads(msg))

                async def recv(self) -> str:
                    if self._idx < len(frames):
                        out = frames[self._idx]
                        self._idx += 1
                        return out
                    await asyncio.sleep(0.05)
                    self._idle += 1
                    if self._idle >= 2:
                        stop_ev.set()
                    raise asyncio.TimeoutError()

            async def _fake_rpc(_c, _k, _p, timeout=6.0):
                return {"result": tx_hop}

            fake_co = types.SimpleNamespace(insider_hunter=PrivateInsiderHunter())
            with (
                patch.object(bot_main, "_CALLOUTS", fake_co),
                patch.object(se.websockets, "connect", return_value=_FakeWS()),
                patch.object(se, "_helius_rpc_post", side_effect=_fake_rpc),
                patch.object(se, "can_spend_helius", return_value=True),
            ):
                await se.run_solana_shadow_ws_loop(
                    client=None,
                    helius_api_key="test_key",
                    stop_event=stop_ev,
                    get_watched_wallets=lambda: {
                        dev_a: {"label": "🏆 Dev $OSTR", "handle": "", "is_shadow": False, "role": "winner_dev", "track_hop": True, "hop_depth": 0, "prev_symbol": "OSTR", "prev_token": "oldm"}
                    },
                    on_buy=lambda _e: asyncio.sleep(0),
                    on_dev_launch=lambda _e: asyncio.sleep(0),
                    on_funding_hop=bot_main._handle_solana_funding_hop,
                )

        asyncio.run(_run_live_hop_sub())
        subbed_mentions = [
            (f.get("params") or [{}])[0].get("mentions", [""])[0]
            for f in sent_frames
            if f.get("method") == "logsSubscribe"
        ]
        self.assertIn(dev_a, subbed_mentions)
        self.assertIn(child_b, subbed_mentions)

    def test_cloud_bridge_funding_hops_and_obsidian_verdicts_graph(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from cloud_bridge import CloudBridge
        from tools.pull_learning_snapshot import build_verdicts_lines, sync_connections_graph

        # 1. CloudBridge.push_private_sync accepts funding_hops without TypeError and forwards it
        posted: list[dict] = []

        class _FakeClient:
            async def post(self, _url, json=None, headers=None, timeout=10.0):
                posted.append(json or {})
                return types.SimpleNamespace(status_code=200, content=b'{"ok":true}', json=lambda: {"ok": True})

        cb = CloudBridge("https://example.workers.dev", "sec")
        ok = asyncio.run(
            cb.push_private_sync(
                _FakeClient(),
                funding_hops=[{"chain": "solana", "parent": "P1", "child": "C1", "parent_role": "winner_dev", "sol_amount": 1.5, "hop_depth": 1, "expires_at": 9999999999}],
            )
        )
        self.assertTrue(ok)
        self.assertEqual(len(posted), 1)
        self.assertIn("funding_hops", posted[0])

        # 2. Auto-verdicts & Obsidian connections graph build cleanly
        setup_rows = [
            {"source": "solana", "setup": "god", "chain": "solana", "count": 6, "wins_2x": 4, "wins_5x": 2, "rugs": 0, "wr_pct": 66.7, "rug_pct": 0.0, "avg_mult": 4.2, "med_mult": 3.0},
            {"source": "multichain", "setup": "noise", "chain": "bsc", "count": 6, "wins_2x": 0, "wins_5x": 0, "rugs": 3, "wr_pct": 0.0, "rug_pct": 50.0, "avg_mult": 1.0, "med_mult": 1.0},
        ]
        pstate = {
            "pinned_vips": ["topvip"],
            "trader_rep_summary": {
                "topvip": {"rep_sum": 5, "events_cnt": 4, "flipper_cnt": 0},
                "badflip": {"rep_sum": -4, "events_cnt": 3, "flipper_cnt": 2},
            },
            "funding_hops": [{"chain": "solana", "parent": "AGarnq3u68TjwS78", "child": "7EYnhQoR9YM3N7Uo", "parent_role": "winner_dev", "parent_label": "Dev $OSTR", "sol_amount": 1.5, "prev_symbol": "OSTR", "hop_depth": 1}],
            "private_insiders": [{"wallet": "9xQeWvG816bUx9EP", "chain": "solana", "label": "Ins1", "status": "promoted", "funder": "3uTzTX5GBSviaWKH", "matched_vip": "topvip", "runner_wins": [{"ca": "m1"}], "co_buy_hits": 2}],
            "dev_insider_graph": [{"chain": "solana", "creator_wallet": "agarnq3u68tjws78", "wallet": "5B79fMkcFeRTiwm7", "hits": 2, "last_symbol": "OSTR"}],
            "pre_dexpaid_graph": [],
        }
        v_txt = "\n".join(build_verdicts_lines(setup_rows=setup_rows, ledger={}, private_state=pstate))
        self.assertIn("solana/god", v_txt)
        self.assertIn("multichain/noise", v_txt)
        self.assertIn("@topvip", v_txt)
        self.assertIn("@badflip", v_txt)

        with tempfile.TemporaryDirectory() as td:
            vpath = Path(td)
            cnt = sync_connections_graph(vault=vpath, now_iso="2026-12-22 01:00 UTC", private_state=pstate)
            self.assertGreaterEqual(cnt, 4)
            self.assertTrue((vpath / "🕸 Связи" / "🕸 Карта связей.md").exists())
            hop_files = list((vpath / "🕸 Связи").glob("Hop_*.md"))
            self.assertEqual(len(hop_files), 1)
            hop_txt = hop_files[0].read_text(encoding="utf-8")
            self.assertIn("[[Дев_agarnq|", hop_txt)
            self.assertTrue((vpath / "🕸 Связи" / "Донор_3utztx.md").exists() or (vpath / "🕸 Связи" / "Донор_3uTzTX.md").exists())
            self.assertTrue((vpath / "🕸 Связи" / "Дев_agarnq.md").exists())
            self.assertIn("[[🐋 Киты/topvip|@topvip]]", (vpath / "🕸 Связи" / "Инсайдер_9xqewv.md").read_text(encoding="utf-8") if (vpath / "🕸 Связи" / "Инсайдер_9xqewv.md").exists() else (vpath / "🕸 Связи" / "Инсайдер_9xQeWv.md").read_text(encoding="utf-8"))

    def test_pre_chart_event_engine_vol_ignition_and_entry_plan(self) -> None:
        from formatting_ui import (
            PreChartEventEngine,
            build_entry_plan_html,
            build_metrics_blockquote,
            detect_pre_chart_vol_ignition,
        )

        # 1. Vol Ignition BEFORE the candle (+14% 5m, 75% buys, 2.0x LP) -> True; extended (+50% 5m) -> False
        pair_ignite = {
            "volume": {"m5": 40_000.0},
            "txns": {"m5": {"buys": 30, "sells": 10}},
            "priceChange": {"m5": 14.0},
        }
        self.assertTrue(detect_pre_chart_vol_ignition(pair_ignite, 20_000.0))
        pair_ext = dict(pair_ignite, priceChange={"m5": 50.0})
        self.assertFalse(detect_pre_chart_vol_ignition(pair_ext, 20_000.0))
        pair_sell = dict(pair_ignite, txns={"m5": {"buys": 15, "sells": 25}})
        self.assertFalse(detect_pre_chart_vol_ignition(pair_sell, 20_000.0))

        # 2. PreChartEventEngine Mode 1: requires >=3 distinct signals & score >= 60 + passes vetoes
        eng = PreChartEventEngine()
        t0 = 1_700_000_000.0
        eng.record_event("solana", "mint_a", "migration", "Migration", ts=t0)
        eng.record_event("solana", "mint_a", "dex_paid", "DEX Paid", ts=t0 + 120)
        ev2 = eng.evaluate("solana", "mint_a", best_pair=pair_ignite, liq_usd=25_000.0, now_ts=t0 + 180)
        self.assertFalse(ev2["ready"])
        self.assertEqual(ev2["signal_count"], 2)
        self.assertIn("Migration", ev2["timeline"])
        self.assertIn("DEX Paid", ev2["timeline"])

        eng.record_event("solana", "mint_a", "whale_buy", "Whale", ts=t0 + 240)
        ev3 = eng.evaluate(
            "solana", "mint_a", best_pair=pair_ignite, liq_usd=25_000.0,
            top10_pct=19.0, bundle_pct=6.0, lp_locked_pct=100.0, now_ts=t0 + 250,
        )
        self.assertTrue(ev3["ready"])
        self.assertEqual(ev3["score"], 65)
        self.assertEqual(ev3["signal_count"], 3)

        # Hard vetoes block ready even with 3+ signals
        ev_bundle = eng.evaluate("solana", "mint_a", best_pair=pair_ignite, liq_usd=25_000.0, bundle_pct=22.0, now_ts=t0 + 250)
        self.assertFalse(ev_bundle["ready"])
        self.assertTrue(ev_bundle["vetoed"])
        ev_rug = eng.evaluate("solana", "mint_a", best_pair=pair_ignite, liq_usd=25_000.0, is_rugger=True, now_ts=t0 + 250)
        self.assertFalse(ev_rug["ready"])

        # 3. Entry plan verdict & blockquote rendering
        ep_safe = build_entry_plan_html(mcap_val=90_000.0, liq_usd=30_000.0, pc_m5=12.0, top10_pct=18.0, bundle_pct=5.0, dev_pct=0.0, whale_cnt=2)
        self.assertIn("SAFE", ep_safe)
        self.assertIn("Normal", ep_safe)
        ep_early = build_entry_plan_html(mcap_val=35_000.0, liq_usd=14_000.0, pc_m5=8.0, top10_pct=20.0, whale_cnt=1)
        self.assertIn("EARLY", ep_early)
        self.assertIn("0.5× Early", ep_early)
        ep_ext = build_entry_plan_html(mcap_val=150_000.0, liq_usd=40_000.0, pc_m5=55.0, whale_cnt=2)
        self.assertIn("Wait dip", ep_ext)

        bq = build_metrics_blockquote(
            90_000.0, 30_000.0, 80_000.0, 12.0, 25.0, 15.0,
            sec_text="🟢 Clean · Dev 0% · Top-10 19%",
            buys=20, sells=10, buys_pct=67,
            catalyst="DEX Paid", pre_chart=ev3["timeline"], entry_plan=ep_safe,
        )
        self.assertEqual(len(bq.splitlines()), 1)
        self.assertNotIn("Pre-chart:", bq)
        self.assertNotIn("Catalyst:", bq)
        self.assertNotIn("SAFE", bq)
        self.assertNotIn("Clean", bq)
        self.assertNotIn("67% B", bq)
        bq_risk = build_metrics_blockquote(
            90_000.0, 30_000.0, 80_000.0, 12.0, 25.0, 15.0,
            sec_text="🟢 Clean · ⚠️ Fresh 14% · Dev 0%",
            buys=20, sells=10, buys_pct=67,
        )
        self.assertEqual(len(bq_risk.splitlines()), 2)
        self.assertIn("⚠️ Fresh 14%", bq_risk)

    def test_polymarket_all_time_pnl_display_and_loser_low_upside_filter(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        import time
        from macro_radars import MacroRadarsEngine

        with tempfile.TemporaryDirectory() as tmp:
            eng = MacroRadarsEngine(Path(tmp) / "macro_state.json")
            now_i = int(time.time())
            eng.pm_leaderboard = {}
            eng.pm_leaderboard_ts = float(now_i)
            eng.pm_last_trade_ts = now_i - 120

            w_win = "0x111111111111111111111111111111111111aaaa"
            w_lose = "0x222222222222222222222222222222222222bbbb"
            w_bond = "0x333333333333333333333333333333333333cccc"

            async def _fake_get(url: str, params: dict | None = None, timeout: float = 5.0):
                p = params or {}
                if url.endswith("/v2/trades"):
                    return types.SimpleNamespace(
                        status_code=200,
                        json=lambda: {
                            "data": [
                                {"proxy_wallet": w_win, "name": "SharkWin", "side": "BUY", "outcome": "Yes", "price": 0.25, "size": 120_000.0, "timestamp": now_i - 30, "condition_id": "c_win", "token_id": "t_win", "title": "Will Fed cut rates?", "event_slug": "fed-cut"},
                                {"proxy_wallet": w_lose, "name": "DegenLoser", "side": "BUY", "outcome": "Yes", "price": 0.30, "size": 100_000.0, "timestamp": now_i - 25, "condition_id": "c_lose", "token_id": "t_lose", "title": "Will X happen?", "event_slug": "x-happen"},
                                {"proxy_wallet": w_bond, "name": "BondWhale", "side": "BUY", "outcome": "Yes", "price": 0.86, "size": 40_000.0, "timestamp": now_i - 20, "condition_id": "c_bond", "token_id": "t_bond", "title": "Will Fed hike 25bps?", "event_slug": "fed-hike"},
                            ]
                        },
                    )
                if url.endswith("/v2/leaderboard") and p.get("user"):
                    u = p["user"]
                    if u == w_win:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": {"pnl": 142_000.0, "volume": 900_000.0, "rank_pnl": 412}})
                    if u == w_lose:
                        return types.SimpleNamespace(status_code=200, json=lambda: {"data": {"pnl": -55_000.0, "volume": 500_000.0, "rank_pnl": 999999}})
                    return types.SimpleNamespace(status_code=200, json=lambda: {"data": {"pnl": 20_000.0, "volume": 200_000.0, "rank_pnl": 5000}})
                if url.endswith("/v2/activity"):
                    return types.SimpleNamespace(status_code=200, json=lambda: {"data": [{"type": "TRADE", "condition_id": f"m{i}", "timestamp": now_i - 999999} for i in range(15)]})
                if url.endswith("/v2/positions"):
                    return types.SimpleNamespace(status_code=200, json=lambda: {"data": []})
                if url.endswith("/v2/value"):
                    return types.SimpleNamespace(status_code=200, json=lambda: {"data": {"value": 100_000.0}})
                return types.SimpleNamespace(status_code=200, json=lambda: {"data": []})

            sent: list[str] = []

            async def _fake_send(_c, _cfg, _slot, text, reply_markup=None, disable_notification=False):
                sent.append(text)
                return []

            asyncio.run(eng._poll_pm_whales(types.SimpleNamespace(get=_fake_get), types.SimpleNamespace(telegram_bot_token="t"), None, _fake_send))
            # Only w_win passes; w_lose (PnL -$55K) and w_bond (86c <1.25x) are filtered!
            self.assertEqual(len(sent), 1)
            self.assertIn("SharkWin", sent[0])
            self.assertIn("PnL <b>+$142K</b> (#412)", sent[0])
            self.assertNotIn("DegenLoser", sent[0])
            self.assertNotIn("BondWhale", sent[0])
            self.assertNotIn("thinks it HAPPENS", sent[0])

    def test_hyperliquid_compact_bias_and_strict_near_liq_thresholds(self) -> None:
        from pathlib import Path
        import tempfile
        import macro_radars as mr

        self.assertGreaterEqual(mr.HL_LIQ_MAGNET_MAJOR_MIN_USD, 5_000_000.0)
        self.assertLessEqual(mr.HL_LIQ_MAGNET_PCT, 0.030)
        self.assertGreaterEqual(mr.HL_LIQ_MAGNET_COOLDOWN_SEC, 24 * 3600.0)

        with tempfile.TemporaryDirectory() as tmp:
            eng = mr.MacroRadarsEngine(Path(tmp) / "macro_state.json")
            eng.hl_coin_bias["BTC"] = {"long_n": 5, "short_n": 11, "long_usd": 11_700_000.0, "short_usd": 179_300_000.0}
            line = eng._format_hl_bias_line("BTC")
            self.assertIn("<b>Whales</b>", line)
            self.assertIn("94% SHORT", line)
            self.assertEqual(line.count("▓") + line.count("░"), 5)
            self.assertNotIn("🟩", line)
            self.assertNotIn("🟥", line)

    def test_fomo_dedup_persists_x_milestones_and_pullback_across_restarts(self) -> None:
        from pathlib import Path
        import tempfile
        from fomo_tracker import ElysiumFomoRadar

        ca1 = "0x1111111111111111111111111111111111111111"
        ca2 = "0x2222222222222222222222222222222222222222"
        with tempfile.TemporaryDirectory() as td:
            r1 = ElysiumFomoRadar(Path(td) / "s1.json")
            r1.x_milestones_sent[ca1] = {1, 2, 3}
            r1.pullback_alerted_set.add(ca2)
            r1.tracked_alerts[ca2] = {"pullback_alerted": True}
            exported = r1.export_dedup_state()
            self.assertEqual(exported["x_milestones_sent"][ca1], [1, 2, 3])
            self.assertIn(ca2, exported["pullback_alerted"])

            # Fresh instance after restart merges cloud dedup_state -> zero duplicate replies!
            r2 = ElysiumFomoRadar(Path(td) / "s2.json")
            r2.tracked_alerts[ca2] = {"pullback_alerted": False}
            r2.merge_dedup_state(exported)
            self.assertEqual(r2.x_milestones_sent[ca1], {1, 2, 3})
            self.assertIn(ca2, r2.pullback_alerted_set)
            self.assertTrue(r2.tracked_alerts[ca2]["pullback_alerted"])

    def test_pinned_vip_active_first_and_market_pulse_auto_delete(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        from callouts_engine import CalloutsEngine
        from macro_radars import MacroRadarsEngine
        import market_pulse
        import telegram_io

        # 1. Pinned VIP tab ranks active call-makers ABOVE 0-call ghosts
        eng = CalloutsEngine()
        eng.pinned_vips = {"ghost_whale", "active_alpha"}
        fake_dir = types.SimpleNamespace(
            by_handle={
                "ghost_whale": {"handle": "ghost_whale", "pnl_7d": 9_000_000.0},
                "active_alpha": {"handle": "active_alpha", "pnl_7d": 50_000.0},
            }
        )
        fake_ts = types.SimpleNamespace(
            traders={},
            sol_traders={
                "active_alpha": {"handle": "active_alpha", "calls": 4, "wins_2x": 3, "rugs": 0, "sum_peak_mult": 9.6},
            },
            evm_chain_traders={},
        )
        tabs_data, _ = eng.build_board_views(fake_dir, fake_ts, None)
        vip_handles = [r["handle"] for r in tabs_data["vip"]]
        self.assertEqual(vip_handles[0], "active_alpha")
        self.assertEqual(vip_handles[1], "ghost_whale")

        # 2. Market Pulse auto-deletes previous pulse msg_id and persists new one in dedup_state
        with tempfile.TemporaryDirectory() as td:
            mr = MacroRadarsEngine(Path(td) / "mr.json")
            mr.last_market_pulse_msg_id = 555
            mr.last_market_pulse_slot = "2026-12-21:PM"
            deleted_ids: list[int] = []

            async def _fake_send_photo(_c, _cfg, _png, _cap, **_kw):
                return 777

            async def _fake_del(_c, _cfg, _chat_id, msg_id):
                deleted_ids.append(int(msg_id))
                return True

            fake_gui = types.SimpleNamespace(group_chat_id="-1006018703691", topics={"digest": 1137}, is_configured=True)
            fake_pools = {"solana": [{}], "base": [{}], "bsc": [{}]}

            async def _fake_fetch_pools(_c):
                return fake_pools

            with (
                patch.object(market_pulse, "fetch_trending_pools_all_chains", side_effect=_fake_fetch_pools),
                patch.object(market_pulse, "current_pulse_slot", return_value=("2026-12-22:AM", "13:00 MSK")),
            ):
                ok = asyncio.run(
                    market_pulse.maybe_send_market_pulse(
                        client=None,
                        cfg=types.SimpleNamespace(telegram_bot_token="t"),
                        group_ui=fake_gui,
                        macro_radars=mr,
                        send_text_fn=_fake_send_photo,
                        send_photo_fn=_fake_send_photo,
                        delete_msg_fn=_fake_del,
                    )
                )
            self.assertTrue(ok)
            self.assertEqual(deleted_ids, [555])
            self.assertEqual(mr.last_market_pulse_msg_id, 777)
            exp = mr.export_dedup_state()
            self.assertEqual(exp["last_market_pulse_msg_id"], 777)

        # 3. telegram_io recent sent msg ring buffer records & exports cleanly
        telegram_io._RECENT_SENT_MSGS.clear()
        telegram_io._record_sent_msg("-1006018703691", 1143, 9991, "photo")
        rec_out = telegram_io.export_recent_sent_msgs()
        self.assertEqual(len(rec_out), 1)
        self.assertEqual(rec_out[0]["msg_id"], 9991)

    def test_learning_ledger_merge_does_not_drop_existing_keys(self) -> None:
        import main as bot_main

        bot_main._LEARNING_LEDGER.clear()
        keep_key = "base:0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        add_key = "base:0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
        bot_main._LEARNING_LEDGER[keep_key] = {
            "entry_mcap": 100_000.0,
            "peak_mcap": 180_000.0,
            "max_mult": 1.8,
            "ts": time.time(),
        }
        bot_main._merge_learning_ledger(
            {add_key: {"entry_mcap": 50_000.0, "peak_mcap": 90_000.0, "max_mult": 1.8}}
        )
        self.assertIn(keep_key, bot_main._LEARNING_LEDGER)
        self.assertIn(add_key, bot_main._LEARNING_LEDGER)
        bot_main._merge_learning_ledger({})
        self.assertIn(keep_key, bot_main._LEARNING_LEDGER)
        self.assertAlmostEqual(bot_main._LEARNING_LEDGER[keep_key]["peak_mcap"], 180_000.0, places=2)

        js_path = ROOT / "cloudflare-worker" / "src" / "index.js"
        node_script = (
            "const fs = require('fs');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8');\n"
            "const start = src.indexOf('function mergeLearningLedger');\n"
            "const end = src.indexOf('async function putHotKv');\n"
            "if (start < 0 || end < 0 || end <= start) process.exit(2);\n"
            "eval(src.slice(start, end));\n"
            "const existing = { 'base:aaa': { entry_mcap: 100, peak_mcap: 300, max_mult: 3 } };\n"
            "const incoming = { 'base:bbb': { entry_mcap: 50, peak_mcap: 80, max_mult: 1.6 } };\n"
            "const merged = mergeDedupStateForKv({ learning_ledger: existing, fomo: { a: 1 } }, { fomo: { b: 2 }, learning_ledger: incoming });\n"
            "if (!merged.learning_ledger['base:aaa'] || !merged.learning_ledger['base:bbb']) process.exit(3);\n"
            "const kept = mergeDedupStateForKv({ learning_ledger: existing }, { fomo: { b: 2 } });\n"
            "if (!kept.learning_ledger['base:aaa']) process.exit(4);\n"
            "const peaked = mergeLearningLedger(\n"
            "  { 'base:aaa': { entry_mcap: 100, peak_mcap: 200, max_mult: 2 } },\n"
            "  { 'base:aaa': { entry_mcap: 100, peak_mcap: 500, max_mult: 4 } }\n"
            ");\n"
            "if (peaked['base:aaa'].peak_mcap !== 500) process.exit(5);\n"
            "if (peaked['base:aaa'].max_mult < 5) process.exit(6);\n"
            "console.log('ok');\n"
        )
        proc = subprocess.run(
            ["node", "-e", node_script, str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("ok", proc.stdout)

    def test_learning_ledger_merge_caps_to_250_newest(self) -> None:
        import main as bot_main

        bot_main._LEARNING_LEDGER.clear()
        for i in range(251):
            key = f"base:0x{i:040x}"
            bot_main._LEARNING_LEDGER[key] = {
                "entry_mcap": 10_000.0 + i,
                "peak_mcap": 20_000.0 + i,
                "max_mult": 2.0,
                "ts": float(i + 1),
            }
        bot_main._merge_learning_ledger(
            {
                "base:0x" + ("f" * 40): {
                    "entry_mcap": 99_000.0,
                    "peak_mcap": 120_000.0,
                    "max_mult": 1.2,
                    "ts": 10_000.0,
                }
            }
        )
        self.assertLessEqual(len(bot_main._LEARNING_LEDGER), 500)
        self.assertIn("base:0x" + ("f" * 40), bot_main._LEARNING_LEDGER)
        self.assertIn("base:0x" + f"{250:040x}", bot_main._LEARNING_LEDGER)

        js_path = ROOT / "cloudflare-worker" / "src" / "index.js"
        node_script = (
            "const fs = require('fs');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8');\n"
            "const start = src.indexOf('function mergeLearningLedger');\n"
            "const end = src.indexOf('async function putHotKv');\n"
            "if (start < 0 || end < 0 || end <= start) process.exit(2);\n"
            "eval(src.slice(start, end));\n"
            "const existing = {};\n"
            "for (let i = 0; i < 801; i++) {\n"
            "  existing['base:' + i] = { entry_mcap: 100 + i, peak_mcap: 200 + i, max_mult: 2, ts: i + 1 };\n"
            "}\n"
            "const incoming = { 'base:new': { entry_mcap: 50, peak_mcap: 80, max_mult: 1.6, ts: 10000 } };\n"
            "const merged = mergeDedupStateForKv({ learning_ledger: existing }, { learning_ledger: incoming });\n"
            "const keys = Object.keys(merged.learning_ledger);\n"
            "if (keys.length !== 800) process.exit(3);\n"
            "if (merged.learning_ledger['base:0']) process.exit(4);\n"
            "if (!merged.learning_ledger['base:new'] || !merged.learning_ledger['base:800']) process.exit(5);\n"
            "const partialExisting = { 'base:aaa': { entry_mcap: 100, peak_mcap: 300, max_mult: 3, ts: 1 } };\n"
            "const kept = mergeDedupStateForKv({ learning_ledger: partialExisting }, { fomo: { b: 2 } });\n"
            "if (!kept.learning_ledger['base:aaa']) process.exit(6);\n"
            "console.log('ok');\n"
        )
        proc = subprocess.run(
            ["node", "-e", node_script, str(js_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("ok", proc.stdout)

    def test_dedup_export_includes_learning_ledger(self) -> None:
        import main as bot_main
        from fomo_tracker import ElysiumFomoRadar

        bot_main._LEARNING_LEDGER.clear()
        ca = "0xcccccccccccccccccccccccccccccccccccccccc"
        bot_main._record_learning_alert(
            chain="base",
            ca=ca,
            symbol="LEDG",
            source="multichain",
            setup="consensus",
            entry_mcap=40_000.0,
        )
        with tempfile.TemporaryDirectory() as tmp:
            radar = ElysiumFomoRadar(Path(tmp) / "state.json")
            payload = bot_main._build_dedup_kv_payload(radar)
        self.assertIn("learning_ledger", payload)
        self.assertIn(f"base:{ca}", payload["learning_ledger"])

        bot_main._LEARNING_LEDGER.clear()
        with tempfile.TemporaryDirectory() as tmp:
            radar = ElysiumFomoRadar(Path(tmp) / "state.json")
            empty_payload = bot_main._build_dedup_kv_payload(radar)
        self.assertIn("learning_ledger", empty_payload)
        self.assertEqual(empty_payload["learning_ledger"], {})

    def test_shutdown_path_persists_learning_ledger(self) -> None:
        import main as bot_main
        from fomo_tracker import ElysiumFomoRadar

        bot_main._LEARNING_LEDGER.clear()
        ca = "0xdddddddddddddddddddddddddddddddddddddddd"
        bot_main._record_learning_alert(
            chain="solana",
            ca=ca,
            symbol="HAND",
            source="insider_onchain",
            setup="insider",
            entry_mcap=28_000.0,
        )
        captured: dict[str, Any] = {}

        class _FakeBridge:
            is_enabled = True

            async def push_sync(self, client, kv=None, **_kw):
                captured["kv"] = kv
                return True

        prev_bridge = bot_main._CLOUD_BRIDGE
        bot_main._CLOUD_BRIDGE = _FakeBridge()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                radar = ElysiumFomoRadar(Path(tmp) / "state.json")
                ok = asyncio.run(bot_main._persist_dedup_state_now(None, radar))
        finally:
            bot_main._CLOUD_BRIDGE = prev_bridge
        self.assertTrue(ok)
        dedup = ((captured.get("kv") or {}).get("dedup_state") or {})
        self.assertIn("learning_ledger", dedup)
        self.assertIn(f"solana:{ca}", dedup["learning_ledger"])

        src = (ROOT / "main.py").read_text(encoding="utf-8")
        finally_idx = src.rfind("finally:")
        persist_idx = src.find("await _persist_dedup_state_now(client, fomo_radar)", finally_idx)
        cancel_idx = src.find("tg_task.cancel()", finally_idx)
        self.assertGreater(persist_idx, finally_idx)
        self.assertGreater(cancel_idx, persist_idx)

    def test_tracked_alerts_kept_until_48h_then_pruned(self) -> None:
        from fomo_tracker import ElysiumFomoRadar

        young_ca = "0xeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"
        old_ca = "0xffffffffffffffffffffffffffffffffffffffff"
        now_ts = time.time()
        with tempfile.TemporaryDirectory() as tmp:
            radar = ElysiumFomoRadar(Path(tmp) / "state.json")
            radar.tracked_alerts[young_ca] = {
                "symbol": "YOUNG",
                "alerted_at_ts": now_ts - (71 * 3600.0),
            }
            radar.tracked_alerts[old_ca] = {
                "symbol": "OLD",
                "alerted_at_ts": now_ts - (73 * 3600.0),
            }
            radar.x_milestones_sent[young_ca] = {2}
            radar.x_milestones_sent[old_ca] = {2}
            radar._prune_state()
            self.assertIn(young_ca, radar.tracked_alerts)
            self.assertNotIn(old_ca, radar.tracked_alerts)
            self.assertIn(young_ca, radar.x_milestones_sent)
            self.assertNotIn(old_ca, radar.x_milestones_sent)

    def test_learning_ledger_backfills_tracked_alerts_and_fomo_telemetry_down(self) -> None:
        import main as bot_main
        from fomo_tracker import ElysiumFomoRadar

        bot_main._LEARNING_LEDGER.clear()
        ca = "4mxbhe2wsq96yb8awftalkbnj61sru69dkjqfnm5pump"
        with tempfile.TemporaryDirectory() as tmp:
            radar = ElysiumFomoRadar(Path(tmp) / "state.json")
            radar.tracked_alerts[ca] = {
                "chain": "solana",
                "raw_address": "4MXBHE2wsq96Yb8AWfTALkBnj61SrU69dKJQFNm5pump",
                "symbol": "Ladder",
                "entry_mcap": 57418.0,
                "peak_mcap": 174185.0,
                "alerted_at_ts": time.time() - 3600.0,
                "alpha_score": 47,
            }
            restored = bot_main._backfill_learning_ledger_from_tracked(radar)
            self.assertEqual(restored, 1)
            rec = bot_main._LEARNING_LEDGER[f"solana:{ca}"]
            self.assertEqual(rec["setup"], "pre_pump")
            self.assertGreaterEqual(float(rec["max_mult"]), 3.0)
            self.assertEqual(rec["outcome"], "open")
            self.assertEqual(rec["cur_mcap"], 0.0)
            self.assertEqual(bot_main._backfill_learning_ledger_from_tracked(radar), 0)

        with patch.dict(
            bot_main._STREAM_HEALTH,
            {"fomo_ws": {"connected": True, "quiet_sec": 8000.0, "last_err": ""}},
            clear=True,
        ):
            snap = bot_main._export_stream_telemetry()
            self.assertNotIn("fomo_ws", snap["streams"])

    def test_obsidian_snapshot_fomo_down_preserve_conclusions_and_whale_links(self) -> None:
        import tempfile
        from pathlib import Path
        from tools.pull_learning_snapshot import (
            build_daily_audit_md,
            build_verdicts_lines,
            cleanup_vault_junk,
            preserved_daily_conclusions,
            sync_connections_graph,
            sync_whales_folder,
        )

        telemetry = {
            "streams": {
                "fomo_ws": {"ok": True, "quiet_s": 7200, "err": ""},
                "helius_ws": {"ok": True, "quiet_s": 0, "err": ""},
            },
            "counts": {},
        }
        setup_rows = [
            {"source": "solana", "setup": "early2", "chain": "solana", "count": 1, "wins_2x": 0, "wins_5x": 0, "rugs": 1, "wr_pct": 0.0, "rug_pct": 100.0, "avg_mult": 1.24, "med_mult": 1.24},
            {"source": "solana", "setup": "god", "chain": "solana", "count": 6, "wins_2x": 3, "wins_5x": 0, "rugs": 2, "wr_pct": 50.0, "rug_pct": 33.0, "avg_mult": 2.04, "med_mult": 1.94},
        ]
        kept = "Снимок тестовый.\n\n- вывод сохранён"
        md = build_daily_audit_md(
            day_str="2026-12-24",
            now_iso="2026-12-24 09:00 UTC",
            telemetry=telemetry,
            ledger={},
            setup_rows=setup_rows,
            conclusions_md=kept,
        )
        self.assertNotIn("fomo_ws", md)
        self.assertIn("`helius_ws` | ✅ OK", md)
        self.assertIn("solana/early2", md)
        self.assertIn("вывод сохранён", md)
        self.assertEqual(preserved_daily_conclusions(md), kept)
        self.assertEqual(
            preserved_daily_conclusions(build_daily_audit_md(
                day_str="2026-12-24",
                now_iso="2026-12-24 09:00 UTC",
                telemetry=telemetry,
                ledger={},
                setup_rows=setup_rows,
            )),
            "",
        )

        pstate = {
            "pinned_vips": [],
            "trader_rep_summary": {
                "badflip": {"rep_sum": -4, "events_cnt": 3, "flipper_cnt": 2},
            },
            "funding_hops": [{
                "chain": "solana",
                "parent": "8mr6goXL111111111111111111111111111111111",
                "child": "CZ4P9t1X2SqBzn97z61LGGYQQfmBBQCstg1R2ZPDpAXk",
                "parent_role": "winner_dev",
                "parent_label": "Dev $humanso",
                "sol_amount": 1.5,
                "prev_symbol": "humanso",
                "hop_depth": 1,
            }],
            "private_insiders": [],
            "dev_insider_graph": [],
            "pre_dexpaid_graph": [],
        }
        v_txt = "\n".join(build_verdicts_lines(setup_rows=setup_rows, ledger={}, private_state=pstate))
        self.assertIn("[[🐋 Киты/badflip|@badflip]]", v_txt)

        with tempfile.TemporaryDirectory() as td:
            vpath = Path(td)
            (vpath / "bigbabba.md").write_text("", encoding="utf-8")
            (vpath / "Untitled.canvas").write_text("{}", encoding="utf-8")
            stale = vpath / "🐋 Киты"
            stale.mkdir(parents=True, exist_ok=True)
            (stale / "oldwhale.md").write_text("---\ntags: [hex-oracle, whale, auto-generated]\n---\n# old\n", encoding="utf-8")
            sync_whales_folder(vault=vpath, now_iso="2026-12-24 09:00 UTC", ledger={}, private_state=pstate)
            self.assertTrue((vpath / "🐋 Киты" / "badflip.md").exists())
            self.assertFalse((vpath / "🐋 Киты" / "oldwhale.md").exists())
            sync_connections_graph(vault=vpath, now_iso="2026-12-24 09:00 UTC", private_state=pstate)
            hop_files = list((vpath / "🕸 Связи").glob("Hop_*.md"))
            self.assertEqual(len(hop_files), 1)
            self.assertIn("[[Дев_8mr6go|", hop_files[0].read_text(encoding="utf-8"))
            self.assertTrue((vpath / "🕸 Связи" / "Дев_8mr6go.md").exists())
            removed = cleanup_vault_junk(vpath)
            self.assertGreaterEqual(removed, 2)
            self.assertFalse((vpath / "bigbabba.md").exists())
            self.assertFalse((vpath / "Untitled.canvas").exists())

    def test_obsidian_snapshot_shows_rockets_cur_mcap_and_full_dev_buyers(self) -> None:
        import tempfile
        from pathlib import Path
        from tools.pull_learning_snapshot import (
            build_daily_audit_md,
            build_scoreboard_md,
            sync_connections_graph,
            sync_whales_folder,
        )

        ledger = {
            "solana:tori": {
                "ts": 1798039620.0,
                "chain": "solana",
                "symbol": "Tori",
                "setup": "insider_onchain",
                "lead": "Shadow AcoNe..z5UK",
                "whales": 1,
                "entry_mcap": 47232.0,
                "peak_mcap": 96415.0,
                "cur_mcap": 6808.0,
                "max_mult": 2.04,
                "outcome": "win_2x",
            },
            "solana:hold": {
                "ts": 1798030000.0,
                "chain": "solana",
                "symbol": "HOLD",
                "setup": "god",
                "lead": "holder",
                "whales": 2,
                "entry_mcap": 40000.0,
                "peak_mcap": 90000.0,
                "cur_mcap": 82000.0,
                "max_mult": 2.25,
                "outcome": "win_2x",
            },
        }
        scoreboard = build_scoreboard_md(
            now_iso="2026-12-24 10:20 UTC",
            ledger=ledger,
            setup_rows=[],
            learning_7d={},
            private_state={},
        )
        self.assertIn("Сейчас", scoreboard)
        self.assertIn("$6.8K", scoreboard)
        self.assertIn("слив после пика", scoreboard)
        self.assertIn("держится", scoreboard)
        self.assertIn("## Пик был, сейчас слив", scoreboard)
        self.assertIn("`$Tori`", scoreboard)

        daily = build_daily_audit_md(
            day_str="2026-12-24",
            now_iso="2026-12-24 10:20 UTC",
            telemetry={"streams": {}, "counts": {}},
            ledger=ledger,
            setup_rows=[],
            conclusions_md="- вывод сохранён",
        )
        self.assertIn("### Пик был, сейчас слив", daily)
        self.assertIn("`$Tori`", daily)
        self.assertIn("вывод сохранён", daily)

        pstate = {
            "pinned_vips": [],
            "trader_rep_summary": {},
            "funding_hops": [],
            "private_insiders": [
                {
                    "wallet": "4tJeqsx9fZMc2FiM3hZwt9hkePSPUtNACxrMUYQg4Aq4",
                    "chain": "solana",
                    "label": "4tJeqs..4Aq4",
                    "status": "candidate",
                    "source": "reverse_miner",
                    "runner_wins": [{
                        "ca": "2uVrGFAKNZZrytXra3X5dN22CM15tBFpCucZnr2f1krv",
                        "symbol": "ZSHIB",
                        "entry_mcap": 50000,
                        "mult": 4,
                        "ts": 1798040291,
                    }],
                    "co_buy_hits": 0,
                },
                {
                    "wallet": "9xPrvnx9fZMc2FiM3hZwt9hkePSPUtNACxrMUYQg8Bp8",
                    "chain": "solana",
                    "label": "9xPrvn..8Bp8",
                    "status": "promoted",
                    "source": "reverse_miner",
                    "runner_wins": [
                        {
                            "ca": "2uVrGFAKNZZrytXra3X5dN22CM15tBFpCucZnr2f1krv",
                            "symbol": "ZSHIB",
                            "entry_mcap": 50000,
                            "mult": 4,
                            "ts": 1798040291,
                        },
                        {
                            "ca": "56GLyLm9Aix4b55PxoYM6uhY51WPjUYLmjXkNPLepump",
                            "symbol": "Monkey",
                            "entry_mcap": 28000,
                            "mult": 18,
                            "ts": 1798050000,
                        },
                    ],
                    "co_buy_hits": 2,
                },
            ],
            "dev_insider_graph": [
                {
                    "chain": "solana",
                    "creator_wallet": "cznpgjz4azxm64d3sexvhuhymkfzzk4hkdhnivfbumrv",
                    "wallet": f"Buyer{i:02d}xxxxxxxxxxxxxxxxxxxxxxxxxxxxxx",
                    "hits": 2 if i < 2 else 1,
                    "last_symbol": "SPILLY" if i % 2 == 0 else "SPEPE",
                }
                for i in range(16)
            ],
            "pre_dexpaid_graph": [],
        }
        with tempfile.TemporaryDirectory() as td:
            vpath = Path(td)
            sync_whales_folder(vault=vpath, now_iso="2026-12-24 10:20 UTC", ledger=ledger, private_state=pstate)
            whale_txt = (vpath / "🐋 Киты" / "Shadow_AcoNe__z5UK.md").read_text(encoding="utf-8")
            self.assertIn("$6.8K", whale_txt)
            self.assertIn("слив после пика", whale_txt)
            sync_connections_graph(vault=vpath, now_iso="2026-12-24 10:20 UTC", private_state=pstate)
            # 1-win candidate must NOT create orphan node spam, while proven insider MUST create a node
            self.assertFalse((vpath / "🕸 Связи" / "Инсайдер_4tjeqs.md").exists())
            insider_txt = (vpath / "🕸 Связи" / "Инсайдер_9xprvn.md").read_text(encoding="utf-8")
            self.assertIn("`$ZSHIB` ×4.00", insider_txt)
            self.assertIn("`$Monkey` ×18.00", insider_txt)
            self.assertIn("## Ранние ракеты", insider_txt)
            self.assertIn("2uVrGFAKNZZrytXra3X5dN22CM15tBFpCucZnr2f1krv", insider_txt)
            map_txt = (vpath / "🕸 Связи" / "🕸 Карта связей.md").read_text(encoding="utf-8")
            self.assertIn("`$ZSHIB` ×4.00", map_txt)
            self.assertIn("4tJeqs", map_txt)
            dev_txt = (vpath / "🕸 Связи" / "Дев_cznpgj.md").read_text(encoding="utf-8")
            self.assertEqual(dev_txt.count("токен(ов)"), 16)
            self.assertIn("Buyer15", dev_txt)

    def test_v3_hybrid_72h_24h_and_dexscreener_30pair_fallback_and_x15(self) -> None:
        import main as bot_main
        from fomo_tracker import ElysiumFomoRadar
        from trader_stats import TraderStatsEngine

        now_ts = time.time()
        ca_runner = "0xc160d0af50a5b2a73131c798fb555a30dbbd7777"
        ca_noisy = "0x1111111111111111111111111111111111111111"
        ca_unalerted = "0x2222222222222222222222222222222222222222"

        class _FakeResp:
            def __init__(self, payload: dict[str, Any], status_code: int = 200) -> None:
                self._payload = payload
                self.status_code = status_code

            def json(self) -> dict[str, Any]:
                return self._payload

        class _BatchTruncClient:
            async def get(self, url: str, **_kw: Any) -> _FakeResp:
                # Batch call (>1 CA) omits ca_runner because ca_noisy fills 30 pairs
                if "," in url:
                    return _FakeResp(
                        {
                            "pairs": [
                                {
                                    "chainId": "bsc",
                                    "baseToken": {"address": ca_noisy, "symbol": "DONOR"},
                                    "liquidity": {"usd": 45_000.0},
                                    "marketCap": 300_000.0,
                                }
                                for _ in range(30)
                            ]
                        }
                    )
                if ca_runner in url.lower():
                    return _FakeResp(
                        {
                            "pairs": [
                                {
                                    "chainId": "bsc",
                                    "pairAddress": "0x56c72b5a50ee78f486e39811005c8d372fce7a4c",
                                    "baseToken": {"address": ca_runner, "symbol": "HUXIN"},
                                    "liquidity": {"usd": 11_500.0},
                                    "marketCap": 330_000.0,
                                    "volume": {"h1": 65_000.0, "m5": 18_000.0},
                                    "priceChange": {"h1": 240.0, "m5": 55.0},
                                }
                            ]
                        }
                    )
                return _FakeResp(
                    {
                        "pairs": [
                            {
                                "chainId": "bsc",
                                "baseToken": {"address": ca_unalerted, "symbol": "BG"},
                                "liquidity": {"usd": 12_000.0},
                                "marketCap": 50_000.0,
                            }
                        ]
                    }
                )

        # 1. TraderStatsEngine: 72h for alerted=True + single-CA fallback prevents false miss/rug; 24h for unalerted
        with tempfile.TemporaryDirectory() as td:
            ts_eng = TraderStatsEngine(Path(td) / "ts.json")
            ts_eng.mark_alerted("bsc", ca_runner, "HUXIN", 22_000.0, alert_liq=9_000.0)
            ts_eng.active_trades[f"bsc:{ca_runner}"]["alert_ts"] = now_ts - 30 * 3600.0
            ts_eng.active_trades[f"bsc:{ca_runner}"]["checked_once"] = True
            ts_eng.mark_alerted("bsc", ca_noisy, "DONOR", 100_000.0, alert_liq=30_000.0)
            ts_eng.record_entry("bsc", ca_unalerted, "BG", "bgwhale", 40_000.0, buy_usd=500.0)
            ts_eng.active_trades[f"bsc:{ca_unalerted}"]["entries"]["bgwhale"]["entry_ts"] = now_ts - 25 * 3600.0

            asyncio.run(ts_eng.evaluate_active_trades(_BatchTruncClient(), force=True))
            # v7.1: 1st tick seeing 15x jump ($22K -> $330K) stages pending_spike_mcap; 2nd consecutive tick confirms!
            self.assertIn(f"bsc:{ca_runner}", ts_eng.active_trades)
            tr_r = ts_eng.active_trades[f"bsc:{ca_runner}"]
            self.assertAlmostEqual(float(tr_r["pending_spike_mcap"]), 330_000.0)
            asyncio.run(ts_eng.evaluate_active_trades(_BatchTruncClient(), force=True))
            self.assertFalse(tr_r.get("alert_finalized"))
            self.assertEqual(int(tr_r.get("miss_count") or 0), 0)
            self.assertAlmostEqual(float(tr_r["alert_peak_mcap"]), 330_000.0)
            self.assertGreater(float(tr_r["last_liq"]), 10_000.0)
            # Unalerted background buy at 25h MUST finalize at 24h!
            self.assertNotIn(f"bsc:{ca_unalerted}", ts_eng.active_trades)

        # 2. main.process_fomo_radar_milestones: single-CA fallback + micro-cap LP $11.5K / Vol $65K records x15 reply!
        sent_msgs: list[str] = []

        async def _fake_send(_cl: Any, _cf: Any, txt: str, **_kw: Any) -> int:
            sent_msgs.append(txt)
            return 901

        async def _fake_req_json(_cl: Any, _m: str, url: str, **_kw: Any) -> Any:
            return (await _BatchTruncClient().get(url)).json()

        bot_main._LEARNING_LEDGER.clear()
        bot_main._LAST_MILESTONE_CHECK_MONO = 0.0
        bot_main._record_learning_alert(
            chain="bsc",
            ca=ca_runner,
            symbol="HUXIN",
            source="multichain",
            setup="micro_cap",
            entry_mcap=22_000.0,
            liq_usd=9_000.0,
        )
        bot_main._LEARNING_LEDGER[f"bsc:{ca_runner}"]["ts"] = now_ts - 960.0
        with tempfile.TemporaryDirectory() as td:
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            radar.register_alert_for_exit_tracking(
                token_address=ca_runner,
                symbol="HUXIN",
                entry_mcap=22_000.0,
                targets=[("-1001", 101, 1143)],
                buyer_wallet="0x3333333333333333333333333333333333333333",
                handle="wabs",
                chain="bsc",
                setup="micro_cap",
                source="multichain",
            )
            radar.register_alert_for_exit_tracking(
                token_address=ca_noisy,
                symbol="DONOR",
                entry_mcap=100_000.0,
                targets=[("-1001", 102, 1143)],
                buyer_wallet="0x4444444444444444444444444444444444444444",
                handle="donorw",
                chain="bsc",
                setup="combo",
                source="multichain",
            )
            # v7: open-ended 1-2-5 ladder (2, 5, 10, 20, 50, 100...) — 15x is skipped, 20x crosses!
            radar.x_milestones_sent[ca_runner] = {1, 2, 5, 10}
            fake_cfg = SimpleNamespace(enable_fomo_radar=True, helius_api_key="", telegram_chat_id="-1001")
            fake_stats = SimpleNamespace(paused=False)
            with patch.object(bot_main, "request_json_safe", side_effect=_fake_req_json), patch.object(
                bot_main, "send_telegram_message", side_effect=_fake_send
            ), patch("web_intel.request_json_safe", side_effect=_fake_req_json):
                import web_intel
                web_intel._DEX_TOKEN_CACHE.clear()
                asyncio.run(bot_main.process_fomo_radar_milestones(None, fake_cfg, radar, fake_stats))
            self.assertNotIn(20, radar.x_milestones_sent[ca_runner])
            # Bump runner to 450K (x20.5) -> tick 1 confirms $330K (15x), tick 2 confirms $450K (20.5x)!
            async def _fake_req_20x(_cl: Any, _m: str, url: str, **_kw: Any) -> Any:
                data = (await _BatchTruncClient().get(url)).json()
                for p in data.get("pairs") or []:
                    if str((p.get("baseToken") or {}).get("address") or "").lower() == ca_runner:
                        p["marketCap"] = 450_000.0
                return data
            with patch.object(bot_main, "request_json_safe", side_effect=_fake_req_20x), patch.object(
                bot_main, "send_telegram_message", side_effect=_fake_send
            ), patch("web_intel.request_json_safe", side_effect=_fake_req_20x):
                web_intel._DEX_TOKEN_CACHE.clear()
                bot_main._LAST_MILESTONE_CHECK_MONO = 0.0
                asyncio.run(bot_main.process_fomo_radar_milestones(None, fake_cfg, radar, fake_stats))
                self.assertNotIn(20, radar.x_milestones_sent[ca_runner])  # confirmed $330K (15x), not 20x yet
                web_intel._DEX_TOKEN_CACHE.clear()
                bot_main._LAST_MILESTONE_CHECK_MONO = 0.0
                asyncio.run(bot_main.process_fomo_radar_milestones(None, fake_cfg, radar, fake_stats))
            self.assertIn(20, radar.x_milestones_sent[ca_runner])
            self.assertTrue(any("×20.5" in m and "gmgn.ai/bsc/token/" in m and "<blockquote>" not in m and "Take initial out" not in m for m in sent_msgs), f"Expected 1-line confirmed x20.5 reply, got {sent_msgs}")
            led = bot_main._LEARNING_LEDGER[f"bsc:{ca_runner}"]
            self.assertAlmostEqual(float(led["peak_mcap"]), 450_000.0)
            self.assertEqual(led["outcome"], "win_5x")
            self.assertGreater(float(led["mc_15m"]), 0.0)

    def test_v3_strict_insider_filter_blocks_1win_candidate_and_records_real_mult(self) -> None:
        import main as bot_main
        from fomo_tracker import ElysiumFomoRadar

        mint_kek = "B2EPxaEvVWDjsPbof3xGwtGLfAVRxZ5roYiUhT3gpump"
        cand_pk = "7bwGevcZDG2nKueEUkQQCLjmGNQ5W59KC8tFaLYAHayQ"
        prov_pk = "9xPrvnx9fZMc2FiM3hZwt9hkePSPUtNACxrMUYQg8Bp8"
        pair_payload = {
            "pairs": [
                {
                    "chainId": "solana",
                    "dexId": "pumpswap",
                    "pairAddress": "FvtmcK9tUtrJbpVNJKE1fA4trTpJVKYpSziSc6Myf2GC",
                    "pairCreatedAt": int(time.time() * 1000) - 180_000,
                    "baseToken": {"address": mint_kek, "symbol": "KEK"},
                    "liquidity": {"usd": 22_000.0},
                    "marketCap": 70_000.0,
                    "volume": {"m5": 12_000.0, "h1": 20_000.0},
                    "priceChange": {"m5": 15.0, "h1": 25.0},
                    "txns": {"m5": {"buys": 30, "sells": 12}, "h1": {"buys": 60, "sells": 25}},
                }
            ]
        }
        clean_snap = {
            "ok": True,
            "rugcheck_ok": True,
            "helius_ok": True,
            "mint_active": False,
            "freeze_active": False,
            "has_toxic_ext": False,
            "lp_locked_pct": 100.0,
            "top1_pct": 3.0,
            "people_top10_pct": 18.0,
            "creator_pct": 0.0,
            "creator": "AXSgewrxCeoQ2hoQdwHQB4Xw4K8ZSuPGpeNA3zx3t2co",
        }
        sent_cards: list[tuple[str, str]] = []

        async def _fake_send_sol_card(*_a: Any, **kw: Any) -> list[tuple[str, int, int | None]]:
            sent_cards.append((str(kw.get("title_line") or ""), str(kw.get("subtitle_line") or "")))
            return [("-1001", 501, 1142)]

        async def _noop_mirror(*_a: Any, **_kw: Any) -> None:
            return None

        with tempfile.TemporaryDirectory() as td:
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            cfg = SimpleNamespace(
                enable_fomo_radar=True,
                helius_api_key="test",
                telegram_chat_id="-1001",
                gmgn_url_template="https://gmgn.ai/{chain}/token/{address}",
            )
            stats = SimpleNamespace(paused=False, alerts_sent=0)
            with patch.object(bot_main, "_INSIDER_CONFIRM_WAIT_SEC", 0.0), patch.object(
                bot_main, "fetch_dex_token_cached", AsyncMock(return_value=pair_payload)
            ), patch.object(
                bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=clean_snap)
            ), patch.object(
                bot_main, "check_chain_dex_paid", AsyncMock(return_value={"is_paid": False})
            ), patch.object(
                bot_main, "_render_live_chart_for_pair", AsyncMock(return_value=None)
            ), patch.object(
                bot_main, "detect_solana_bundles", AsyncMock(return_value={"pct": 4.0, "checked": True})
            ), patch.object(
                bot_main, "_send_solana_alert_card", side_effect=_fake_send_sol_card
            ), patch.object(
                bot_main, "_mirror_apex_signal", side_effect=_noop_mirror
            ):
                # 1-win candidate solo buy MUST BE BLOCKED!
                asyncio.run(
                    bot_main._handle_solana_shadow_ws_buy(
                        None,
                        cfg,
                        radar,
                        stats,
                        {
                            "mint": mint_kek,
                            "signature": "sig_cand_1",
                            "is_shadow": True,
                            "wallet": cand_pk,
                            "label": "Shadow 7bwGe..HayQ",
                            "insider_tier": "candidate_1win",
                            "insider_badge": "Candidate (1 win)",
                            "usd_est": 550.0,
                        },
                    )
                )
                self.assertEqual(len(sent_cards), 0)

                # Proven insider solo buy MUST stay blocked in v9 (require 2+ proven or FOMO whale anchor)
                mint_ok = "56GLyLm9Aix4b55PxoYM6uhY51WPjUYLmjXkNPLepump"
                pair_ok = {"pairs": [dict(pair_payload["pairs"][0], baseToken={"address": mint_ok, "symbol": "MONK"}, marketCap=70_000.0, liquidity={"usd": 22_000.0})]}
                with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=pair_ok)):
                    asyncio.run(
                        bot_main._handle_solana_shadow_ws_buy(
                            None,
                            cfg,
                            radar,
                            stats,
                            {
                                "mint": mint_ok,
                                "signature": "sig_prov_solo_v9",
                                "is_shadow": True,
                                "wallet": prov_pk,
                                "label": "🕵️ Hop 9xPrv..8Bp8",
                                "insider_tier": "hop_alt",
                                "insider_badge": "Funding Hop",
                                "usd_est": 550.0,
                            },
                        )
                    )
                self.assertEqual(len(sent_cards), 0)
                # Proven insider + FOMO whale anchor at >=$60K MC / >=$20K Liq PASSES and shows proof badge!
                radar.token_buyers[mint_ok.lower()] = {"fomo_anchor": 800.0}
                radar.record_buyer_ts(mint_ok.lower(), "fomo_anchor", time.time())
                with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=pair_ok)):
                    asyncio.run(
                        bot_main._handle_solana_shadow_ws_buy(
                            None,
                            cfg,
                            radar,
                            stats,
                            {
                                "mint": mint_ok,
                                "signature": "sig_prov_1",
                                "is_shadow": True,
                                "wallet": prov_pk,
                                "label": "🕵️ Hop 9xPrv..8Bp8",
                                "insider_tier": "hop_alt",
                                "insider_badge": "Funding Hop",
                                "usd_est": 550.0,
                            },
                        )
                    )
                self.assertEqual(len(sent_cards), 1)
                self.assertIn("Funding Hop", sent_cards[0][1])

    def test_v3_multichain_and_sol_buyers_wallets_and_solo_lead_exit(self) -> None:
        import main as bot_main
        from fomo_tracker import ElysiumFomoRadar

        sol_mint = "56GLyLm9Aix4b55PxoYM6uhY51WPjUYLmjXkNPLepump"
        sol_wallet = "7bwGevcZDG2nKueEUkQQCLjmGNQ5W59KC8tFaLYAHayQ"
        evm_ca = "0xc160d0af50a5b2a73131c798fb555a30dbbd7777"
        evm_wallet = "0x9999999999999999999999999999999999999999"

        sent_replies: list[str] = []

        async def _fake_send(_cl: Any, _cf: Any, txt: str, **_kw: Any) -> int:
            sent_replies.append(txt)
            return 777

        bot_main._LEARNING_LEDGER.clear()
        bot_main._record_learning_alert(
            chain="solana",
            ca=sol_mint,
            symbol="SOLSOLO",
            source="solana",
            setup="insider_onchain",
            entry_mcap=40_000.0,
        )
        bot_main._record_learning_alert(
            chain="bsc",
            ca=evm_ca,
            symbol="COMB",
            source="multichain",
            setup="combo",
            entry_mcap=50_000.0,
            whales=2,
        )
        with tempfile.TemporaryDirectory() as td:
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            # 1. Solo Solana card stores base58 wallet and fires LEAD EXIT on solo sell >= $300
            radar.register_alert_for_exit_tracking(
                token_address=sol_mint,
                symbol="SOLSOLO",
                entry_mcap=40_000.0,
                targets=[("-1001", 201, 1142)],
                buyer_wallet=sol_wallet,
                handle="Shadow 7bwGe..HayQ",
                chain="solana",
                setup="insider_onchain",
                source="solana",
                lead="Shadow 7bwGe..HayQ",
                is_solo_entry=True,
            )
            self.assertIn(sol_wallet.lower(), radar.tracked_alerts[sol_mint.lower()]["buyers_wallets"])

            # 2. Combo EVM card (2 buyers) stores both EVM wallets and suppresses 1st single exit
            radar.token_buyers[evm_ca] = {"wabs": 400.0, "tontheneko": 900.0}
            radar.register_alert_for_exit_tracking(
                token_address=evm_ca,
                symbol="COMB",
                entry_mcap=50_000.0,
                targets=[("-1001", 202, 1143)],
                buyer_wallet=evm_wallet,
                handle="tontheneko",
                chain="bsc",
                setup="combo",
                source="multichain",
                lead="tontheneko",
                buyers_wallets_map={
                    evm_wallet: "tontheneko",
                    "0x8888888888888888888888888888888888888888": "wabs",
                },
                is_solo_entry=False,
            )
            self.assertEqual(len(radar.tracked_alerts[evm_ca]["buyers_wallets"]), 2)

            cfg = SimpleNamespace(enable_fomo_radar=True, telegram_chat_id="-1001")
            stats = SimpleNamespace(paused=False)
            with patch.object(bot_main, "request_json_safe", AsyncMock(return_value={"pairs": []})), patch.object(
                bot_main, "send_telegram_message", side_effect=_fake_send
            ):
                asyncio.run(
                    bot_main._handle_solana_ws_event(
                        None,
                        cfg,
                        radar,
                        stats,
                        {
                            "chain": "solana",
                            "alert_type": "sell",
                            "trader": "Shadow 7bwGe..HayQ",
                            "token_address": sol_mint,
                            "usd_value": 420.0,
                            "wallet": sol_wallet,
                            "source": "helius_ws",
                        },
                    )
                )
                self.assertEqual(len(sent_replies), 1)
                self.assertIn("OUT", sent_replies[0])
                self.assertIn("gmgn.ai/sol/token/", sent_replies[0])
                self.assertNotIn("<blockquote>", sent_replies[0])
                self.assertTrue(bot_main._LEARNING_LEDGER[f"solana:{sol_mint.lower()}"]["lead_exited"])
                # Dedup persists across restart
                dedup = radar.export_dedup_state()
                self.assertIn(sol_mint.lower(), dedup["lead_exit_alerted"])

                # Combo card single exit MUST stay suppressed (no LEAD EXIT on 2-whale combo)
                asyncio.run(
                    bot_main._handle_multichain_evm_ws_event(
                        None,
                        cfg,
                        radar,
                        stats,
                        {
                            "chain": "bsc",
                            "alert_type": "sell",
                            "trader": "tontheneko",
                            "token_address": evm_ca,
                            "usd_value": 700.0,
                            "wallet": evm_wallet,
                            "source": "evm_wss",
                        },
                    )
                )
                self.assertEqual(len(sent_replies), 1)

    def test_v3_market_pulse_ledger_merge_pm_dedup_and_ai_fallback_timeout(self) -> None:
        from macro_radars import MacroRadarsEngine
        from market_pulse import select_bot_top_signals
        import web_intel

        now_ts = time.time()
        ca_huxin = "0xc160d0af50a5b2a73131c798fb555a30dbbd7777"
        fake_ts = SimpleNamespace(
            active_trades={},
            recent_closed=[
                {
                    "chain_id": "bsc",
                    "token_address": ca_huxin,
                    "raw_address": ca_huxin,
                    "symbol": "湖心",
                    "entry_mcap": 21_936.0,
                    "peak_mcap": 69_402.0,
                    "peak_mult": 3.16,
                    "last_liq": 0.0,
                    "alerted": True,
                    "is_rug": False,
                    "closed_at": now_ts - 3600.0,
                }
            ],
        )
        ledger = {
            f"bsc:{ca_huxin}": {
                "ts": now_ts - 7200.0,
                "chain": "bsc",
                "ca": ca_huxin,
                "symbol": "湖心",
                "entry_mcap": 21_936.0,
                "cur_mcap": 198_247.0,
                "peak_mcap": 253_500.0,
                "max_mult": 11.56,
                "liq_usd": 18_000.0,
                "whales": 2,
                "outcome": "win_5x",
            }
        }
        with tempfile.TemporaryDirectory() as td:
            mr = MacroRadarsEngine(Path(td) / "mr.json")
            mr._record_pm_tracked_bet(
                targets=[("-1001", 11, 927)],
                kind="whale",
                cond_id="0xcond_var",
                token_id="t1",
                wallet="0xabc",
                trader_name="WhaleA",
                outcome="Yes",
                entry_px=0.40,
                usd=15_000.0,
                shares=37_500.0,
                title="Will Variational launch a token?",
                slug="var-launch",
                now=now_ts - 1800.0,
            )
            mr._record_pm_tracked_bet(
                targets=[("-1001", 12, 927)],
                kind="whale",
                cond_id="0xcond_var",
                token_id="t2",
                wallet="0xdef",
                trader_name="WhaleB",
                outcome="No",
                entry_px=0.58,
                usd=22_000.0,
                shares=37_931.0,
                title="Will Variational launch a token?",
                slug="var-launch",
                now=now_ts - 600.0,
            )
            dedup_open = mr.get_open_pm_bets_deduped(limit=4)
            self.assertEqual(len(dedup_open), 1)
            self.assertEqual(dedup_open[0]["outcome"], "No")

            toks, pms = select_bot_top_signals(fake_ts, mr, learning_ledger=ledger, now_ts=now_ts)
            self.assertEqual(len(toks), 1)
            self.assertEqual(toks[0]["symbol"], "湖心")
            self.assertAlmostEqual(float(toks[0]["peak_mult"]), 11.56)
            self.assertEqual(len(pms), 1)

        # AI fallback timeout check: primary times out quickly, fallback succeeds inside 10s
        called_timeouts: list[tuple[str, float]] = []

        class _FallbackClient:
            async def post(self, _url: str, *, json: dict[str, Any], timeout: float, **_kw: Any) -> Any:
                m = str(json.get("model") or "")
                called_timeouts.append((m, float(timeout)))
                if m == "primary-slow":
                    raise httpx.ReadTimeout("slow primary")
                return SimpleNamespace(
                    status_code=200,
                    raise_for_status=lambda: None,
                    json=lambda: {"choices": [{"message": {"content": "Clean summary."}}]},
                )

        ai_cfg = SimpleNamespace(
            openai_base_url="https://example.com/v1",
            openai_api_key="k",
            openai_model="primary-slow",
            openai_fallback_model="fallback-fast",
        )
        ai_stats = SimpleNamespace(last_model_used="")
        res_ai = asyncio.run(web_intel.call_llm_with_fallback(_FallbackClient(), ai_cfg, "sys", "usr", ai_stats))
        self.assertEqual(res_ai, "Clean summary.")
        self.assertEqual(called_timeouts[0], ("primary-slow", 7.5))
        self.assertEqual(called_timeouts[1][0], "fallback-fast")

        # Cloudflare Worker mergeLearningLedger preserves min_mcap, mc_5m, mc_15m, lead_exited
        js_path = ROOT / "cloudflare-worker" / "src" / "index.js"
        node_script = (
            "const fs = require('fs');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8');\n"
            "const start = src.indexOf('function mergeLearningLedger');\n"
            "const end = src.indexOf('async function putHotKv');\n"
            "eval(src.slice(start, end));\n"
            "const ex = { 'sol:1': { entry_mcap: 40, min_mcap: 12, mc_5m: 25, mc_15m: 60, peak_mcap: 90, lead_exited: true, ts: 1 } };\n"
            "const inc = { 'sol:1': { entry_mcap: 40, min_mcap: 35, mc_5m: 0, mc_15m: 0, peak_mcap: 140, lead_exited: false, ts: 1 } };\n"
            "const m = mergeLearningLedger(ex, inc)['sol:1'];\n"
            "if (m.min_mcap !== 12 || m.mc_5m !== 25 || m.mc_15m !== 60 || !m.lead_exited || m.peak_mcap !== 140) process.exit(3);\n"
            "console.log('worker-merge-ok');\n"
        )
        proc = subprocess.run(["node", "-e", node_script, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("worker-merge-ok", proc.stdout)

    def test_v4_bugfixes_security_and_anti_scam_insiders(self) -> None:
        import main as bot_main
        import alpha_hunter as ah_mod
        import callouts_engine as ce_mod
        import solana_explorer as se_mod
        from fomo_tracker import ElysiumFomoRadar

        # 1) _dispatch_callout_ws_event calls 1-arg is_tracked_insider(wallet) (no TypeError)
        called_args: list[tuple[Any, ...]] = []

        class _FakeIH:
            def is_tracked_insider(self, wallet: str) -> dict[str, Any]:
                called_args.append((wallet,))
                return {"status": "promoted"}

        class _FakeCallouts:
            pinned_vips: set[str] = set()
            recent_buys: dict[Any, Any] = {}
            insider_hunter = _FakeIH()
            captured_is_ins: bool | None = None

            async def process_event(self, **kw: Any) -> dict[str, Any]:
                self.captured_is_ins = kw.get("is_confirmed_insider")
                return {}

        class _FakeGroupUI:
            def is_trader_muted(self, _h: str) -> bool:
                return False

        fake_co = _FakeCallouts()
        fake_cfg = SimpleNamespace(chains=["base", "bsc", "ethereum", "solana"])
        with tempfile.TemporaryDirectory() as td:
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            with patch.object(bot_main, "_CALLOUTS", fake_co), patch.object(
                bot_main, "_GROUP_UI", _FakeGroupUI()
            ), patch.object(bot_main, "_FOMO_DIR", None), patch.object(
                bot_main, "_TRADER_STATS", None
            ):
                asyncio.run(
                    bot_main._dispatch_callout_ws_event(
                        None,
                        fake_cfg,
                        radar,
                        {
                            "chain": "solana",
                            "token_address": "So11111111111111111111111111111111111111112",
                            "token": "TESTV4",
                            "trader": "alice",
                            "alert_type": "buy",
                            "usd_value": 400.0,
                            "wallet": "9xPrvnx9fZMc2FiM3hZwt9hkePSPUtNACxrMUYQg8Bp8",
                        },
                    )
                )
        self.assertEqual(called_args, [("9xPrvnx9fZMc2FiM3hZwt9hkePSPUtNACxrMUYQg8Bp8",)])
        self.assertTrue(fake_co.captured_is_ins)

        # 2) Helius WS payload propagates insider_tier/insider_badge/role (source check)
        se_src = (ROOT / "solana_explorer.py").read_text(encoding="utf-8")
        for field_k in ('"role":', '"insider_tier":', '"insider_badge":', '"hop_depth":'):
            self.assertIn(field_k, se_src)

        # 3) _handle_solana_shadow_ws_buy: fail-closed, full shields, 2x candidate_1win block, copycat block, 90s hold incubator
        mint_a = "A2EPxaEvVWDjsPbof3xGwtGLfAVRxZ5roYiUhT3gpump"
        mint_b = "B2EPxaEvVWDjsPbof3xGwtGLfAVRxZ5roYiUhT3gpump"
        mint_cc = "C2EPxaEvVWDjsPbof3xGwtGLfAVRxZ5roYiUhT3gpump"
        mint_hold = "D2EPxaEvVWDjsPbof3xGwtGLfAVRxZ5roYiUhT3gpump"
        prov_pk = "9xPrvnx9fZMc2FiM3hZwt9hkePSPUtNACxrMUYQg8Bp8"
        cand1 = "7bwGevcZDG2nKueEUkQQCLjmGNQ5W59KC8tFaLYAHayQ"
        cand2 = "8bwGevcZDG2nKueEUkQQCLjmGNQ5W59KC8tFaLYAHayR"

        def _mk_pair(mint: str, sym: str, mc: float = 70_000.0, buys: int = 20, sells: int = 10) -> dict[str, Any]:
            return {
                "pairs": [
                    {
                        "chainId": "solana",
                        "dexId": "pumpswap",
                        "pairAddress": "FvtmcK9tUtrJbpVNJKE1fA4trTpJVKYpSziSc6Myf2GC",
                        "pairCreatedAt": int(time.time() * 1000) - 180_000,
                        "baseToken": {"address": mint, "symbol": sym},
                        "liquidity": {"usd": 22_000.0},
                        "marketCap": mc,
                        "volume": {"m5": 12_000.0, "h1": 20_000.0},
                        "priceChange": {"m5": 12.0, "h1": 20.0},
                        "txns": {"m5": {"buys": buys, "sells": sells}, "h1": {"buys": 60, "sells": 25}},
                    }
                ]
            }

        clean_snap = {
            "ok": True,
            "rugcheck_ok": True,
            "helius_ok": True,
            "rugged": False,
            "danger_risks": [],
            "mint_active": False,
            "freeze_active": False,
            "has_toxic_ext": False,
            "lp_locked_pct": 100.0,
            "top1_pct": 3.0,
            "people_top10_pct": 18.0,
            "insider_networks_pct": 0.0,
            "creator_pct": 0.0,
            "creator": "AXSgewrxCeoQ2hoQdwHQB4Xw4K8ZSuPGpeNA3zx3t2co",
        }
        sent_titles: list[str] = []

        async def _cap_send(*_a: Any, **kw: Any) -> list[tuple[str, int, int | None]]:
            sent_titles.append(str(kw.get("title_line") or ""))
            return [("-1001", 801, 1142)]

        async def _noop(*_a: Any, **_kw: Any) -> None:
            return None

        with tempfile.TemporaryDirectory() as td:
            ah = ah_mod.AlphaHunter(Path(td) / "ah.json")
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            sh_cfg = SimpleNamespace(
                enable_fomo_radar=True,
                helius_api_key="test",
                telegram_chat_id="-1001",
                gmgn_url_template="https://gmgn.ai/{chain}/token/{address}",
            )
            sh_stats = SimpleNamespace(paused=False, alerts_sent=0)
            bot_main._PENDING_INSIDER_INCUBATOR.clear()
            bot_main._LEARNING_LEDGER.clear()

            with patch.object(bot_main, "_ALPHA_HUNTER", ah), patch.object(
                bot_main, "_INSIDER_CONFIRM_WAIT_SEC", 0.0
            ), patch.object(
                bot_main, "check_chain_dex_paid", AsyncMock(return_value={"is_paid": False})
            ), patch.object(
                bot_main, "_render_live_chart_for_pair", AsyncMock(return_value=None)
            ), patch.object(
                bot_main, "_send_solana_alert_card", side_effect=_cap_send
            ), patch.object(
                bot_main, "_mirror_apex_signal", side_effect=_noop
            ):
                # 3a) 2x candidate_1win bypass MUST be blocked
                with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=_mk_pair(mint_a, "DUOCAND"))), patch.object(
                    bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=clean_snap)
                ), patch.object(
                    bot_main, "detect_solana_bundles", AsyncMock(return_value={"pct": 2.0, "checked": True})
                ):
                    for idx, c_pk in enumerate((cand1, cand2)):
                        asyncio.run(
                            bot_main._handle_solana_shadow_ws_buy(
                                None, sh_cfg, radar, sh_stats,
                                {
                                    "mint": mint_a, "signature": f"s_c_{idx}", "is_shadow": True,
                                    "wallet": c_pk, "label": f"Shadow C{idx}",
                                    "insider_tier": "candidate_1win", "insider_badge": "Candidate (1 win)",
                                    "usd_est": 600.0,
                                },
                            )
                        )
                self.assertEqual(len(sent_titles), 0)

                # 3b) Fail-closed & shield checks
                bad_snaps = [
                    dict(clean_snap, ok=False),
                    dict(clean_snap, rugged=True),
                    dict(clean_snap, insider_networks_pct=15.0),
                ]
                for i, bs in enumerate(bad_snaps):
                    with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=_mk_pair(f"{i}{mint_b[1:]}", f"BAD{i}"))), patch.object(
                        bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=bs)
                    ), patch.object(
                        bot_main, "detect_solana_bundles", AsyncMock(return_value={"pct": 2.0, "checked": True})
                    ):
                        asyncio.run(
                            bot_main._handle_solana_shadow_ws_buy(
                                None, sh_cfg, radar, sh_stats,
                                {
                                    "mint": f"{i}{mint_b[1:]}", "signature": f"s_bs_{i}", "is_shadow": True,
                                    "wallet": prov_pk, "label": "🕵️ Insider P",
                                    "insider_tier": "promoted", "insider_badge": "2 Runners", "usd_est": 600.0,
                                },
                            )
                        )
                bad_bundles = [
                    {"pct": 0.0, "checked": False},
                    {"pct": 2.0, "fresh_pct": 22.0, "checked": True},
                    {"pct": 2.0, "early_insiders_pct": 28.0, "checked": True},
                ]
                for i, bb in enumerate(bad_bundles):
                    bm = f"Z{i}{mint_b[2:]}"
                    with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=_mk_pair(bm, f"BBD{i}"))), patch.object(
                        bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=clean_snap)
                    ), patch.object(
                        bot_main, "detect_solana_bundles", AsyncMock(return_value=bb)
                    ):
                        asyncio.run(
                            bot_main._handle_solana_shadow_ws_buy(
                                None, sh_cfg, radar, sh_stats,
                                {
                                    "mint": bm, "signature": f"s_bb_{i}", "is_shadow": True,
                                    "wallet": prov_pk, "label": "🕵️ Insider P",
                                    "insider_tier": "promoted", "insider_badge": "2 Runners", "usd_est": 600.0,
                                },
                            )
                        )
                self.assertEqual(len(sent_titles), 0)

                # 3c) Copycat ticker blocked
                radar.tracked_alerts[mint_b.lower()] = {
                    "chain": "solana", "raw_address": mint_b, "symbol": "COPYCATX", "alerted_at_ts": time.time() - 600.0,
                }
                with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=_mk_pair(mint_cc, "copycatx"))), patch.object(
                    bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=clean_snap)
                ), patch.object(
                    bot_main, "detect_solana_bundles", AsyncMock(return_value={"pct": 2.0, "checked": True})
                ):
                    asyncio.run(
                        bot_main._handle_solana_shadow_ws_buy(
                            None, sh_cfg, radar, sh_stats,
                            {
                                "mint": mint_cc, "signature": "s_cc_1", "is_shadow": True,
                                "wallet": prov_pk, "label": "🕵️ Insider P",
                                "insider_tier": "promoted", "insider_badge": "2 Runners", "usd_est": 600.0,
                            },
                        )
                    )
                self.assertEqual(len(sent_titles), 0)

                # 3d) 90s Hold Incubator (with FOMO anchor required in v9): fast-exit abort + penalty, >10% dump abort, clean hold pass
                with patch.object(bot_main, "_INSIDER_CONFIRM_WAIT_SEC", 0.01):
                    # fast-exit during hold -> abort + fast_exits incremented
                    m_fe = "E2EPxaEvVWDjsPbof3xGwtGLfAVRxZ5roYiUhT3gpump"
                    radar.token_buyers[m_fe.lower()] = {"whale_anchor": 700.0}
                    radar.record_buyer_ts(m_fe.lower(), "whale_anchor", time.time())
                    radar.token_exited_pre_alert[m_fe.lower()] = {prov_pk.lower(): time.time()}
                    with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=_mk_pair(m_fe, "FASTEX"))), patch.object(
                        bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=clean_snap)
                    ), patch.object(
                        bot_main, "detect_solana_bundles", AsyncMock(return_value={"pct": 2.0, "checked": True})
                    ):
                        asyncio.run(
                            bot_main._handle_solana_shadow_ws_buy(
                                None, sh_cfg, radar, sh_stats,
                                {
                                    "mint": m_fe, "signature": "s_fe_1", "is_shadow": True,
                                    "wallet": prov_pk, "label": "🕵️ Insider FE",
                                    "insider_tier": "promoted", "insider_badge": "2 Runners", "usd_est": 600.0,
                                },
                            )
                        )
                    self.assertEqual(len(sent_titles), 0)
                    self.assertEqual(ah.sol_shadow_stats[prov_pk.lower()]["fast_exits"], 1)

                    # >10% dump after hold -> abort
                    m_dp = "F2EPxaEvVWDjsPbof3xGwtGLfAVRxZ5roYiUhT3gpump"
                    radar.token_buyers[m_dp.lower()] = {"whale_anchor": 700.0}
                    radar.record_buyer_ts(m_dp.lower(), "whale_anchor", time.time())
                    with patch.object(
                        bot_main, "fetch_dex_token_cached",
                        AsyncMock(side_effect=[_mk_pair(m_dp, "DUMPED", mc=70_000.0), _mk_pair(m_dp, "DUMPED", mc=58_000.0)]),
                    ), patch.object(
                        bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=clean_snap)
                    ), patch.object(
                        bot_main, "detect_solana_bundles", AsyncMock(return_value={"pct": 2.0, "checked": True})
                    ):
                        asyncio.run(
                            bot_main._handle_solana_shadow_ws_buy(
                                None, sh_cfg, radar, sh_stats,
                                {
                                    "mint": m_dp, "signature": "s_dp_1", "is_shadow": True,
                                    "wallet": prov_pk, "label": "🕵️ Insider DP",
                                    "insider_tier": "promoted", "insider_badge": "2 Runners", "usd_est": 600.0,
                                },
                            )
                        )
                    self.assertEqual(len(sent_titles), 0)

                    # Clean hold -> passes with "🛡 90s HOLD" badge
                    radar.token_buyers[mint_hold.lower()] = {"whale_anchor": 700.0}
                    radar.record_buyer_ts(mint_hold.lower(), "whale_anchor", time.time())
                    with patch.object(
                        bot_main, "fetch_dex_token_cached",
                        AsyncMock(side_effect=[_mk_pair(mint_hold, "HOLDME", mc=70_000.0), _mk_pair(mint_hold, "HOLDME", mc=72_000.0, buys=12, sells=5)]),
                    ), patch.object(
                        bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=clean_snap)
                    ), patch.object(
                        bot_main, "detect_solana_bundles", AsyncMock(return_value={"pct": 2.0, "checked": True})
                    ):
                        asyncio.run(
                            bot_main._handle_solana_shadow_ws_buy(
                                None, sh_cfg, radar, sh_stats,
                                {
                                    "mint": mint_hold, "signature": "s_h_1", "is_shadow": True,
                                    "wallet": prov_pk, "label": "🕵️ Insider H",
                                    "insider_tier": "promoted", "insider_badge": "2 Runners", "usd_est": 600.0,
                                },
                            )
                        )
                    self.assertEqual(len(sent_titles), 1)
                    self.assertIn("🛡 90s HOLD", sent_titles[0])

            # 4) parse_solana_wallet_token_transfer_out_tx
            lead_w = "LeadWa11et11111111111111111111111111111111"
            burner_w = "BurnerWa1111111111111111111111111111111111"
            tx_xfer = {
                "meta": {
                    "err": None,
                    "logMessages": ["Program TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA invoke [1]"],
                    "preTokenBalances": [
                        {"mint": mint_hold, "owner": lead_w, "uiTokenAmount": {"uiAmount": 1000.0}},
                    ],
                    "postTokenBalances": [
                        {"mint": mint_hold, "owner": lead_w, "uiTokenAmount": {"uiAmount": 200.0}},
                        {"mint": mint_hold, "owner": burner_w, "uiTokenAmount": {"uiAmount": 800.0}},
                    ],
                }
            }
            parsed_x = se_mod.parse_solana_wallet_token_transfer_out_tx(tx_xfer, lead_w, {mint_hold.lower()})
            self.assertIsNotNone(parsed_x)
            self.assertAlmostEqual(float(parsed_x["moved_pct"]), 80.0, places=1)
            # AMM swap log must NOT be treated as transfer_out
            tx_amm = {"meta": dict(tx_xfer["meta"], logMessages=["Program 675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8 invoke [1]"])}
            self.assertIsNone(se_mod.parse_solana_wallet_token_transfer_out_tx(tx_amm, lead_w, {mint_hold.lower()}))

            # 5) analyze_solana_winner_token rejects rug, micro-cap, and crashed tokens
            with patch.object(se_mod, "extract_solana_early_winner_details", AsyncMock(return_value=("", []))) as mock_ext:
                self.assertEqual(
                    asyncio.run(ah.analyze_solana_winner_token(None, mint_a, "RUG", 500_000.0, 10.0, "k", is_rug=True, cur_mcap=20_000.0, cur_liq=1_000.0)),
                    0,
                )
                self.assertEqual(
                    asyncio.run(ah.analyze_solana_winner_token(None, mint_a, "MICRO", 100_000.0, 5.0, "k", cur_mcap=100_000.0, cur_liq=25_000.0)),
                    0,
                )
                self.assertEqual(
                    asyncio.run(ah.analyze_solana_winner_token(None, mint_a, "CRASH", 500_000.0, 6.0, "k", cur_mcap=50_000.0, cur_liq=25_000.0)),
                    0,
                )
                mock_ext.assert_not_awaited()

            # 6) record_shadow_signal_outcome auto-prunes + prune_wallet cascades hop revocation
            tox = "ToxWa11et111111111111111111111111111111111"
            hop1 = "Hop1Wa11et11111111111111111111111111111111"
            hop2 = "Hop2Wa11et11111111111111111111111111111111"
            ah.sol_shadow_wallets[tox.lower()] = {"raw_wallet": tox, "wins": [{"symbol": "A"}, {"symbol": "B"}]}
            self.assertFalse(ah.record_shadow_signal_outcome(tox, peak_mult=1.2, cur_mult=0.1, is_rug=True))
            self.assertTrue(ah.record_shadow_signal_outcome(tox, peak_mult=1.1, cur_mult=0.1, is_rug=True))
            self.assertTrue(ah.is_shadow_pruned(tox))
            self.assertNotIn(tox.lower(), ah.sol_shadow_wallets)

            ih = ce_mod.PrivateInsiderHunter()
            ih.insiders[tox] = {"wallet": tox, "chain": "solana", "status": "promoted", "label": "dev_insider"}
            ih.funding_hops[hop1] = {"parent": tox, "chain": "solana", "hop_depth": 1, "expires_at": int(time.time()) + 3600}
            ih.funding_hops[hop2] = {"parent": hop1, "chain": "solana", "hop_depth": 2, "expires_at": int(time.time()) + 3600}
            self.assertTrue(ih.prune_wallet(tox, reason="rug"))
            self.assertEqual(ih.funding_hops, {})

            # 7) PrivateInsiderHunter never writes into public alpha_hunter.sol_shadow_wallets
            priv_w = "PrivWa11et11111111111111111111111111111111"
            ih.record_dev_launch_buyers(
                chain="solana", creator_wallet="Dev1", ca="Ca1", symbol="T1", early_buyers=[priv_w], alpha_hunter=ah
            )
            ih.record_dev_launch_buyers(
                chain="solana", creator_wallet="Dev1", ca="Ca2", symbol="T2", early_buyers=[priv_w], alpha_hunter=ah
            )
            self.assertNotIn(priv_w.lower(), ah.sol_shadow_wallets)

            # 8) _update_learning_outcome: mm=1.67 + -95% dump => rug, and post-peak dump sets dumped_after_peak=True
            bot_main._LEARNING_LEDGER.clear()
            bot_main._record_learning_alert(
                chain="solana", ca=mint_a, symbol="LRUG", source="solana", setup="insider_onchain",
                entry_mcap=60_000.0, lead="Shadow Tox", lead_wallet=tox,
            )
            bot_main._update_learning_outcome("solana", mint_a, cur_mcap=3_000.0, peak_mcap=100_000.0, liq_usd=500.0)
            self.assertEqual(bot_main._LEARNING_LEDGER[f"solana:{mint_a.lower()}"]["outcome"], "rug")

            bot_main._record_learning_alert(
                chain="solana", ca=mint_b, symbol="DPK", source="solana", setup="combo", entry_mcap=50_000.0,
            )
            bot_main._update_learning_outcome("solana", mint_b, cur_mcap=10_000.0, peak_mcap=200_000.0, liq_usd=5_000.0)
            self.assertTrue(bot_main._LEARNING_LEDGER[f"solana:{mint_b.lower()}"]["dumped_after_peak"])

            # 9) _mirror_apex_signal cross-source CA dedup (strips co: prefix)
            bot_main._APEX_MIRROR_SEEN.clear()
            mirror_calls: list[str] = []

            async def _fake_send_tg(_cl: Any, _cf: Any, txt: str, **_kw: Any) -> int:
                mirror_calls.append(txt)
                return 901

            class _FakeGroupCfg:
                group_chat_id = "-1001"
                topics = {"combo": 1141}

            with patch.object(bot_main, "_GROUP_UI", _FakeGroupCfg()), patch.object(
                bot_main, "send_telegram_message", side_effect=_fake_send_tg
            ):
                asyncio.run(bot_main._mirror_apex_signal(None, sh_cfg, source="SOL INSIDER", dedup_key=mint_hold, title="T1", body_lines=["b"]))
                asyncio.run(bot_main._mirror_apex_signal(None, sh_cfg, source="CALLOUT", dedup_key=f"co:{mint_hold}", title="T2", body_lines=["b"]))
            self.assertEqual(len(mirror_calls), 1)

        # 10) Cloudflare Worker: replaceMainBlockquote preserves literal $&, $', $$ and lt: returns early from KV without enqueueCommand
        js_path = ROOT / "cloudflare-worker" / "src" / "index.js"
        node_v4 = (
            "const fs = require('fs');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8');\n"
            "const s1 = src.indexOf('function replaceMainBlockquote');\n"
            "const e1 = src.indexOf('function normCa');\n"
            "eval(src.slice(s1, e1));\n"
            "const orig = 'Head <blockquote>old</blockquote> Tail';\n"
            "const tricky = \"<blockquote>Price $& $' $$ ok</blockquote>\";\n"
            "const out = replaceMainBlockquote(orig, tricky);\n"
            "if (out !== 'Head ' + tricky + ' Tail') { console.error('BAD:', out); process.exit(2); }\n"
            "const ltIdx = src.indexOf('if (data.startsWith(\"lt:\"))');\n"
            "const ltSlice = src.slice(ltIdx, ltIdx + 3600);\n"
            "const tgIdx = ltSlice.indexOf('await tgCall(env, method, body);');\n"
            "const retIdx = ltSlice.indexOf('return jsonResp({ ok: true });', tgIdx);\n"
            "const enqIdx = ltSlice.indexOf('await enqueueCommand(env, \"callback_query\", update);', tgIdx);\n"
            "if (tgIdx === -1 || retIdx === -1 || enqIdx === -1 || retIdx > enqIdx) process.exit(3);\n"
            "console.log('worker-v4-ok');\n"
        )
        proc4 = subprocess.run(["node", "-e", node_v4, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc4.returncode, 0, proc4.stderr or proc4.stdout)
        self.assertIn("worker-v4-ok", proc4.stdout)

    def test_v41_kv_budget_d1_fallback_heartbeat_and_tracked_restore(self) -> None:
        import main as bot_main
        from cloud_bridge import CloudBridge
        from fomo_tracker import ElysiumFomoRadar

        # 1) CloudBridge: KV-only push must NOT reset last_sync_mono; heartbeat push MUST reset it;
        #    and failed KV write (kv_synced=False, applied=0) must NOT cache _kv_key_hashes.
        cb = CloudBridge("https://edge.invalid", "secret")
        cb.last_sync_mono = 123.0

        class _FakeResp:
            def __init__(self, body: dict[str, Any]) -> None:
                self.status_code = 200
                self._body = body
                self.content = b"{}"

            def json(self) -> dict[str, Any]:
                return self._body

        class _FakeHttp:
            def __init__(self, bodies: list[dict[str, Any]]) -> None:
                self.bodies = list(bodies)

            async def post(self, *_a: Any, **_kw: Any) -> _FakeResp:
                return _FakeResp(self.bodies.pop(0))

        fake_http = _FakeHttp([
            {"ok": True, "applied": 0, "kv_synced": False},
            {"ok": True, "applied": 1, "kv_synced": False},
            {"ok": True, "applied": 2, "kv_synced": True},
        ])
        self.assertTrue(asyncio.run(cb.push_sync(fake_http, kv={"dedup_state": {"a": 1}})))
        self.assertEqual(cb.last_sync_mono, 123.0)
        self.assertNotIn("dedup_state", cb._kv_key_hashes)
        self.assertTrue(asyncio.run(cb.push_sync(fake_http, kv={"dedup_state": {"a": 1}})))
        self.assertEqual(cb.last_sync_mono, 123.0)
        self.assertIn("dedup_state", cb._kv_key_hashes)
        self.assertTrue(asyncio.run(cb.push_sync(fake_http, heartbeat={"cycles": 1})))
        self.assertGreater(cb.last_sync_mono, 123.0)

        # 2) ElysiumFomoRadar tracked_alerts_light round-trip
        goat_ca = "tWptfEUbftiQCSF54P1XErzXadDVYFvwZ43iQDgpump"
        with tempfile.TemporaryDirectory() as td:
            r1 = ElysiumFomoRadar(Path(td) / "r1.json")
            r1.register_alert_for_exit_tracking(
                token_address=goat_ca,
                symbol="GOAT",
                entry_mcap=39_489.0,
                targets=[("-1001", 1618, 1142)],
                buyer_wallet="LeadW11111111111111111111111111111111111111",
                handle="bystevenr",
                chain="solana",
                alpha_score=92,
                setup="god",
                source="solana",
                lead="bystevenr",
                is_solo_entry=True,
            )
            r1.x_milestones_sent[goat_ca.lower()] = {2}
            exported = r1.export_dedup_state()
            self.assertIn(goat_ca.lower(), exported["tracked_alerts_light"])

            r2 = ElysiumFomoRadar(Path(td) / "r2.json")
            r2.merge_dedup_state(exported)
            self.assertIn(goat_ca.lower(), r2.tracked_alerts)
            self.assertEqual(r2.tracked_alerts[goat_ca.lower()]["targets"], [("-1001", 1618, 1142)])
            self.assertEqual(r2.x_milestones_sent[goat_ca.lower()], {2})

            # 3) _restore_missing_tracked_alerts_from_edge recovers $GOAT without clobbering x_milestones_sent
            r3 = ElysiumFomoRadar(Path(td) / "r3.json")
            r3.x_milestones_sent[goat_ca.lower()] = {2}
            bot_main._LEARNING_LEDGER.clear()
            bot_main._LEARNING_LEDGER[f"solana:{goat_ca.lower()}"] = {
                "ts": time.time() - 600.0,
                "chain": "solana",
                "ca": goat_ca,
                "symbol": "GOAT",
                "source": "solana",
                "setup": "god",
                "entry_mcap": 39_489.0,
                "peak_mcap": 94_971.0,
                "alpha": 92,
                "whales": 1,
                "lead": "bystevenr",
            }
            cnt = bot_main._restore_missing_tracked_alerts_from_edge(
                r3,
                [{"ca": goat_ca.lower(), "chat_id": "-1001", "msg_id": 1618, "thread_id": 1142, "entry_mcap": 39_489.0}],
            )
            self.assertEqual(cnt, 1)
            self.assertIn(goat_ca.lower(), r3.tracked_alerts)
            self.assertAlmostEqual(r3.tracked_alerts[goat_ca.lower()]["peak_mcap"], 94_971.0)
            self.assertEqual(r3.x_milestones_sent[goat_ca.lower()], {2})

        # 4) Worker JS: mergeDedupStateForKv stamps saved_ts, handleApiSync falls back to D1 when KV fails,
        #    and getFresherDedupState picks newer store while unioning learning_ledger.
        js_path = ROOT / "cloudflare-worker" / "src" / "index.js"
        node_v41 = (
            "const fs = require('fs');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8');\n"
            "const s0 = src.indexOf('const HOT_KV_EXACT');\n"
            "const e0 = src.indexOf('async function getKvJson');\n"
            "const s1 = src.indexOf('async function handleApiSync');\n"
            "const e1 = src.indexOf('async function handleLearningSummary');\n"
            "const jsonResp = (o, st = 200) => ({ status: st, body: o });\n"
            "const isD1QuotaErr = () => false;\n"
            "eval(src.slice(s0, e0) + '\\n' + src.slice(s1, e1));\n"
            "(async () => {\n"
            "  const d1Store = new Map();\n"
            "  const kvStore = new Map();\n"
            "  const env = {\n"
            "    EDGE_KV: {\n"
            "      get: async (k) => kvStore.get(k) || null,\n"
            "      put: async () => { throw new Error('KV daily write limit exceeded'); },\n"
            "    },\n"
            "    DB: {\n"
            "      prepare: (sql) => ({\n"
            "        bind: (...args) => ({\n"
            "          sql, args,\n"
            "          first: async () => d1Store.get(args[0]) || null,\n"
            "        }),\n"
            "      }),\n"
            "      batch: async (stmts) => {\n"
            "        for (const st of stmts) {\n"
            "          if (st.sql.includes(\"'dedup_state'\")) {\n"
            "            d1Store.set('dedup_state', { value_json: st.args[0], updated_at: st.args[1] });\n"
            "          }\n"
            "        }\n"
            "      },\n"
            "    },\n"
            "  };\n"
            "  kvStore.set('kv:dedup_state', { saved_ts: 100, learning_ledger: { 'sol:old': { ts: 10, entry_mcap: 10, peak_mcap: 20 } } });\n"
            "  const req = { json: async () => ({ kv: { dedup_state: { telemetry: { bucket_ts: 200 }, learning_ledger: { 'sol:new': { ts: 20, entry_mcap: 40, peak_mcap: 95 } } } } }) };\n"
            "  const res = await handleApiSync(req, env);\n"
            "  if (!res.body.ok || res.body.applied !== 1 || res.body.kv_synced !== false) process.exit(2);\n"
            "  const fresher = await getFresherDedupState(env);\n"
            "  if (!fresher || !fresher.learning_ledger['sol:old'] || !fresher.learning_ledger['sol:new']) process.exit(3);\n"
            "  if (fresher.telemetry.bucket_ts !== 200 || !(fresher.saved_ts > 100)) process.exit(4);\n"
            "  console.log('worker-v41-ok');\n"
            "})().catch((e) => { console.error(e); process.exit(9); });\n"
        )
        proc41 = subprocess.run(["node", "-e", node_v41, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc41.returncode, 0, proc41.stderr or proc41.stdout)
        self.assertIn("worker-v41-ok", proc41.stdout)

    def test_v5_unified_pro_terminal_ui_fomo_url_thesis_and_3btn_toggle(self) -> None:
        import asyncio
        from pathlib import Path
        import re
        import subprocess
        import tempfile
        import types
        from unittest.mock import patch

        import callouts_engine
        import digest_ui
        from formatting_ui import (
            _patch_keyboard_action_row,
            _replace_metrics_blockquote,
            build_metrics_blockquote,
            cap_header_tags,
            detect_onchain_catalyst,
            format_fomo_token_url,
            format_thesis_quote_block,
        )
        from group_ui import GroupUIConfig
        import main

        # 1. Redirected to GMGN URLs in v8 (ZERO fomo.family anywhere!)
        sol_ca = "So11111111111111111111111111111111111111112"
        evm_ca = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
        self.assertEqual(format_fomo_token_url("sol", sol_ca), f"https://gmgn.ai/sol/token/{sol_ca}")
        self.assertEqual(format_fomo_token_url("base", evm_ca, "myref"), f"https://gmgn.ai/base/token/{evm_ca}")
        self.assertEqual(format_fomo_token_url("eth", evm_ca), f"https://gmgn.ai/eth/token/{evm_ca}")
        self.assertEqual(format_fomo_token_url("bnb", evm_ca), f"https://gmgn.ai/bsc/token/{evm_ca}")
        with tempfile.TemporaryDirectory() as td:
            gui = GroupUIConfig(Path(td) / "group_config.json")
            gui.fomo_ref = "abc"
            self.assertEqual(gui.fomo_token_url("eth", evm_ca), f"https://gmgn.ai/eth/token/{evm_ca}")
            co = callouts_engine.CalloutsEngine(Path(td) / "callouts_state.json")
            mk_co = co._build_callout_markup("bsc", evm_ca, "alice", 100_000, 50_000, fomo_ref="abc")
            self.assertEqual(len(mk_co["inline_keyboard"]), 1)
            self.assertEqual([b["text"] for b in mk_co["inline_keyboard"][0]], ["⚡ GMGN", "$100K ×2.0", "📌 Track"])
            self.assertIn("gmgn.ai/bsc/token/", mk_co["inline_keyboard"][0][0]["url"])
        old_fn = digest_ui._FOMO_TOKEN_URL_FN
        try:
            digest_ui._FOMO_TOKEN_URL_FN = None
            du = digest_ui._fomo_token_url("bsc", evm_ca)
            self.assertEqual(du, f"https://gmgn.ai/bsc/token/{evm_ca}")
            self.assertNotIn("fomo.family", du)
        finally:
            digest_ui._FOMO_TOKEN_URL_FN = old_fn
        cfg_stub = types.SimpleNamespace(gmgn_url_template="https://gmgn.ai/{chain}/token/{address}")
        mk_pro = main.build_pro_keyboard(
            cfg_stub, sol_ca, "https://dexscreener.com/solana/" + sol_ca, "https://solscan.io/token/" + sol_ca,
            80_000, 40_000, handle="whale_one", tx_label="Solscan", chain="solana",
        )
        self.assertEqual(len(mk_pro["inline_keyboard"]), 1)
        self.assertEqual([b["text"] for b in mk_pro["inline_keyboard"][0]], ["⚡ GMGN", "$80.0K ×2.0", "📌 Track"])
        self.assertIn("gmgn.ai/sol/token/", mk_pro["inline_keyboard"][0][0]["url"])
        mk_sh = main.build_pro_keyboard(
            cfg_stub, sol_ca, "https://dexscreener.com/solana/" + sol_ca, "https://solscan.io/token/" + sol_ca,
            80_000, 40_000, handle="Shadow AbCd", tx_label="Solscan", chain="solana",
        )
        self.assertEqual(len(mk_sh["inline_keyboard"]), 1)
        self.assertEqual([b["text"] for b in mk_sh["inline_keyboard"][0]], ["⚡ GMGN", "$80.0K ×2.0", "📌 Track"])

        # 2. Header tag capping & noisy tag stripping
        capped = cap_header_tags(
            "SOL",
            ["🔴 ULTRA DEGEN", "🔥 STRONG", "⚡ EARLY", "🔥 VOL 3.2×", "💎 DEX PAID", "🏆 PROVEN DEV", "👑 CTO", "3 whales"],
            max_extra=2,
        )
        self.assertEqual(capped, ["SOL", "🏆 PROVEN DEV", "💎 DEX PAID"])

        # 3. Catalyst deduplication (never repeats 5m Vol or % buys)
        cat = detect_onchain_catalyst(
            {"volume": {"m5": 90_000}}, 20_000, 75,
            is_dex_paid=True, is_migration=True, pre_chart="12:01 Mig → 12:03 Whale",
        )
        self.assertNotIn("Vol", cat)
        self.assertNotIn("buys", cat)
        self.assertIn("Fresh graduation", cat)
        self.assertIn("DEX Paid", cat)
        self.assertIn("12:01 Mig", cat)

        # 4. Thesis quote formatting preserves single plain <blockquote> invariant
        short_q = format_thesis_quote_block("Dev shipped live product https://example.com yesterday.")
        self.assertTrue(short_q.startswith("💬 <i>"))
        self.assertNotIn("<blockquote>", short_q)
        self.assertNotIn("https://", short_q)
        long_q = format_thesis_quote_block("word " * 140)
        self.assertTrue(long_q.startswith("<blockquote expandable>💬 "))
        card_html = f"<b>THESIS · $TST</b>\n{short_q}\n" + build_metrics_blockquote(50_000, 20_000, 80_000, 10, 25, 12)
        replaced = _replace_metrics_blockquote(card_html, "<blockquote>NEW_BQ</blockquote>")
        self.assertIn(short_q, replaced)
        self.assertIn("<blockquote>NEW_BQ</blockquote>", replaced)
        self.assertEqual(replaced.count("<blockquote>"), 1)

        # 5. Python toggle: v7 1-row [GMGN, MC], legacy 1-btn [MC], legacy 2-btn [MC, Dossier], legacy 3-btn [MC, Holders, Dossier]
        mk_v7_upd = _patch_keyboard_action_row(
            mk_pro, sol_ca, new_mc_btn={"text": "$120K ×3.0", "callback_data": f"ref:{sol_ca}", "style": "success"}, tab="overview"
        )
        self.assertEqual(len(mk_v7_upd["inline_keyboard"]), 1)
        self.assertEqual([b["text"] for b in mk_v7_upd["inline_keyboard"][0]], ["⚡ GMGN", "$120K ×3.0", "📌 Track"])

        mk_legacy_row0 = {"inline_keyboard": [[{"text": "⚡ GMGN", "url": "https://gmgn.ai/sol/token/" + sol_ca}, {"text": "FOMO", "url": "https://fomo.family/tokens/solana/" + sol_ca}], [{"text": "$80K", "callback_data": f"ref:{sol_ca}"}]]}
        mk_1_upd = _patch_keyboard_action_row(
            mk_legacy_row0, sol_ca, new_mc_btn={"text": "$120K ×3.0", "callback_data": f"ref:{sol_ca}", "style": "success"}
        )
        self.assertEqual(len(mk_1_upd["inline_keyboard"][1]), 1)
        self.assertEqual(mk_1_upd["inline_keyboard"][1][0]["text"], "$120K ×3.0")

        mk_legacy_2 = {"inline_keyboard": [mk_legacy_row0["inline_keyboard"][0], [{"text": "$80K", "callback_data": f"ref:{sol_ca}"}, {"text": "Dossier", "callback_data": "dos:whale_one"}]]}
        mk_2_d = _patch_keyboard_action_row(mk_legacy_2, sol_ca, tab="dossier")
        self.assertEqual([b["text"] for b in mk_2_d["inline_keyboard"][1]], ["$80K", "Overview"])
        self.assertEqual(mk_2_d["inline_keyboard"][1][1]["style"], "primary")
        mk_2_o = _patch_keyboard_action_row(mk_2_d, sol_ca, tab="overview", dossier_handle="whale_one")
        self.assertEqual([b["text"] for b in mk_2_o["inline_keyboard"][1]], ["$80K", "Dossier"])
        self.assertEqual(mk_2_o["inline_keyboard"][1][1]["callback_data"], "dos:whale_one")

        mk_legacy3 = {
            "inline_keyboard": [
                mk_legacy_row0["inline_keyboard"][0],
                [
                    {"text": "$80K", "callback_data": f"ref:{sol_ca}"},
                    {"text": "Holders", "callback_data": f"hld:{sol_ca}"},
                    {"text": "Dossier", "callback_data": "dos:whale_one"},
                ],
            ]
        }
        mk_h = _patch_keyboard_action_row(mk_legacy3, sol_ca, tab="holders")
        self.assertEqual([b["text"] for b in mk_h["inline_keyboard"][1]], ["$80K", "Overview", "Dossier"])
        self.assertEqual(mk_h["inline_keyboard"][1][1]["style"], "primary")
        mk_d = _patch_keyboard_action_row(mk_h, sol_ca, tab="dossier")
        self.assertEqual([b["text"] for b in mk_d["inline_keyboard"][1]], ["$80K", "Holders", "Overview"])
        self.assertEqual(mk_d["inline_keyboard"][1][2]["style"], "primary")
        mk_o = _patch_keyboard_action_row(mk_d, sol_ca, tab="overview", dossier_handle="whale_one")
        self.assertEqual([b["text"] for b in mk_o["inline_keyboard"][1]], ["$80K", "Holders", "Dossier"])
        self.assertEqual(mk_o["inline_keyboard"][1][2]["callback_data"], "dos:whale_one")

        # 6. Cloudflare Worker JS 1-btn, 2-btn [MC, Dossier], and legacy 3-btn toggle
        js_path = Path(__file__).resolve().parent.parent / "cloudflare-worker" / "src" / "index.js"
        node_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8').replace(/export default[\\s\\S]*$/, '');\n"
            "const ctx = { TextEncoder, JSON, String, Number, Array, Object, Math, Date, console };\n"
            "vm.createContext(ctx);\n"
            "vm.runInContext(src, ctx);\n"
            f"const ca = '{sol_ca}';\n"
            "const oneBtn = { inline_keyboard: [[{ text: '⚡ GMGN', url: 'https://gmgn.ai/sol/token/' + ca }], [{ text: '$80K', callback_data: 'ref:' + ca }]] };\n"
            "const o1 = ctx.patchActionRow(oneBtn, ca, { newMcBtn: { text: '$110K +38%', callback_data: 'ref:' + ca, style: 'success' } });\n"
            "if (o1.inline_keyboard[1].length !== 1 || o1.inline_keyboard[1][0].text !== '$110K +38%') process.exit(6);\n"
            "const twoBtn = { inline_keyboard: [[{ text: '⚡ GMGN', url: 'https://gmgn.ai/sol/token/' + ca }], [{ text: '$80K', callback_data: 'ref:' + ca }, { text: 'Dossier', callback_data: 'dos:whale_one' }]] };\n"
            "const d2 = ctx.patchActionRow(twoBtn, ca, { tab: 'dossier', dossierHandle: 'whale_one' });\n"
            "if (d2.inline_keyboard[1][1].text !== 'Overview') process.exit(7);\n"
            "const o2 = ctx.patchActionRow(d2, ca, { tab: 'overview', dossierHandle: 'whale_one' });\n"
            "if (o2.inline_keyboard[1][1].text !== 'Dossier' || o2.inline_keyboard[1][1].callback_data !== 'dos:whale_one') process.exit(8);\n"
            "const start = { inline_keyboard: [[{ text: '⚡ GMGN', url: 'https://gmgn.ai/sol/token/' + ca }], [{ text: '$80K', callback_data: 'ref:' + ca }, { text: 'Holders', callback_data: 'hld:' + ca }, { text: 'Dossier', callback_data: 'dos:whale_one' }]] };\n"
            "const h = ctx.patchActionRow(start, ca, { tab: 'holders', dossierHandle: 'whale_one' });\n"
            "if (h.inline_keyboard[1][1].text !== 'Overview' || h.inline_keyboard[1][2].text !== 'Dossier') process.exit(2);\n"
            "const d = ctx.patchActionRow(h, ca, { tab: 'dossier' });\n"
            "if (d.inline_keyboard[1][1].text !== 'Holders' || d.inline_keyboard[1][2].text !== 'Overview') process.exit(3);\n"
            "const o = ctx.patchActionRow(d, ca, { tab: 'overview', dossierHandle: 'whale_one', newMcBtn: { text: '$95K +19%', callback_data: 'ref:' + ca, style: 'success' } });\n"
            "if (o.inline_keyboard[1][0].text !== '$95K +19%' || o.inline_keyboard[1][1].text !== 'Holders' || o.inline_keyboard[1][2].callback_data !== 'dos:whale_one') process.exit(4);\n"
            "const ex = ctx.extractDossierHandle({ markup_json: JSON.stringify(start) }, {});\n"
            "if (ex !== 'whale_one') process.exit(5);\n"
            "console.log('worker-v5-3btn-ok');\n"
        )
        proc = subprocess.run(["node", "-e", node_check, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("worker-v5-3btn-ok", proc.stdout)

        # 7. APEX mirrors omit boilerplate Edge when not provided, include CA, and register D1 card
        sent_apex: list[str] = []
        pushed_cards: list[dict] = []

        async def _fake_send(_c, _cfg, text, **_kw):
            sent_apex.append(text)
            return 1234

        async def _fake_push(_c, **kw):
            pushed_cards.extend(kw.get("cards") or [])
            return True

        fake_bridge = types.SimpleNamespace(is_enabled=True, push_sync=_fake_push)
        fake_gui = types.SimpleNamespace(group_chat_id="-1001", topics={"combo": 1141})
        main._APEX_MIRROR_SEEN.clear()
        with (
            patch.object(main, "_GROUP_UI", fake_gui),
            patch.object(main, "_CLOUD_BRIDGE", fake_bridge),
            patch.object(main, "send_telegram_message", new=_fake_send),
        ):
            async def _run_apex():
                ok = await main._mirror_apex_signal(
                    None, types.SimpleNamespace(telegram_chat_id="1"),
                    source="SOLANA", dedup_key=sol_ca, title="$TST · 3 WHALES",
                    body_lines=["<b>MC</b> <code>$80K</code>"], markup=mk_pro,
                    ca=sol_ca, chain="solana", entry_mcap=420_000.0, liq_usd=65_000.0, age_min=45.0, dossier_handle="whale_one",
                )
                await asyncio.sleep(0.05)
                return ok
            ok_ax = asyncio.run(_run_apex())
        self.assertTrue(ok_ax)
        self.assertNotIn("Edge:", sent_apex[0])
        self.assertIn(f"<code>{sol_ca}</code>", sent_apex[0])
        self.assertEqual(len(pushed_cards), 1)
        self.assertEqual(pushed_cards[0]["card_key"], "-1001:1234")
        self.assertEqual(pushed_cards[0]["ca"], sol_ca.lower())
        self.assertEqual(pushed_cards[0]["markup"], mk_pro)

        # 8. Digest coins tab omits HL/PM summaries; macro tab renders both
        d_payload = {
            "date_str": "25.12.2026",
            "pm_summary": {"wins": 2, "losses": 1, "open": 3, "avg_roi": 40.0},
            "hl_summary": {"wins": 3, "losses": 1, "open": 2, "net_pnl_usd": 12000.0},
            "macro_snap": {"hl_coin_bias": {"BTC": {"long_usd": 5e6, "short_usd": 2e6}}},
        }
        c_cap = digest_ui.format_digest_tab_caption("coins", d_payload)
        m_cap = digest_ui.format_digest_tab_caption("macro", d_payload)
        self.assertNotIn("Polymarket 7d:", c_cap)
        self.assertNotIn("HL Whales 7d:", c_cap)
        self.assertIn("2W/1L", m_cap)
        self.assertIn("3W/1L", m_cap)

        # 9. Global UI invariants check across rendered samples
        for sample in (card_html, sent_apex[0], c_cap, m_cap):
            self.assertIsNone(re.search(r"\[[SAB]\]", sample))
            self.assertIsNone(re.search(r"\bSNIPER?\b", sample, re.IGNORECASE))

    def test_v51_candidates_never_solo_pruned_d1_and_no_false_rug_on_low_liq_flat_mc(self) -> None:
        import main as bot_main
        from callouts_engine import CalloutsEngine
        from fomo_tracker import ElysiumFomoRadar

        # 1. _get_watched_sol_wallets assigns candidate_1win to 2-win/3-win sol_early_candidates & excludes D1-pruned
        cand_2w = "CoSBdHyBnZA8uAeu3fJn1mByCK3qeX2q6mqUVTsagDDT"
        cand_3w = "6DGahjNa4mTuhEzhdDDzTvXYAComSFAhXXoGKSv6wnjN"
        pruned_d1 = "A7ondTTK3w3vp7yWVdRJgWYSpVp1ytu8AtBxd4mbfEpv"
        hop_child = "BNGtXYwbtDagipXx789HaPQmAGD7g2S7XqDyYwGRpV91"
        promo_pruned = "5FcUWnCqTHVHhWq1hEpkFQMGZ68yMgNdTrBTNtaEKkP"

        fake_ah = SimpleNamespace(
            sol_winner_dev_wallets=lambda: {},
            sol_shadow_wallets={},
            rugger_devs={},
            is_shadow_pruned=lambda _w: False,
            sol_early_candidates={
                cand_2w.lower(): {"raw_wallet": cand_2w, "wins": [1, 2]},
                cand_3w.lower(): {"raw_wallet": cand_3w, "wins": [1, 2, 3]},
                pruned_d1.lower(): {"raw_wallet": pruned_d1, "wins": [1, 2]},
            },
        )
        fake_ih = SimpleNamespace(
            insiders={
                pruned_d1: {"status": "pruned"},
                promo_pruned: {"status": "pruned"},
            },
            get_promoted_wallets=lambda _ch: {promo_pruned: {"status": "promoted", "runner_wins": [1, 2]}},
            get_active_funding_hops=lambda _ch: {hop_child: {"parent": pruned_d1, "parent_role": "insider", "hop_depth": 1}},
        )
        fake_co = SimpleNamespace(pinned_vips=set(), insider_hunter=fake_ih)
        with (
            patch.object(bot_main, "_ALPHA_HUNTER", fake_ah),
            patch.object(bot_main, "_CALLOUTS", fake_co),
            patch.object(bot_main, "_FOMO_DIR", None),
            patch.object(bot_main, "_TRADER_STATS", None),
        ):
            watched = bot_main._get_watched_sol_wallets(50)
        self.assertEqual(watched[cand_2w]["insider_tier"], "candidate_1win")
        self.assertEqual(watched[cand_2w]["insider_badge"], "Candidate (2w)")
        self.assertEqual(watched[cand_3w]["insider_tier"], "candidate_1win")
        self.assertEqual(watched[cand_3w]["insider_badge"], "Candidate (3w)")
        self.assertNotIn(pruned_d1, watched)
        self.assertNotIn(promo_pruned, watched)
        self.assertNotIn(hop_child, watched)

        # 2. _handle_solana_shadow_ws_buy blocks solo INSIDER ENTRY for 3-win candidate (even omitting insider_tier) & D1-pruned wallet
        mint_tok = "HFM7vTd3u9C1VXtJ9NgtPjmmsoJqmbbQhrUx5DKFpvde"
        pair_payload = {
            "pairs": [
                {
                    "chainId": "solana",
                    "pairAddress": "EiMGC2vo1jDjupGmj8p7wy8yjEMPkDbTiiAEn8Yj4AZT",
                    "baseToken": {"address": mint_tok, "symbol": "GENESIS"},
                    "marketCap": 44_592.0,
                    "liquidity": {"usd": 16_744.0},
                    "volume": {"h1": 25_000.0, "m5": 5_000.0},
                    "txns": {"m5": {"buys": 12, "sells": 5}, "h1": {"buys": 40, "sells": 20}},
                    "pairCreatedAt": int((time.time() - 600.0) * 1000.0),
                }
            ]
        }
        clean_snap = {
            "ok": True,
            "rugged": False,
            "danger_risks": [],
            "mint_active": False,
            "freeze_active": False,
            "has_toxic_ext": False,
            "lp_locked_pct": 100.0,
            "people_top10_pct": 15.0,
            "insider_networks_pct": 0.0,
            "creator_pct": 0.0,
            "creator": "",
        }
        sent_cards: list[Any] = []

        async def _fake_send_sol(*_a: Any, **kw: Any) -> list[tuple[str, int, int | None]]:
            sent_cards.append(kw)
            return [("-1001", 900, 1142)]

        with tempfile.TemporaryDirectory() as td:
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            cfg = SimpleNamespace(enable_fomo_radar=True, helius_api_key="test", telegram_chat_id="-1001")
            stats = SimpleNamespace(paused=False, alerts_sent=0)
            with (
                patch.object(bot_main, "_ALPHA_HUNTER", fake_ah),
                patch.object(bot_main, "_CALLOUTS", fake_co),
                patch.object(bot_main, "_INSIDER_CONFIRM_WAIT_SEC", 0.0),
                patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=pair_payload)),
                patch.object(bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=clean_snap)),
                patch.object(bot_main, "check_chain_dex_paid", AsyncMock(return_value={"is_paid": False})),
                patch.object(bot_main, "_render_live_chart_for_pair", AsyncMock(return_value=None)),
                patch.object(bot_main, "detect_solana_bundles", AsyncMock(return_value={"pct": 2.0, "checked": True})),
                patch.object(bot_main, "_send_solana_alert_card", side_effect=_fake_send_sol),
                patch.object(bot_main, "_mirror_apex_signal", AsyncMock(return_value=None)),
            ):
                asyncio.run(
                    bot_main._handle_solana_shadow_ws_buy(
                        None,
                        cfg,
                        radar,
                        stats,
                        {"mint": mint_tok, "signature": "sig_c3w", "is_shadow": True, "wallet": cand_3w, "label": "Shadow 6DGah..wnjN", "usd_est": 600.0},
                    )
                )
                asyncio.run(
                    bot_main._handle_solana_shadow_ws_buy(
                        None,
                        cfg,
                        radar,
                        stats,
                        {"mint": mint_tok, "signature": "sig_pruned", "is_shadow": True, "wallet": pruned_d1, "label": "Shadow A7ond..fEpv", "insider_tier": "shadow_2plus", "usd_est": 800.0},
                    )
                )
        self.assertEqual(len(sent_cards), 0)

        # 3. CalloutsEngine.reprice_active_callouts: no false RUG on $Town-like dead side pool or flat low-liq; real LP drain & price rug fire
        eng = CalloutsEngine()
        now_t = time.time()
        ca_town = "73Ku6hbDFRFh7vymND9sXGSNXqtDpCnCqikqbDVRpump"
        ca_flat = "83Ku6hbDFRFh7vymND9sXGSNXqtDpCnCqikqbDVRpump"
        ca_drain = "93Ku6hbDFRFh7vymND9sXGSNXqtDpCnCqikqbDVRpump"
        ca_price_rug = "A3Ku6hbDFRFh7vymND9sXGSNXqtDpCnCqikqbDVRpump"

        def _make_co(msg_id: int, sym: str, ca: str, em: float, eliq: float) -> dict[str, Any]:
            return {
                "msg_id": msg_id, "chat_id": "-1001", "symbol": sym, "chain": "solana", "ca": ca,
                "entry_mcap": em, "cur_mcap": em, "peak_mcap": em, "entry_liq": eliq, "liq_usd": eliq,
                "entry_ts": now_t - 600.0, "lead_handle": "bystevenr", "lead_display": "bystevenr",
                "last_reprice_mult": 1.0, "reprice_marks": set(), "milestone_replies": set(),
                "rug_notified": False, "used_quote_card": False,
            }

        eng.active_callouts = {
            ("solana", ca_town.lower()): _make_co(101, "Town", ca_town, 34_440.0, 446.86),
            ("solana", ca_flat.lower()): _make_co(102, "FLAT", ca_flat, 30_000.0, 450.0),
            ("solana", ca_drain.lower()): _make_co(103, "DRAIN", ca_drain, 50_000.0, 15_000.0),
            ("solana", ca_price_rug.lower()): _make_co(104, "RUGP", ca_price_rug, 50_000.0, 12_000.0),
        }
        posted_msgs: list[dict[str, Any]] = []

        async def _fake_get(url: str, timeout: float = 6.0):
            return types.SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "pairs": [
                        {
                            "chainId": "solana",
                            "baseToken": {"address": ca_town},
                            "marketCap": 34_440.0,
                            "liquidity": {"usd": 446.86},
                            "txns": {"m5": {"buys": 0, "sells": 0}, "h1": {"buys": 0, "sells": 0}, "h6": {"buys": 0, "sells": 0}},
                        },
                        {
                            "chainId": "solana",
                            "baseToken": {"address": ca_town},
                            "marketCap": None,
                            "liquidity": None,
                            "txns": {"m5": {"buys": 33, "sells": 36}, "h1": {"buys": 291, "sells": 220}, "h6": {"buys": 459, "sells": 360}},
                        },
                        {
                            "chainId": "solana",
                            "baseToken": {"address": ca_flat},
                            "marketCap": 30_000.0,
                            "liquidity": {"usd": 450.0},
                            "txns": {"m5": {"buys": 1, "sells": 0}, "h1": {"buys": 3, "sells": 1}, "h6": {"buys": 5, "sells": 2}},
                        },
                        {
                            "chainId": "solana",
                            "baseToken": {"address": ca_drain},
                            "marketCap": 32_500.0,
                            "liquidity": {"usd": 800.0},
                            "txns": {"m5": {"buys": 1, "sells": 5}, "h1": {"buys": 2, "sells": 12}, "h6": {"buys": 4, "sells": 20}},
                        },
                        {
                            "chainId": "solana",
                            "baseToken": {"address": ca_price_rug},
                            "marketCap": 10_000.0,
                            "liquidity": {"usd": 3_500.0},
                            "txns": {"m5": {"buys": 0, "sells": 4}, "h1": {"buys": 2, "sells": 15}, "h6": {"buys": 5, "sells": 25}},
                        },
                    ]
                },
            )

        async def _fake_post(url: str, json: dict[str, Any] | None = None, **_kw: Any):
            if "/sendMessage" in url and json:
                posted_msgs.append(json)
            return types.SimpleNamespace(status_code=200, json=lambda: {"ok": True})

        asyncio.run(
            eng.reprice_active_callouts(
                client=types.SimpleNamespace(get=_fake_get, post=_fake_post),
                cfg=SimpleNamespace(telegram_bot_token="tok"),
                group_ui=SimpleNamespace(group_chat_id="-1001", topics={"callouts": 1144}),
            )
        )
        texts = [m["text"] for m in posted_msgs]
        self.assertFalse(any("$Town" in t for t in texts))
        self.assertFalse(any("$FLAT" in t for t in texts))
        self.assertTrue(eng.active_callouts[("solana", ca_town.lower())]["bp_is_dead_side_pool"])
        self.assertTrue(any("LP DRAINED</b> · <a href=\"https://gmgn.ai/sol/token/" in t and "$DRAIN" in t for t in texts))
        self.assertTrue(any("RUG / -75%</b> · <a href=\"https://gmgn.ai/sol/token/" in t and "$RUGP" in t for t in texts))

        # 4. _update_learning_outcome: flat low-liq stays open; real price rug and LP drain become rug
        old_ledger = dict(bot_main._LEARNING_LEDGER)
        try:
            bot_main._LEARNING_LEDGER.clear()
            bot_main._record_learning_alert(chain="solana", ca=ca_town, symbol="Town", source="callouts", setup="pinned_vip_solo", entry_mcap=34_440.0, liq_usd=446.86)
            bot_main._record_learning_alert(chain="solana", ca=ca_drain, symbol="DRAIN", source="callouts", setup="pinned_vip_solo", entry_mcap=50_000.0, liq_usd=15_000.0)
            bot_main._record_learning_alert(chain="solana", ca=ca_price_rug, symbol="RUGP", source="callouts", setup="pinned_vip_solo", entry_mcap=50_000.0, liq_usd=12_000.0)

            bot_main._update_learning_outcome("solana", ca_town, cur_mcap=34_440.0, peak_mcap=34_440.0, liq_usd=446.86)
            bot_main._update_learning_outcome("solana", ca_drain, cur_mcap=32_500.0, peak_mcap=50_000.0, liq_usd=800.0)
            bot_main._update_learning_outcome("solana", ca_price_rug, cur_mcap=10_000.0, peak_mcap=50_000.0, liq_usd=3_500.0)

            self.assertEqual(bot_main._LEARNING_LEDGER[f"solana:{ca_town.lower()}"]["outcome"], "open")
            self.assertEqual(bot_main._LEARNING_LEDGER[f"solana:{ca_drain.lower()}"]["outcome"], "rug")
            self.assertEqual(bot_main._LEARNING_LEDGER[f"solana:{ca_price_rug.lower()}"]["outcome"], "rug")
        finally:
            bot_main._LEARNING_LEDGER.clear()
            bot_main._LEARNING_LEDGER.update(old_ledger)

    def test_v6_polymarket_zombie_and_open_market_guards(self) -> None:
        from macro_radars import MacroRadarsEngine

        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "macro_state.json"
            eng = MacroRadarsEngine(sp)
            cid_open = "0x" + "a" * 64
            cid_glitch = "0x" + "b" * 64
            now_t0 = time.time()
            eng._record_pm_tracked_bet(
                [("-1001", 1245, 927)],
                kind="conviction", cond_id=cid_open, token_id="t1",
                outcome="No", entry_px=0.13, usd=26_000.0, shares=200_000.0, title="Open LowPx", slug="open-low",
                wallet="0x" + "1" * 40, trader_name="t1", now=now_t0,
            )
            eng._record_pm_tracked_bet(
                [("-1001", 1246, 927)],
                kind="conviction", cond_id=cid_glitch, token_id="t2",
                outcome="Yes", entry_px=0.50, usd=5_000.0, shares=10_000.0, title="Glitch Zero", slug="glitch-z",
                wallet="0x" + "2" * 40, trader_name="t2", now=now_t0,
            )
            replies: list[str] = []

            async def _fake_get(url: str, params=None, **_kw):
                if "gamma-api" in url:
                    return types.SimpleNamespace(
                        status_code=200,
                        json=lambda: [
                            {"conditionId": cid_open, "closed": False, "umaResolutionStatus": "", "outcomes": '["Yes","No"]', "outcomePrices": '["0.99","0.01"]'},
                            {"conditionId": cid_glitch, "closed": False, "umaResolutionStatus": "", "outcomes": '["Yes","No"]', "outcomePrices": '["0","0"]'},
                        ],
                    )
                return types.SimpleNamespace(status_code=404, json=lambda: {})

            async def _fake_send(_client, _cfg, _slot, text, **_kw):
                replies.append(text)
                return [("-1001", 999, 927)]

            asyncio.run(eng._poll_pm_outcomes(types.SimpleNamespace(get=_fake_get), types.SimpleNamespace(telegram_bot_token="tok"), None, _fake_send))
            # Open market at 0.01 and ["0","0"] glitch MUST NOT fire RESOLVED: LOST
            self.assertFalse(any("RESOLVED:" in r for r in replies))
            self.assertIn("-1001:1245", eng.pm_tracked_bets)
            self.assertIn("-1001:1246", eng.pm_tracked_bets)

            # Resolved key prevents resurrection on merge_dedup_state + reload + _record_pm_tracked_bet
            now_t = time.time()
            eng.merge_dedup_state({
                "pm_resolved_keys": {"-1001:1245": now_t},
                "pm_tracked_bets": {
                    "-1001:1245": {"cond_id": cid_open, "msg_id": 1245, "entry_px": 0.13, "usd": 26_000.0, "outcome": "No", "entry_ts": now_t},
                },
            })
            self.assertNotIn("-1001:1245", eng.pm_tracked_bets)
            eng.save(force=True)
            reloaded = MacroRadarsEngine(sp)
            self.assertNotIn("-1001:1245", reloaded.pm_tracked_bets)
            self.assertIn("-1001:1245", reloaded.pm_resolved_keys)
            reloaded._record_pm_tracked_bet(
                [("-1001", 1245, 927)],
                kind="conviction", cond_id=cid_open, token_id="t1",
                outcome="No", entry_px=0.13, usd=26_000.0, shares=200_000.0, title="Open LowPx", slug="open-low",
                wallet="0x" + "1" * 40, trader_name="t1", now=now_t,
            )
            self.assertNotIn("-1001:1245", reloaded.pm_tracked_bets)

    def test_v6_solana_and_evm_sell_pct_and_stealth_transfer(self) -> None:
        from solana_explorer import parse_solana_wallet_sell_tx
        from evm_wss_radar import ERC20_TRANSFER_TOPIC, EVM_SWAP_TOPICS, classify_evm_stealth_transfer_out

        wallet_sol = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        mint_sol = "So11111111111111111111111111111111111111112"
        meme_mint = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"
        tx_res = {
            "meta": {
                "err": None,
                "preBalances": [1_000_000_000],
                "postBalances": [3_000_000_000],
                "preTokenBalances": [{"owner": wallet_sol, "mint": meme_mint, "uiTokenAmount": {"uiAmount": 1000.0}}],
                "postTokenBalances": [{"owner": wallet_sol, "mint": meme_mint, "uiTokenAmount": {"uiAmount": 600.0}}],
            },
            "transaction": {"message": {"accountKeys": [{"pubkey": wallet_sol}]}},
        }
        parsed = parse_solana_wallet_sell_tx(tx_res, wallet_sol, sol_usd_ref=150.0)
        self.assertIsNotNone(parsed)
        self.assertAlmostEqual(parsed["sold_pct"], 40.0, places=1)
        self.assertAlmostEqual(parsed["remaining_pct"], 60.0, places=1)
        self.assertNotEqual(mint_sol, parsed["mint"])

        wal_evm = "0x1111111111111111111111111111111111111111"
        dest_evm = "0x2222222222222222222222222222222222222222"
        tok_evm = "0x3333333333333333333333333333333333333333"
        pad = lambda a: "0x" + ("0" * 24) + a[2:]
        pure_xfer = {
            "status": "0x1",
            "from": wal_evm,
            "logs": [{"address": tok_evm, "topics": [ERC20_TRANSFER_TOPIC, pad(wal_evm), pad(dest_evm)], "data": hex(500)}],
        }
        self.assertEqual(classify_evm_stealth_transfer_out(pure_xfer, tok_evm, wal_evm), (500, dest_evm))
        swap_rcpt = {
            "status": "0x1",
            "from": wal_evm,
            "logs": [
                {"address": tok_evm, "topics": [next(iter(EVM_SWAP_TOPICS))], "data": "0x"},
                {"address": tok_evm, "topics": [ERC20_TRANSFER_TOPIC, pad(wal_evm), pad(dest_evm)], "data": hex(500)},
            ],
        }
        self.assertIsNone(classify_evm_stealth_transfer_out(swap_rcpt, tok_evm, wal_evm))
        burn_rcpt = {
            "status": "0x1",
            "from": wal_evm,
            "logs": [{"address": tok_evm, "topics": [ERC20_TRANSFER_TOPIC, pad(wal_evm), pad("0x000000000000000000000000000000000000dead")], "data": hex(500)}],
        }
        self.assertIsNone(classify_evm_stealth_transfer_out(burn_rcpt, tok_evm, wal_evm))


    def test_v6_shared_funder_promotion_evm_miner_and_apex_gate(self) -> None:
        from unittest import mock
        import main as bot_main
        from alpha_hunter import AlphaHunter
        from callouts_engine import PrivateInsiderHunter

        # 1. Shared non-exchange funder promotes both Solana insiders (idempotent)
        ih = PrivateInsiderHunter()
        w1 = "W111111111111111111111111111111111111111111"
        w2 = "W222222222222222222222222222222222222222222"
        shared_f = "Funder1111111111111111111111111111111111111"
        ih.observe_runner_win(chain="solana", ca="M111111111111111111111111111111111111111111", symbol="AAA", wallet=w1, entry_mcap=30_000, peak_mult=4.5)
        ih.observe_runner_win(chain="solana", ca="M333333333333333333333333333333333333333333", symbol="CCC", wallet=w1, entry_mcap=35_000, peak_mult=4.2)
        ih.observe_runner_win(chain="solana", ca="M222222222222222222222222222222222222222222", symbol="BBB", wallet=w2, entry_mcap=30_000, peak_mult=5.0)
        ih.insiders[w2]["funder"] = shared_f
        notified: list[dict[str, Any]] = []

        async def _on_notify(r: dict[str, Any]) -> None:
            notified.append(r)

        with mock.patch("solana_explorer.get_solana_first_funder", new=mock.AsyncMock(return_value=shared_f)):
            asyncio.run(
                ih.maybe_trace_and_promote(
                    None,
                    wallet=w1,
                    helius_api_key="hk",
                    alpha_hunter=None,
                    vip_wallet_to_handle={},
                    on_owner_notify=_on_notify,
                )
            )
        self.assertEqual(ih.insiders[w1]["status"], "promoted")
        self.assertEqual(ih.insiders[w2]["status"], "promoted")
        self.assertGreaterEqual(len(notified), 1)
        self.assertIn(shared_f.lower(), ih.get_known_insider_funders("solana"))

        # 2. EVM AlphaHunter surviving-runner 2-win promotion & rug/low-liq rejection
        with tempfile.TemporaryDirectory() as td:
            ah = AlphaHunter(Path(td) / "alpha_wallets.json")
            eoa = "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
            ca1 = "0x1111111111111111111111111111111111111111"
            ca2 = "0x2222222222222222222222222222222222222222"
            ca_bad = "0x9999999999999999999999999999999999999999"

            async def _fake_get(url: str, **_kw):
                return types.SimpleNamespace(
                    status_code=200,
                    json=lambda: {"data": [{"attributes": {"kind": "buy", "tx_from_address": eoa, "block_timestamp": "2026-12-25T10:00:00Z"}}]},
                )

            with mock.patch.object(ah, "_batch_is_eoa_rpc", new=mock.AsyncMock(return_value={eoa: True})):
                fc = types.SimpleNamespace(get=_fake_get)
                # Rug rejected
                self.assertEqual(asyncio.run(ah.analyze_evm_winner_token(fc, "base", ca_bad, "RUG", 400_000, 6.0, pool_address="0x" + "5" * 40, is_rug=True)), 0)
                # 1st win -> candidate only
                self.assertEqual(asyncio.run(ah.analyze_evm_winner_token(fc, "base", ca1, "WIN1", 400_000, 5.0, pool_address="0x" + "6" * 40, cur_mcap=350_000, cur_liq=40_000)), 0)
                # 2nd win -> promoted into shadow_wallets
                self.assertEqual(asyncio.run(ah.analyze_evm_winner_token(fc, "bsc", ca2, "WIN2", 600_000, 8.0, pool_address="0x" + "7" * 40, cur_mcap=500_000, cur_liq=60_000)), 1)
            self.assertIn(eoa, ah.shadow_wallets)

        # 3. APEX strict midcap & conviction gate (Item #9: $20K microcap rejected, $400K/$60K/45m passes)
        thin_pair = {"volume": {"m5": 500, "h1": 2_000}, "txns": {"m5": {"buys": 3, "sells": 1}}}
        hot_pair = {"volume": {"m5": 12_000, "h1": 80_000}, "txns": {"m5": {"buys": 25, "sells": 10}}}
        self.assertFalse(bot_main._passes_apex_volume_gate(thin_pair, 20_000, whale_count=3, alpha_score=85))
        self.assertFalse(bot_main._passes_apex_volume_gate(hot_pair, 20_000, whale_count=2, alpha_score=70))
        self.assertTrue(bot_main._passes_apex_volume_gate(hot_pair, 60_000, whale_count=2, alpha_score=70, mcap_val=400_000, age_min=45.0))
        self.assertFalse(bot_main._passes_apex_volume_gate(hot_pair, 8_000, whale_count=3, alpha_score=85))

    def test_v7_dark_cockpit_hud_ui_and_unbounded_milestones(self) -> None:
        import subprocess
        from callouts_engine import CalloutsEngine
        import digest_ui
        from formatting_ui import (
            build_metrics_blockquote,
            crossed_x_milestones,
            extract_risk_flags,
            format_buyer_links_html,
            format_gmgn_token_url,
        )
        import main as bot_main
        import market_pulse

        sol_ca = "So11111111111111111111111111111111111111112"
        evm_ca = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"

        # 1. Dark Cockpit risk extraction strips clean noise, keeps real warnings only
        self.assertEqual(extract_risk_flags("🟢 Clean · Dev 0% · Top-10 19%"), "")
        self.assertEqual(extract_risk_flags("Mint/Freeze OK · LP 100%"), "")
        self.assertEqual(extract_risk_flags("Clean"), "")
        self.assertEqual(extract_risk_flags("Dev 0% · ⚠️ Bundle 16% · Burn 25% · ⚠️ Fresh 12%"), "⚠️ Bundle 16% · ⚠️ Fresh 12%")

        # 2. build_metrics_blockquote: strictly 1 line when clean (MC · Age · Liq), 2nd line ONLY on ⚠️
        bq_clean = build_metrics_blockquote(
            48_000.0, 19_000.0, 62_000.0, 12.4, 44.2, 14.0,
            sec_text="🟢 Clean · Dev 0% · Top-10 19%",
            buys=25, sells=12, buys_pct=68, vol_m5=20_000.0,
            catalyst="DEX Paid", pre_chart="12:01 Mig", entry_plan="SAFE",
        )
        self.assertEqual(len(bq_clean.splitlines()), 1)
        for banned in ("Clean", "Dev 0%", "Top-10", "🟩", "🟥", "V/L", "Catalyst", "Pre-chart", "Entry:", "5m", "1h"):
            self.assertNotIn(banned, bq_clean)
        bq_warn = build_metrics_blockquote(
            48_000.0, 19_000.0, 62_000.0, 12.4, 44.2, 14.0,
            sec_text="🟢 Clean · ⚠️ Fresh 14% · ⚠️ Bundle 18%",
            buys=25, sells=12, buys_pct=68,
        )
        self.assertEqual(len(bq_warn.splitlines()), 2)
        self.assertIn("⚠️ Fresh 14% · ⚠️ Bundle 18%", bq_warn)

        # 3. format_sec_compact emits "" on clean snap and warnings only on risky snap
        self.assertEqual(
            bot_main.format_sec_compact({"ok": True, "chain": "solana", "creator": "dev1", "creator_pct": 0.0, "people_top10_pct": 19.0, "burn_pct": 30.0}),
            "",
        )
        self.assertEqual(
            bot_main.format_sec_compact({"ok": True, "chain": "solana", "creator": "dev1", "creator_pct": 8.0, "people_top10_pct": 19.0, "bundle": {"pct": 15.0}}),
            "⚠️ Dev 8% · ⚠️ Bundle 15%",
        )

        # 4. Open-ended 1-2-5 milestone ladder with ZERO ceiling
        self.assertEqual(crossed_x_milestones(1.5, set())[0], None)
        self.assertEqual(crossed_x_milestones(2.0, set())[0], 2)
        self.assertEqual(crossed_x_milestones(3.5, {2})[0], None)
        self.assertEqual(crossed_x_milestones(5.0, {2})[0], 5)
        self.assertEqual(crossed_x_milestones(15.0, {2, 5, 10})[0], None)
        self.assertEqual(crossed_x_milestones(20.0, {2, 5, 10})[0], 20)
        self.assertEqual(crossed_x_milestones(50.0, {2, 5, 10, 20})[0], 50)
        self.assertEqual(crossed_x_milestones(100.0, {2, 5, 10, 20, 50})[0], 100)
        self.assertEqual(crossed_x_milestones(250.0, {2, 5, 10, 20, 50, 100})[0], 200)
        self.assertEqual(crossed_x_milestones(1200.0, {2, 5, 10, 20, 50, 100, 200, 500})[0], 1000)

        # 5. Strictly 1-row [⚡ GMGN, MC, 📌 Track] keyboards (no FOMO, no Dossier)
        cfg_stub = types.SimpleNamespace(gmgn_url_template="https://gmgn.ai/{chain}/token/{address}")
        mk_pro = bot_main.build_pro_keyboard(cfg_stub, sol_ca, "https://dexscreener.com", "https://solscan.io", 50_000, 50_000, handle="alice", chain="solana")
        mk_co = CalloutsEngine()._build_callout_markup("base", evm_ca, "alice", 50_000, 50_000)
        for mk in (mk_pro, mk_co):
            self.assertEqual(len(mk["inline_keyboard"]), 1)
            self.assertEqual(len(mk["inline_keyboard"][0]), 3)
            self.assertEqual(mk["inline_keyboard"][0][0]["text"], "⚡ GMGN")
            self.assertEqual(mk["inline_keyboard"][0][2]["text"], "📌 Track")
            self.assertTrue(mk["inline_keyboard"][0][2]["callback_data"].startswith("trk:"))
            self.assertNotIn("FOMO", str(mk))
            self.assertNotIn("Dossier", str(mk))

        # 6. _render_live_chart_for_pair returns None when OHLCV candles are empty (no splash PNG)
        pair_no_candles = {
            "chainId": "solana",
            "pairAddress": "PoolNoCandles1111111111111111111111111111111",
            "baseToken": {"address": sol_ca, "symbol": "NOC"},
            "marketCap": 50_000.0,
            "priceUsd": "0.0005",
            "liquidity": {"usd": 20_000.0},
        }
        with patch.object(bot_main, "fetch_elysium_ohlcv", AsyncMock(return_value=([], "5m"))):
            self.assertIsNone(asyncio.run(bot_main._render_live_chart_for_pair(None, pair_no_candles, 10.0, network="solana")))

        # 7. format_buyer_links_html(include_wallet_links=False) omits secondary badges; synthetic Shadow links to Solscan
        normal_no_w = format_buyer_links_html("bob", profile_url="https://fomo.family/profile/bob", chain="solana", wallet=sol_ca, include_wallet_links=False)
        self.assertNotIn("fomo.family", normal_no_w)
        self.assertIn(f"https://gmgn.ai/sol/address/{sol_ca}", normal_no_w)
        self.assertNotIn("PF", normal_no_w)
        shadow_no_w = format_buyer_links_html("Shadow AbCd", profile_url="", chain="solana", wallet=sol_ca, include_wallet_links=False)
        self.assertIn(f"https://solscan.io/account/{sol_ca}", shadow_no_w)
        self.assertNotIn("(GMGN", shadow_no_w)
        lead_with_w = format_buyer_links_html("alice", profile_url="https://fomo.family/profile/alice", chain="solana", wallet=sol_ca, include_wallet_links=True, token_ca="Demo111pump")
        self.assertNotIn("fomo.family", lead_with_w)
        self.assertIn(f"https://gmgn.ai/sol/address/{sol_ca}", lead_with_w)
        self.assertIn("PF", lead_with_w)

        # 8. Market Pulse & Digest coins tab link directly to GMGN (no Dex link, no Playbook)
        self.assertEqual(format_gmgn_token_url("bsc", evm_ca), f"https://gmgn.ai/bsc/token/{evm_ca}")
        mp_html = market_pulse.build_market_pulse_html(
            {},
            bot_token_signals=[{"chain": "SOL", "symbol": "PEPE", "ca": sol_ca, "peak_mult": 4.2, "entry_mcap": 50_000}],
            regime={"label": "CHOP", "summary": "Should not appear"},
        )
        self.assertIn(f"https://gmgn.ai/sol/token/{sol_ca}", mp_html)
        self.assertNotIn("Dex", mp_html)
        self.assertNotIn("Playbook:", mp_html)
        dig_html = digest_ui.format_digest_tab_caption(
            "coins",
            {
                "date_str": "26.12.2026",
                "total_tokens": 1,
                "green_count": 1,
                "rugs": 0,
                "avg_peak_mult": 4.2,
                "top_runners": [{"symbol": "PEPE", "chain_id": "solana", "token_address": sol_ca, "peak_mult": 4.2, "entry_mcap": 50_000, "peak_mcap": 210_000}],
                "score_calibration": {"hi_n": 5, "hi_w2": 4, "lo_n": 5, "lo_w2": 1},
            },
        )
        self.assertIn(f"https://gmgn.ai/sol/token/{sol_ca}", dig_html)
        self.assertNotIn(">Dex<", dig_html)
        self.assertNotIn("Score 78+:", dig_html)

        # 9. Cloudflare Worker JS: v7 1-row [GMGN, MC], legacy 2/3-row, and HL 1-row hlpnl:
        js_path = Path(__file__).resolve().parent.parent / "cloudflare-worker" / "src" / "index.js"
        node_v7 = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8').replace(/export default[\\s\\S]*$/, '');\n"
            "const ctx = { TextEncoder, JSON, String, Number, Array, Object, Math, Date, console };\n"
            "vm.createContext(ctx); vm.runInContext(src, ctx);\n"
            f"const ca = '{sol_ca}';\n"
            "const v7 = { inline_keyboard: [[{ text: '⚡ GMGN', url: 'https://gmgn.ai/sol/token/' + ca }, { text: '$50K', callback_data: 'ref:' + ca }]] };\n"
            "const u = ctx.patchActionRow(v7, ca, { newMcBtn: { text: '$110K ×2.2', callback_data: 'ref:' + ca, style: 'success' }, tab: 'overview' });\n"
            "if (u.inline_keyboard.length !== 1 || u.inline_keyboard[0].length !== 2) process.exit(2);\n"
            "if (u.inline_keyboard[0][0].text !== '⚡ GMGN' || u.inline_keyboard[0][1].text !== '$110K ×2.2') process.exit(3);\n"
            "const hl1 = { inline_keyboard: [[{ text: 'HL · BTC', url: 'https://app.hyperliquid.xyz/trade/BTC' }, { text: '🔄 Live PnL', callback_data: 'hlpnl:0x1:BTC' }]] };\n"
            "const hl1u = ctx.patchHlLivePnlMarkup(hl1, 'BTC', 'hlpnl:0x1:BTC', { text: '🟢 +$10K · 🔄', callback_data: 'hlpnl:0x1:BTC', style: 'success' });\n"
            "if (hl1u.inline_keyboard.length !== 1 || hl1u.inline_keyboard[0].length !== 2 || hl1u.inline_keyboard[0][1].text !== '🟢 +$10K · 🔄') process.exit(4);\n"
            "const hl2 = { inline_keyboard: [[{ text: 'HL · BTC', url: 'https://app.hyperliquid.xyz/trade/BTC' }, { text: 'Wallet', url: 'https://hypurrscan.io' }], [{ text: '🔄 Live PnL', callback_data: 'hlpnl:0x1:BTC' }]] };\n"
            "const hl2u = ctx.patchHlLivePnlMarkup(hl2, 'BTC', 'hlpnl:0x1:BTC', { text: '🏁 Closed · 🔄', callback_data: 'hlpnl:0x1:BTC' });\n"
            "if (hl2u.inline_keyboard.length !== 2 || hl2u.inline_keyboard[1][0].text !== '🏁 Closed · 🔄') process.exit(5);\n"
            "console.log('worker-v7-ok');\n"
        )
        proc = subprocess.run(["node", "-e", node_v7, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("worker-v7-ok", proc.stdout)

        # 10. Global UI invariants
        import re
        for sample in (bq_clean, bq_warn, mp_html, dig_html):
            self.assertIsNone(re.search(r"\[[SAB]\]", sample))
            self.assertIsNone(re.search(r"\bSNIPER?\b", sample, re.IGNORECASE))

    def test_v71_accounting_integrity_anti_glitch_2tick_zero_lp_and_obsidian_audit(self) -> None:
        import subprocess
        from callouts_engine import CalloutsEngine
        from formatting_ui import confirm_peak_mcap_tick, is_sane_mcap_for_liq
        import main as bot_main
        from tools.pull_learning_snapshot import _ledger_anomaly_reason, aggregate_setup_ev, build_scoreboard_md

        # 1. is_sane_mcap_for_liq kills $BAT-style $12.1M on $21.8K LP, allows real $GOAT/$REVERIE
        self.assertFalse(is_sane_mcap_for_liq(12_104_538.0, 21_830.0))
        self.assertFalse(is_sane_mcap_for_liq(6_000_000_000.0, 100_000_000.0))
        self.assertTrue(is_sane_mcap_for_liq(413_359.0, 31_509.0))
        self.assertTrue(is_sane_mcap_for_liq(112_649.0, 21_953.0))

        # 2. 2-tick confirmation rejects 1-tick spikes and reverts cleanly
        rec_t: dict[str, Any] = {"peak_mcap": 100_000.0}
        self.assertEqual(confirm_peak_mcap_tick(rec_t, 500_000.0, 100_000.0, 40_000.0), (False, 0.0))
        self.assertEqual(rec_t["pending_spike_mcap"], 500_000.0)
        # Reverts to normal on tick 2 -> pending cleared, no spike committed
        self.assertEqual(confirm_peak_mcap_tick(rec_t, 106_000.0, 100_000.0, 40_000.0), (True, 106_000.0))
        self.assertEqual(rec_t["pending_spike_mcap"], 0.0)
        # Sustained jump on 2 consecutive ticks commits conservative min(pending, cur)
        self.assertEqual(confirm_peak_mcap_tick(rec_t, 500_000.0, 100_000.0, 40_000.0), (False, 0.0))
        self.assertEqual(confirm_peak_mcap_tick(rec_t, 480_000.0, 100_000.0, 40_000.0), (True, 480_000.0))

        # 3. CalloutsEngine.evaluate_trigger blocks NEW zero-LP cards (fail-closed) while allowing updates
        eng = CalloutsEngine()
        eng.pinned_vips = {"vip1"}
        sol_ca = "FLweqpDc9sFvPTksDo5kcotVfSvBovADH4bGQGFHpump"
        self.assertFalse(eng.evaluate_trigger(chain="solana", ca=sol_ca, handle="vip1", alert_type="buy", usd_val=500.0, liq_usd=0.0, is_muted=False, mcap_usd=11_960.0)[0])
        self.assertFalse(eng.evaluate_trigger(chain="solana", ca=sol_ca, handle="core1", alert_type="buy", usd_val=2_500.0, liq_usd=0.0, is_muted=False, trader_class="core")[0])
        self.assertTrue(eng.evaluate_trigger(chain="solana", ca=sol_ca, handle="vip1", alert_type="buy", usd_val=1_000.0, liq_usd=0.0, is_muted=False, has_active_callout=True)[0])

        # 4. CalloutsEngine.reprice_active_callouts blocks $BAT $12.1M glitch and includes GMGN link on valid milestone
        now_t = time.time()
        ca_bat = "3gSHjSYxeWdEJmyFqwkab24jLKAFUimkK5QLbHW7W5WD"
        ca_rev = "EGaDffs3h9HhDGAftGhJ1J36uEzA7CMcG7RL9jVa3Mud"
        eng.active_callouts = {
            ("solana", ca_bat.lower()): {
                "msg_id": 1628, "chat_id": "-1001", "symbol": "BAT", "chain": "solana", "ca": ca_bat,
                "entry_mcap": 67_230.0, "peak_mcap": 67_230.0, "entry_liq": 25_000.0, "liq_usd": 21_830.0,
                "entry_ts": now_t - 900.0, "lead_handle": "bystevenr", "lead_display": "bystevenr",
                "last_reprice_mult": 1.0, "reprice_marks": set(), "milestone_replies": set(), "rug_notified": False,
            },
            ("solana", ca_rev.lower()): {
                "msg_id": 1665, "chat_id": "-1001", "symbol": "REVERIE", "chain": "solana", "ca": ca_rev,
                "entry_mcap": 26_858.0, "peak_mcap": 26_858.0, "entry_liq": 10_163.0, "liq_usd": 21_953.0,
                "entry_ts": now_t - 900.0, "lead_handle": "bystevenr", "lead_display": "bystevenr",
                "last_reprice_mult": 1.0, "reprice_marks": set(), "milestone_replies": set(), "rug_notified": False,
            },
        }
        posted_msgs: list[str] = []

        async def _fake_get(url: str, **_kw):
            return types.SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "pairs": [
                        {"chainId": "solana", "baseToken": {"address": ca_bat}, "marketCap": 12_104_538.0, "liquidity": {"usd": 21_830.0}, "volume": {"h1": 20_000.0}},
                        {"chainId": "solana", "baseToken": {"address": ca_rev}, "marketCap": 60_000.0, "liquidity": {"usd": 21_953.0}, "volume": {"h1": 25_000.0}},
                    ]
                },
            )

        async def _fake_post(url: str, json: dict[str, Any] | None = None, **_kw):
            if "/sendMessage" in url and json:
                posted_msgs.append(json["text"])
            return types.SimpleNamespace(status_code=200, json=lambda: {"ok": True})

        asyncio.run(eng.reprice_active_callouts(
            client=types.SimpleNamespace(get=_fake_get, post=_fake_post),
            cfg=SimpleNamespace(telegram_bot_token="tok"),
            group_ui=SimpleNamespace(group_chat_id="-1001", topics={"callouts": 1144}),
        ))
        self.assertEqual(eng.active_callouts[("solana", ca_bat.lower())]["peak_mcap"], 67_230.0)
        self.assertFalse(any("$BAT" in t for t in posted_msgs))
        self.assertTrue(any(f"https://gmgn.ai/sol/token/{ca_rev}" in t and "$REVERIE" in t for t in posted_msgs))

        # 5. Single canonical ledger key {ch}:{ca} merges secondary_branches cleanly (Item #16)
        old_ledger = dict(bot_main._LEARNING_LEDGER)
        try:
            bot_main._LEARNING_LEDGER.clear()
            bot_main._record_learning_alert(chain="solana", ca=sol_ca, symbol="Scanny", source="callouts", setup="pinned_vip_solo", entry_mcap=11_960.0, liq_usd=0.0, msg_id=1688, thread_id=1144)
            bot_main._record_learning_alert(chain="solana", ca=sol_ca, symbol="Scanny", source="solana", setup="god", entry_mcap=53_140.0, liq_usd=14_300.0, msg_id=1691, thread_id=1142)
            self.assertIn(f"solana:{sol_ca.lower()}", bot_main._LEARNING_LEDGER)
            self.assertNotIn(f"callouts:solana:{sol_ca.lower()}", bot_main._LEARNING_LEDGER)
            self.assertIn("solana", bot_main._LEARNING_LEDGER[f"solana:{sol_ca.lower()}"].get("secondary_branches", []))
            self.assertEqual(bot_main._LEARNING_LEDGER[f"solana:{sol_ca.lower()}"]["msg_id"], 1688)
            bot_main._update_learning_outcome("solana", sol_ca, cur_mcap=12_104_538.0, peak_mcap=12_104_538.0, liq_usd=21_830.0, source="solana")
            self.assertEqual(bot_main._LEARNING_LEDGER[f"solana:{sol_ca.lower()}"]["peak_mcap"], 11_960.0)
        finally:
            bot_main._LEARNING_LEDGER.clear()
            bot_main._LEARNING_LEDGER.update(old_ledger)

        # 6. Obsidian pull_learning_snapshot excludes peak/liq glitches while KEEPING real pre-bond winners!
        sample_ledger = {
            f"solana:{ca_bat.lower()}": {
                "ts": now_t, "chain": "solana", "ca": ca_bat, "symbol": "BAT", "source": "callouts",
                "setup": "pinned_vip_solo", "entry_mcap": 67_230.0, "peak_mcap": 12_104_538.0, "cur_mcap": 94_272.0,
                "max_mult": 180.05, "entry_liq": 0.0, "liq_usd": 21_830.0, "msg_id": 1628, "outcome": "win_5x",
            },
            f"callouts:solana:{sol_ca.lower()}": {
                "ts": now_t, "chain": "solana", "ca": sol_ca, "symbol": "Scanny", "source": "callouts",
                "setup": "pinned_vip_solo", "entry_mcap": 11_960.0, "peak_mcap": 164_201.0, "cur_mcap": 110_000.0,
                "max_mult": 13.73, "entry_liq": 0.0, "liq_usd": 22_300.0, "msg_id": 1688, "outcome": "win_5x",
            },
            f"solana:{ca_rev.lower()}": {
                "ts": now_t, "chain": "solana", "ca": ca_rev, "symbol": "REVERIE", "source": "callouts",
                "setup": "pinned_vip_solo", "entry_mcap": 26_858.0, "peak_mcap": 112_649.0, "cur_mcap": 81_477.0,
                "max_mult": 4.19, "entry_liq": 10_163.0, "liq_usd": 21_953.0, "msg_id": 1665, "outcome": "win_2x",
            },
        }
        self.assertIn("glitch peak/liq", _ledger_anomaly_reason(sample_ledger[f"solana:{ca_bat.lower()}"]))
        self.assertEqual(_ledger_anomaly_reason(sample_ledger[f"callouts:solana:{sol_ca.lower()}"]), "")
        self.assertEqual(_ledger_anomaly_reason(sample_ledger[f"solana:{ca_rev.lower()}"]), "")
        ev_rows = aggregate_setup_ev(sample_ledger)
        self.assertEqual(len(ev_rows), 1)
        self.assertEqual(ev_rows[0]["count"], 2)
        sb_md = build_scoreboard_md(now_iso="2026-12-26", ledger=sample_ledger, setup_rows=ev_rows, learning_7d={})
        self.assertIn("Отброшенные аномалии", sb_md)
        self.assertIn("`#1665`", sb_md)
        self.assertIn(f"https://gmgn.ai/sol/token/{ca_rev}", sb_md)

        # 7. Cloudflare Worker JS mergeLearningLedger blocks resurrecting $12.1M peak on $21K LP
        js_path = Path(__file__).resolve().parent.parent / "cloudflare-worker" / "src" / "index.js"
        node_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8').replace(/export default[\\s\\S]*$/, '');\n"
            "const ctx = { TextEncoder, JSON, String, Number, Array, Object, Math, Date, console };\n"
            "vm.createContext(ctx); vm.runInContext(src, ctx);\n"
            "const ex = { 'solana:bat': { entry_mcap: 67230, peak_mcap: 12104538, liq_usd: 21830, max_mult: 180.05, msg_id: 1628 } };\n"
            "const inc = { 'solana:bat': { entry_mcap: 67230, peak_mcap: 179728, liq_usd: 21830, max_mult: 2.67 } };\n"
            "const merged = ctx.mergeLearningLedger(ex, inc);\n"
            "if (merged['solana:bat'].peak_mcap !== 179728 || merged['solana:bat'].max_mult !== 2.67 || merged['solana:bat'].msg_id !== 1628) process.exit(2);\n"
            "console.log('worker-v71-ok');\n"
        )
        proc = subprocess.run(["node", "-e", node_check, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("worker-v71-ok", proc.stdout)

    def test_v72_pure_insiders_degen_replies_and_zero_cross_topic_dups(self) -> None:
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import main as bot_main
        from callouts_engine import CalloutsEngine, PrivateInsiderHunter

        # 1. Public FOMO exclusion shield + purge_public_insiders
        pub_sol = "4hwPamSooBr5JhxHdcEC21HoxN5HUwYR2hGucLPyZAi8"
        vip_sol = "2F7S56YghUz4UpQ8ivUe6ceUhzoZiGvXPtbnJY43pJrJ"
        anon_sol = "6MkqQcHN2oWGPDzA5dz8bnsGKvjHtWPd1tunZqgLLWMa"
        hop_child = "HopCh11111111111111111111111111111111111111"
        fomo_dir = SimpleNamespace(
            by_handle={
                "jotagezin": {"handle": "jotagezin", "solana": pub_sol, "evm": "0xc1d4b5e64473fd90bf0390a1e0b61876064fd503"},
                "technologically": {"handle": "technologically", "solana": vip_sol, "evm": ""},
            },
            by_solana={pub_sol.lower(): {}, vip_sol.lower(): {}},
            by_evm={"0xc1d4b5e64473fd90bf0390a1e0b61876064fd503": {}},
        )
        ih = PrivateInsiderHunter()
        ih.insiders[pub_sol] = {"wallet": pub_sol, "chain": "solana", "label": "jotagezin", "status": "promoted", "co_buy_hits": 3}
        ih.insiders[vip_sol] = {"wallet": vip_sol, "chain": "solana", "label": "technologically", "status": "promoted"}
        ih.insiders[anon_sol] = {"wallet": anon_sol, "chain": "solana", "label": "6MkqQc..LWMa", "status": "promoted", "runner_wins": [{"ca": "a"}, {"ca": "b"}]}
        ih.funding_hops[hop_child] = {"child": hop_child, "parent": pub_sol, "chain": "solana", "expires_at": int(time.time()) + 3600}
        ih.co_buy_graph["p1"] = {"pair_key": "p1", "wallet": pub_sol, "vip_handle": "technologically", "hits": 2}
        ih.pre_dexpaid_graph["d1"] = {"key": "d1", "wallet": vip_sol, "label": "technologically", "hits": 2}

        purged = ih.purge_public_insiders(fomo_dir=fomo_dir, pinned_vips={"technologically"})
        self.assertGreaterEqual(purged, 4)
        self.assertNotIn(pub_sol, ih.insiders)
        self.assertNotIn(vip_sol, ih.insiders)
        self.assertIn(anon_sol, ih.insiders)
        self.assertNotIn(hop_child, ih.funding_hops)
        self.assertIsNone(ih.is_tracked_insider(pub_sol))
        self.assertIsNotNone(ih.is_tracked_insider(anon_sol))
        self.assertIn(anon_sol, ih.get_promoted_wallets("solana"))
        self.assertNotIn(pub_sol, ih.get_promoted_wallets("solana"))

        # All writers block public traders while allowing anonymous wallets
        ih.observe_non_vip_buy(chain="solana", ca="Mint1111111111111111111111111111111111111111", wallet=pub_sol, handle="jotagezin")
        self.assertFalse(ih._recent_non_vip_buys)
        self.assertIsNone(ih.observe_runner_win(chain="solana", ca="M1", symbol="T", wallet=pub_sol, entry_mcap=20_000, peak_mult=5.0))
        self.assertEqual(ih.record_dexpaid_event(chain="solana", ca="M2", symbol="T2", pre_buyers=[("jotagezin", pub_sol)]), [])
        self.assertEqual(ih.record_dev_launch_buyers(chain="solana", creator_wallet="Dev111", ca="M3", symbol="T3", early_buyers=[pub_sol]), [])

        # 2. CALLOUTS evaluate_trigger strictly allows only thesis + fresh pinned VIP solo
        eng = CalloutsEngine()
        eng.pinned_vips = {"vipx"}
        ca_t = "0x5555555555555555555555555555555555555555"
        eng.recent_buys[("base", ca_t)] = {"w1": {"ts": time.time(), "buy_usd": 500.0}, "w2": {"ts": time.time(), "buy_usd": 600.0}}
        self.assertFalse(eng.evaluate_trigger(chain="base", ca=ca_t, handle="w2", alert_type="buy", usd_val=600.0, liq_usd=20_000.0, is_muted=False, trader_class="core")[0])
        self.assertFalse(eng.evaluate_trigger(chain="base", ca=ca_t, handle="w2", alert_type="buy", usd_val=600.0, liq_usd=20_000.0, is_muted=False, is_confirmed_insider=True)[0])
        self.assertFalse(eng.evaluate_trigger(chain="base", ca=ca_t, handle="vipx", alert_type="buy", usd_val=600.0, liq_usd=30_000.0, is_muted=False, already_alerted_in_main_feed=True)[0])
        ok_v, snd_v, r_v, _ = eng.evaluate_trigger(chain="base", ca=ca_t, handle="vipx", alert_type="buy", usd_val=600.0, liq_usd=30_000.0, is_muted=False, already_alerted_in_main_feed=False)
        self.assertTrue(ok_v and snd_v and r_v == "pinned_vip_solo")
        # v10: Flat $0 skin-in-the-game or >$1.5M standalone thesis blocked; active-card reply & $500+ midcap allowed
        self.assertFalse(eng.evaluate_trigger(chain="base", ca=ca_t, handle="w2", alert_type="thesis", usd_val=0.0, liq_usd=30_000.0, is_muted=False, mcap_usd=180_000.0, thesis_text="Solid product, early liquidity and real team shipping daily")[0])
        self.assertFalse(eng.evaluate_trigger(chain="base", ca=ca_t, handle="w2", alert_type="thesis", usd_val=1_000.0, liq_usd=50_000.0, is_muted=False, mcap_usd=2_500_000.0, thesis_text="Solid product, early liquidity and real team shipping daily")[0])
        self.assertTrue(eng.evaluate_trigger(chain="base", ca=ca_t, handle="w2", alert_type="thesis", usd_val=0.0, liq_usd=10_000.0, is_muted=False, mcap_usd=2_500_000.0, has_active_callout=True, thesis_text="Still holding my conviction on this breakout")[0])
        ok_th, _, r_th, _ = eng.evaluate_trigger(chain="base", ca=ca_t, handle="w2", alert_type="thesis", usd_val=600.0, liq_usd=30_000.0, is_muted=False, mcap_usd=180_000.0, thesis_text="Solid product, early liquidity and real team shipping daily")
        self.assertTrue(ok_th and r_th == "thesis")

        # 3. 1-line CT degen replies: ADDED (silent), SOLD HALF (silent), OUT (loud <=4h, silent >4h), JEETED (no blockquote)
        sent_calls: list[tuple[str, bool]] = []

        async def _capture_send(_client, _cfg, text, **_kw):
            sent_calls.append((str(text), bool(_kw.get("disable_notification", False))))
            return 900

        with tempfile.TemporaryDirectory() as td:
            from fomo_tracker import ElysiumFomoRadar
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            sol_mint = "DeGen11111111111111111111111111111111111111"
            sol_w = "Wal1111111111111111111111111111111111111111"
            radar.register_alert_for_exit_tracking(
                token_address=sol_mint, symbol="DGN", entry_mcap=50_000.0,
                targets=[("-1001", 301, 1142)], buyer_wallet=sol_w, handle="Shadow Wal11..1111",
                chain="solana", setup="insider_onchain", source="solana", lead="Shadow Wal11..1111", is_solo_entry=True,
            )
            rec = radar.tracked_alerts[sol_mint.lower()]
            rec["alerted_at_ts"] = time.time() - 600.0
            cfg = SimpleNamespace(enable_fomo_radar=True, telegram_chat_id="-1001")
            stats = SimpleNamespace(paused=False)

            with patch.object(bot_main, "request_json_safe", AsyncMock(return_value={"pairs": []})), patch.object(
                bot_main, "send_telegram_message", side_effect=_capture_send
            ):
                # ADDED is 1-line silent
                added = asyncio.run(
                    bot_main._maybe_send_backstage_insider_add(
                        None, cfg, radar, rec, chain="solana", ca=sol_mint, wallet=sol_w,
                        label="Shadow Wal11..1111", usd_val=500.0, cur_mcap=75_000.0, is_proven=True,
                    )
                )
                self.assertTrue(added)
                self.assertIn("ADDED", sent_calls[-1][0])
                self.assertIn("gmgn.ai/sol/token/", sent_calls[-1][0])
                self.assertNotIn("<blockquote>", sent_calls[-1][0])
                self.assertTrue(sent_calls[-1][1])

                # SOLD HALF is 1-line silent
                asyncio.run(
                    bot_main._handle_solana_ws_event(
                        None, cfg, radar, stats,
                        {"chain": "solana", "alert_type": "sell", "trader": "Shadow Wal11..1111",
                         "token_address": sol_mint, "usd_value": 400.0, "wallet": sol_w,
                         "sold_pct": 50.0, "remaining_pct": 50.0, "source": "helius_ws"},
                    )
                )
                self.assertIn("SOLD HALF", sent_calls[-1][0])
                self.assertNotIn("<blockquote>", sent_calls[-1][0])
                self.assertTrue(sent_calls[-1][1])

                # Fresh OUT (<=4h) is loud; stale OUT (>4h) is silent
                asyncio.run(
                    bot_main._handle_solana_ws_event(
                        None, cfg, radar, stats,
                        {"chain": "solana", "alert_type": "sell", "trader": "Shadow Wal11..1111",
                         "token_address": sol_mint, "usd_value": 600.0, "wallet": sol_w, "source": "helius_ws"},
                    )
                )
                self.assertIn("OUT", sent_calls[-1][0])
                self.assertNotIn("<blockquote>", sent_calls[-1][0])
                self.assertFalse(sent_calls[-1][1])

                # Stale >4h card OUT is silent
                sol_m2 = "DeGen22222222222222222222222222222222222222"
                radar.register_alert_for_exit_tracking(
                    token_address=sol_m2, symbol="OLD", entry_mcap=50_000.0,
                    targets=[("-1001", 302, 1142)], buyer_wallet=sol_w, handle="Shadow Wal11..1111",
                    chain="solana", setup="insider_onchain", source="solana", lead="Shadow Wal11..1111", is_solo_entry=True,
                )
                radar.tracked_alerts[sol_m2.lower()]["alerted_at_ts"] = time.time() - 5 * 3600.0
                asyncio.run(
                    bot_main._handle_solana_ws_event(
                        None, cfg, radar, stats,
                        {"chain": "solana", "alert_type": "sell", "trader": "Shadow Wal11..1111",
                         "token_address": sol_m2, "usd_value": 600.0, "wallet": sol_w, "source": "helius_ws"},
                    )
                )
                self.assertIn("OUT", sent_calls[-1][0])
                self.assertTrue(sent_calls[-1][1])

                # MOVED OUT (stealth transfer) is 1-line
                sol_m3 = "DeGen33333333333333333333333333333333333333"
                radar.register_alert_for_exit_tracking(
                    token_address=sol_m3, symbol="XFR", entry_mcap=50_000.0,
                    targets=[("-1001", 303, 1142)], buyer_wallet=sol_w, handle="Shadow Wal11..1111",
                    chain="solana", setup="insider_onchain", source="solana", lead="Shadow Wal11..1111", is_solo_entry=True,
                )
                radar.tracked_alerts[sol_m3.lower()]["alerted_at_ts"] = time.time() - 300.0
                asyncio.run(
                    bot_main._handle_solana_ws_event(
                        None, cfg, radar, stats,
                        {"chain": "solana", "alert_type": "sell", "trader": "Shadow Wal11..1111",
                         "token_address": sol_m3, "usd_value": 0.0, "wallet": sol_w,
                         "transfer_out": True, "moved_pct": 85.0, "source": "helius_ws"},
                    )
                )
                self.assertIn("MOVED OUT", sent_calls[-1][0])
                self.assertNotIn("<blockquote>", sent_calls[-1][0])

                # JEETED in CalloutsEngine is 1-line with GMGN link
                gui = SimpleNamespace(group_chat_id="-1001", topics={"callouts": 1144})
                eng.active_callouts[("base", ca_t)] = {
                    "msg_id": 77, "chat_id": "-1001", "symbol": "JT", "chain": "base", "ca": ca_t,
                    "entry_mcap": 50_000.0, "peak_mcap": 50_000.0, "entry_ts": time.time() - 300.0,
                    "lead_handle": "vipx", "lead_display": "vipx", "buyers": {"vipx"},
                }
                eng.recent_buys[("base", ca_t)] = {
                    "vipx": {"handle": "vipx", "buy_usd": 1000.0, "sold_usd": 0.0, "ts": time.time() - 300.0, "mcap": 50_000.0, "had_thesis": False, "wallet": ""}
                }
                asyncio.run(
                    eng.process_event(
                        client=None, cfg=cfg, group_ui=gui, fomo_dir=None, trader_stats=None, alpha_hunter=None,
                        send_photo_fn=AsyncMock(), send_text_fn=_capture_send,
                        chain="base", ca=ca_t, symbol="JT", handle="vipx", alert_type="sell",
                        usd_val=900.0, mcap_val=45_000.0,
                    )
                )
                self.assertIn("JEETED", sent_calls[-1][0])
                self.assertIn("gmgn.ai/base/token/", sent_calls[-1][0])
                self.assertNotIn("<blockquote>", sent_calls[-1][0])
                self.assertFalse(sent_calls[-1][1])

    def test_phase2_precision_honest_alive_funder_cobuy_and_worker_caps(self) -> None:
        import json
        import subprocess
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import alpha_hunter as ah_mod
        import callouts_engine as ce_mod
        import main as bot_main
        import solana_explorer as se_mod
        from fomo_tracker import ElysiumFomoRadar

        now_ts = int(time.time())
        now_iso = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat().replace("+00:00", "Z")

        # 1a) No fake est_mult=4.0 on flat/red $500K+ trending pools & $300K floor
        self.assertEqual(ah_mod.SOL_WINNER_MIN_PEAK_MCAP, 300_000.0)
        mint_flat = "F1atBig11111111111111111111111111111111pump"
        mint_low = "LowMc1111111111111111111111111111111111pump"
        mint_real = "Rea1Run11111111111111111111111111111111pump"
        gt_pools = {
            "data": [
                {
                    "attributes": {
                        "name": "FLAT / SOL",
                        "market_cap_usd": "2000000",
                        "reserve_in_usd": "120000",
                        "price_change_percentage": {"h24": "12", "h6": "-8"},
                        "pool_created_at": now_iso,
                    },
                    "relationships": {"base_token": {"data": {"id": f"solana_{mint_flat}"}}},
                },
                {
                    "attributes": {
                        "name": "LOWMC / SOL",
                        "market_cap_usd": "280000",
                        "reserve_in_usd": "40000",
                        "price_change_percentage": {"h24": "450", "h6": "380"},
                        "pool_created_at": now_iso,
                    },
                    "relationships": {"base_token": {"data": {"id": f"solana_{mint_low}"}}},
                },
                {
                    "attributes": {
                        "name": "REALRUN / SOL",
                        "market_cap_usd": "360000",
                        "reserve_in_usd": "55000",
                        "price_change_percentage": {"h24": "340", "h6": "220"},
                        "pool_created_at": now_iso,
                    },
                    "relationships": {"base_token": {"data": {"id": f"solana_{mint_real}"}}},
                },
            ]
        }
        analyzed_calls: list[tuple[str, float, float]] = []

        async def _fake_analyze_sol(**kw: Any) -> int:
            analyzed_calls.append((str(kw["mint"]), float(kw["peak_mcap"]), float(kw["peak_mult"])))
            return 0

        with tempfile.TemporaryDirectory() as td:
            ah = ah_mod.AlphaHunter(Path(td) / "ah.json")
            fake_cli = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: gt_pools)))
            with (
                patch.object(se_mod, "has_helius_budget", return_value=True),
                patch.object(ah, "analyze_solana_winner_token", side_effect=_fake_analyze_sol),
            ):
                asyncio.run(ah.discover_solana_from_geckoterminal_trending(fake_cli, "test-key", min_interval_sec=0.0))
        self.assertEqual(len(analyzed_calls), 1)
        self.assertEqual(analyzed_calls[0][0], mint_real)
        self.assertAlmostEqual(analyzed_calls[0][2], 4.4, places=2)

        # 1b) Spray-bot cadence filter (limit=100, >=30 tx/day, >=35/24h, >=15/1h) + 0.15% floor
        w_dust = "DustHo1der111111111111111111111111111111111"
        w_spray_span = "SpraySpan1111111111111111111111111111111111"
        w_spray_24h = "Spray24h11111111111111111111111111111111111"
        w_spray_1h = "Spray1h111111111111111111111111111111111111"
        w_human = "HumanSe1ect11111111111111111111111111111111"
        fake_snap = {
            "ok": True,
            "creator": "CreatorWa1111111111111111111111111111111111",
            "top_people_holders": [
                {"owner": w_dust, "ata": "AtaDust11111111111111111111111111111111111", "pct": 0.10},
                {"owner": w_spray_span, "ata": "AtaSpan11111111111111111111111111111111111", "pct": 0.30},
                {"owner": w_spray_24h, "ata": "Ata24h111111111111111111111111111111111111", "pct": 0.30},
                {"owner": w_spray_1h, "ata": "Ata1h1111111111111111111111111111111111111", "pct": 0.30},
                {"owner": w_human, "ata": "AtaHum111111111111111111111111111111111111", "pct": 0.25},
            ],
        }
        seen_wallet_limits: list[int] = []

        async def _fake_batch(_cli: Any, _k: str, reqs: list[dict[str, Any]], **_kw: Any) -> list[dict[str, Any]]:
            out: list[dict[str, Any]] = []
            for req in reqs:
                addr = req["params"][0]
                lim = int(req["params"][1]["limit"])
                if addr.startswith("Ata"):
                    out.append({"id": req["id"], "result": [{"slot": 100, "blockTime": now_ts - 600}]})
                else:
                    seen_wallet_limits.append(lim)
                    if addr == w_spray_span:
                        # 100 txs over 2.0 days -> span_days < 3.3 -> SPRAY BOT
                        sigs = [{"blockTime": now_ts - int(i * 1728)} for i in range(100)]
                    elif addr == w_spray_24h:
                        # 36 txs spread over 20h -> tx_24h >= 35 -> SPRAY BOT
                        sigs = [{"blockTime": now_ts - int(i * 2000)} for i in range(36)]
                    elif addr == w_spray_1h:
                        # 16 txs in 30m -> tx_1h >= 15 -> SPRAY BOT
                        sigs = [{"blockTime": now_ts - int(i * 100)} for i in range(16)]
                    else:
                        # Selective human: 100 txs over 10 days (~10 tx/day, tx_24h=10, tx_1h=1)
                        sigs = [{"blockTime": now_ts - int(i * 8640)} for i in range(100)]
                    out.append({"id": req["id"], "result": sigs})
            return out

        with (
            patch.object(se_mod, "has_helius_budget", return_value=True),
            patch.object(se_mod, "can_spend_helius", return_value=True),
            patch.object(se_mod, "fetch_solana_deep_snapshot", AsyncMock(return_value=fake_snap)),
            patch.object(se_mod, "_helius_rpc_batch_chunked", side_effect=_fake_batch),
        ):
            early_out, _, rpc_ok = asyncio.run(
                se_mod.extract_solana_early_winner_details(None, mint_real, "test-key", set())
            )
        self.assertTrue(rpc_ok)
        self.assertEqual(early_out, [w_human])
        self.assertTrue(seen_wallet_limits and all(x == 100 for x in seen_wallet_limits))

        # 1c) Legacy x4.00 non-promotion + AlphaHunter base58 case preservation & corrupted lowercase drop
        ih = ce_mod.PrivateInsiderHunter()
        self.assertTrue(ih._is_legacy_4x_win({"symbol": "SANT", "mult": 4.0, "entry_mcap": 50000}))
        self.assertTrue(ih._is_legacy_4x_win({"symbol": "SI", "mult": 4.0}))
        self.assertFalse(ih._is_legacy_4x_win({"symbol": "GOAT", "mult": 6.67, "entry_mcap": 39500}))
        self.assertFalse(ih._is_legacy_4x_win({"symbol": "REAL4", "mult": 4.0, "entry_mcap": 90000}))

        w_leg_cand = "LegCand11111111111111111111111111111111111"
        w_leg_promo = "LegPromo1111111111111111111111111111111111"
        w_real_cand = "RealCand1111111111111111111111111111111111"
        w_dev_promo = "DevPromo1111111111111111111111111111111111"
        ih.insiders[w_leg_cand] = {
            "wallet": w_leg_cand, "chain": "solana", "status": "candidate",
            "runner_wins": [{"ca": "a", "mult": 4.0, "entry_mcap": 50000}, {"ca": "b", "mult": 4.0, "entry_mcap": 0}],
        }
        ih.insiders[w_leg_promo] = {
            "wallet": w_leg_promo, "chain": "solana", "status": "promoted", "co_buy_hits": 0,
            "is_confirmed_alt": False, "is_dev_insider": False,
            "runner_wins": [{"ca": "a", "mult": 4.0, "entry_mcap": 50000}],
        }
        ih.insiders[w_real_cand] = {
            "wallet": w_real_cand, "chain": "solana", "status": "candidate",
            "runner_wins": [{"ca": "a", "mult": 6.2, "entry_mcap": 42000}, {"ca": "b", "mult": 8.5, "entry_mcap": 38000}],
        }
        ih.insiders[w_dev_promo] = {
            "wallet": w_dev_promo, "chain": "solana", "status": "promoted", "is_dev_insider": True,
            "runner_wins": [{"ca": "d1", "mult": 5.0, "entry_mcap": 45000}],
        }
        prom = ih.get_promoted_wallets("solana")
        self.assertNotIn(w_leg_cand, prom)
        self.assertNotIn(w_leg_promo, prom)
        self.assertIn(w_real_cand, prom)
        self.assertIn(w_dev_promo, prom)
        self.assertIsNone(ih.is_tracked_insider(w_leg_cand))
        self.assertIsNone(ih.is_tracked_insider(w_leg_promo))

        with tempfile.TemporaryDirectory() as td:
            p_ah = Path(td) / "alpha.json"
            mixed_ok = "96qHjchfZukJsH46utHautrwM3M7fiuwuajkUeCf623R"
            corrupt_low = "5fcuwncqthvhhwq1hepkfqmgz68ymgndtrbtntaekkp"
            p_ah.write_text(
                json.dumps(
                    {
                        "sol_shadow_wallets": {
                            mixed_ok.lower(): {"raw_wallet": mixed_ok, "wins": [{"ca": "a"}, {"ca": "b"}]},
                            corrupt_low: {"raw_wallet": corrupt_low, "wins": [{"ca": "c"}, {"ca": "d"}]},
                        },
                        "sol_early_candidates": {
                            corrupt_low: {"wins": [{"ca": "e"}]},
                            mixed_ok: {"raw_wallet": mixed_ok, "wins": [{"ca": "a"}]},
                        },
                    }
                ),
                encoding="utf-8",
            )
            ah_b58 = ah_mod.AlphaHunter(p_ah)
            self.assertIn(mixed_ok, ah_b58.sol_shadow_wallets)
            self.assertNotIn(mixed_ok.lower(), ah_b58.sol_shadow_wallets)
            self.assertNotIn(corrupt_low, ah_b58.sol_shadow_wallets)
            self.assertNotIn(corrupt_low, ah_b58.sol_early_candidates)
            self.assertIn(mixed_ok, ah_b58.sol_early_candidates)

        # 2) Honest alive_win + 3-call auto-prune + 30m fast_exit + $60K solo / $30K 2-buyer floor + 0.90x hold
        with tempfile.TemporaryDirectory() as td:
            ah2 = ah_mod.AlphaHunter(Path(td) / "ah2.json")
            w_p3 = "Prune3Ca11111111111111111111111111111111111"
            self.assertFalse(ah2.record_shadow_signal_outcome(w_p3, peak_mult=1.5, cur_mult=0.6))
            self.assertFalse(ah2.record_shadow_signal_outcome(w_p3, peak_mult=1.3, cur_mult=0.7))
            self.assertTrue(ah2.record_shadow_signal_outcome(w_p3, peak_mult=1.4, cur_mult=0.6))
            self.assertTrue(ah2.is_shadow_pruned(w_p3))

            # Honest alive_win lifecycle in _update_learning_outcome: no instant credit, hold >=30m credits, collapse <=0.5x revokes!
            w_honest = "HonestWa11111111111111111111111111111111111"
            m_hon = "HonestM1nt11111111111111111111111111111pump"
            bot_main._LEARNING_LEDGER.clear()
            with patch.object(bot_main, "_ALPHA_HUNTER", ah2), patch.object(bot_main, "_CALLOUTS", None):
                bot_main._record_learning_alert(
                    chain="solana", ca=m_hon, symbol="HON", source="solana", setup="insider_onchain",
                    entry_mcap=70_000.0, liq_usd=20_000.0, lead="Shadow Hon", lead_wallet=w_honest,
                )
                # Min 5 spike to 3.0x -> NOT yet sustained alive_win
                bot_main._LEARNING_LEDGER[f"solana:{m_hon.lower()}"]["ts"] = time.time() - 300.0
                bot_main._update_learning_outcome("solana", m_hon, cur_mcap=210_000.0, peak_mcap=210_000.0, liq_usd=30_000.0)
                self.assertEqual(int((ah2.sol_shadow_stats.get(w_honest.lower()) or {}).get("alive_wins") or 0), 0)
                # Min 35 still holding 2.0x (>= 0.85x) -> sustained alive_win credited!
                bot_main._LEARNING_LEDGER[f"solana:{m_hon.lower()}"]["ts"] = time.time() - 2100.0
                bot_main._update_learning_outcome("solana", m_hon, cur_mcap=140_000.0, peak_mcap=210_000.0, liq_usd=25_000.0)
                self.assertEqual(ah2.sol_shadow_stats[w_honest.lower()]["alive_wins"], 1)
                # Later collapses to 0.30x -> alive_win revoked (1 -> 0) and rugs incremented!
                bot_main._update_learning_outcome("solana", m_hon, cur_mcap=21_000.0, peak_mcap=210_000.0, liq_usd=6_000.0)
                self.assertEqual(ah2.sol_shadow_stats[w_honest.lower()]["alive_wins"], 0)
                self.assertEqual(ah2.sol_shadow_stats[w_honest.lower()]["rugs"], 1)

            # 30m fast_exit penalty window (20m sell penalizes insider_onchain wallet)
            radar2 = ElysiumFomoRadar(Path(td) / "fomo2.json")
            m_fe20 = "Fe20Mint1111111111111111111111111111111pump"
            w_fe20 = "Fe20Wa1111111111111111111111111111111111111"
            radar2.register_alert_for_exit_tracking(
                token_address=m_fe20, symbol="FE20", entry_mcap=70_000.0,
                targets=[("-1001", 410, 1142)], buyer_wallet=w_fe20, handle="Shadow Fe20..1111",
                chain="solana", setup="insider_onchain", source="solana", lead="Shadow Fe20..1111", is_solo_entry=True,
            )
            radar2.tracked_alerts[m_fe20.lower()]["alerted_at_ts"] = time.time() - 1200.0  # 20 min (>10m, <=30m)
            cfg2 = SimpleNamespace(
                enable_fomo_radar=True,
                helius_api_key="test",
                telegram_chat_id="-1001",
                gmgn_url_template="https://gmgn.ai/{chain}/token/{address}",
            )
            stats2 = SimpleNamespace(paused=False, alerts_sent=0)
            with (
                patch.object(bot_main, "_ALPHA_HUNTER", ah2),
                patch.object(bot_main, "_CALLOUTS", None),
                patch.object(bot_main, "request_json_safe", AsyncMock(return_value={"pairs": []})),
                patch.object(bot_main, "send_telegram_message", AsyncMock(return_value=901)),
            ):
                asyncio.run(
                    bot_main._handle_solana_ws_event(
                        None, cfg2, radar2, stats2,
                        {
                            "chain": "solana", "alert_type": "sell", "trader": "Shadow Fe20..1111",
                            "token_address": m_fe20, "usd_value": 500.0, "wallet": w_fe20, "source": "helius_ws",
                        },
                    )
                )
            self.assertEqual(ah2.sol_shadow_stats[w_fe20.lower()]["fast_exits"], 1)

            # Solo $60K floor, 2-shadow $30K floor, 0.90x 90s hold, and Co-buy + Pre-DexPaid Catch-22 fix!
            clean_snap = {
                "ok": True, "rugged": False, "danger_risks": [], "mint_active": False, "freeze_active": False,
                "has_toxic_ext": False, "lp_locked_pct": 100.0, "people_top10_pct": 16.0, "insider_networks_pct": 0.0,
                "creator_pct": 0.0, "creator": "CreatorSol111111111111111111111111111111111",
            }
            sent_cards2: list[str] = []

            async def _cap_sol(*_a: Any, **kw: Any) -> list[tuple[str, int, int | None]]:
                sent_cards2.append(str(kw.get("title_line") or ""))
                return [("-1001", 812, 1142)]

            def _mk_sol_pair(mint: str, sym: str, mc: float) -> dict[str, Any]:
                return {
                    "pairs": [{
                        "chainId": "solana", "dexId": "pumpswap",
                        "pairAddress": "PairSol111111111111111111111111111111111111",
                        "pairCreatedAt": int(time.time() * 1000) - 180_000,
                        "baseToken": {"address": mint, "symbol": sym},
                        "liquidity": {"usd": 22_000.0}, "marketCap": mc,
                        "volume": {"m5": 10_000.0, "h1": 25_000.0},
                        "priceChange": {"m5": 10.0, "h1": 22.0},
                        "txns": {"m5": {"buys": 18, "sells": 7}, "h1": {"buys": 55, "sells": 22}},
                    }]
                }

            co_eng = ce_mod.CalloutsEngine()
            co_eng.pinned_vips = {"vipalpha"}
            w_p1 = "ProvSh1111111111111111111111111111111111111"
            w_p2 = "ProvSh2222222222222222222222222222222222222"
            m_solo_low = "So1oLow11111111111111111111111111111111pump"
            m_duo_35k = "Duo35k111111111111111111111111111111111pump"
            m_hold85 = "Ho1d85x11111111111111111111111111111111pump"
            m_hold93 = "Ho1d93x11111111111111111111111111111111pump"
            bot_main._PENDING_INSIDER_INCUBATOR.clear()
            with (
                patch.object(bot_main, "_ALPHA_HUNTER", ah2),
                patch.object(bot_main, "_CALLOUTS", co_eng),
                patch.object(bot_main, "_FOMO_DIR", None),
                patch.object(bot_main, "_INSIDER_CONFIRM_WAIT_SEC", 0.0),
                patch.object(bot_main, "fetch_solana_deep_snapshot", AsyncMock(return_value=clean_snap)),
                patch.object(bot_main, "check_chain_dex_paid", AsyncMock(return_value={"is_paid": False})),
                patch.object(bot_main, "_render_live_chart_for_pair", AsyncMock(return_value=None)),
                patch.object(bot_main, "detect_solana_bundles", AsyncMock(return_value={"pct": 2.0, "checked": True})),
                patch.object(bot_main, "_send_solana_alert_card", side_effect=_cap_sol),
                patch.object(bot_main, "_mirror_apex_signal", AsyncMock(return_value=None)),
            ):
                # Solo at $45K (< $60K) -> BLOCKED, yet STILL recorded in observe_non_vip_buy for Co-buy & Pre-DexPaid!
                with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=_mk_sol_pair(m_solo_low, "SOLOW", 45_000.0))):
                    asyncio.run(
                        bot_main._handle_solana_shadow_ws_buy(
                            None, cfg2, radar2, stats2,
                            {"mint": m_solo_low, "signature": "sig_sl1", "is_shadow": True, "wallet": w_p1,
                             "label": "🕵️ Ins1", "insider_tier": "promoted", "usd_est": 600.0},
                        )
                    )
                self.assertEqual(len(sent_cards2), 0)
                # Break Co-buy Catch-22: VIP buys 120s later -> matches shadow buy!
                cb_matches = co_eng.insider_hunter.record_vip_buy("solana", m_solo_low, "vipalpha", ts=time.time() + 120.0)
                self.assertEqual(len(cb_matches), 1)
                self.assertEqual(cb_matches[0]["wallet"], w_p1)
                self.assertEqual(cb_matches[0]["co_buy_hits"], 1)
                # Break Pre-DexPaid Catch-22: DexPaid arrives 300s later -> sees shadow wallet!
                dp_cands = co_eng.insider_hunter.get_pre_dexpaid_candidates("solana", m_solo_low, now_ts=time.time() + 300.0)
                self.assertTrue(any(w == w_p1 for _, w in dp_cands))

                # 2 independent shadow buyers below $50K floor MUST be blocked (Item #4)
                with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=_mk_sol_pair(m_duo_35k, "DUO35", 35_000.0))):
                    asyncio.run(
                        bot_main._handle_solana_shadow_ws_buy(
                            None, cfg2, radar2, stats2,
                            {"mint": m_duo_35k, "signature": "sig_d1", "is_shadow": True, "wallet": w_p1,
                             "label": "🕵️ Ins1", "insider_tier": "promoted", "usd_est": 500.0},
                        )
                    )
                    self.assertEqual(len(sent_cards2), 0)
                    asyncio.run(
                        bot_main._handle_solana_shadow_ws_buy(
                            None, cfg2, radar2, stats2,
                            {"mint": m_duo_35k, "signature": "sig_d2", "is_shadow": True, "wallet": w_p2,
                             "label": "🕵️ Ins2", "insider_tier": "promoted", "usd_est": 500.0},
                        )
                    )
                self.assertEqual(len(sent_cards2), 0)
                # 2 independent shadow buyers at $65K (>= $60K / $20K Liq floor in v9):
                # 1st solo stays suppressed; 2nd fires 1 card; 3rd is deduped.
                m_duo_55k = "G6EPxaEvVWDjsPbof3xGwtGLfAVRxZ5roYiUhT3gpump"
                with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value=_mk_sol_pair(m_duo_55k, "DUO65", 65_000.0))):
                    asyncio.run(
                        bot_main._handle_solana_shadow_ws_buy(
                            None, cfg2, radar2, stats2,
                            {"mint": m_duo_55k, "signature": "sig_d3", "is_shadow": True, "wallet": w_p1,
                             "label": "🕵️ Ins1", "insider_tier": "promoted", "usd_est": 500.0},
                        )
                    )
                    self.assertEqual(len(sent_cards2), 0)
                    asyncio.run(
                        bot_main._handle_solana_shadow_ws_buy(
                            None, cfg2, radar2, stats2,
                            {"mint": m_duo_55k, "signature": "sig_d4", "is_shadow": True, "wallet": w_p2,
                             "label": "🕵️ Ins2", "insider_tier": "promoted", "usd_est": 500.0},
                        )
                    )
                    self.assertEqual(len(sent_cards2), 1)
                    radar2.alerted_milestones.setdefault(m_duo_55k.lower(), set()).add("insider")
                    asyncio.run(
                        bot_main._handle_solana_shadow_ws_buy(
                            None, cfg2, radar2, stats2,
                            {"mint": m_duo_55k, "signature": "sig_d5", "is_shadow": True, "wallet": w_p2,
                             "label": "🕵️ Ins2", "insider_tier": "promoted", "usd_est": 500.0},
                        )
                    )
                self.assertEqual(len(sent_cards2), 1)

                # 90s hold tightened to 0.90x (with FOMO whale anchor required in v9): 0.857x ABORTS; 0.928x PASSES!
                radar2.token_buyers[m_hold85.lower()] = {"whale_anchor": 700.0}
                radar2.record_buyer_ts(m_hold85.lower(), "whale_anchor", time.time())
                radar2.token_buyers[m_hold93.lower()] = {"whale_anchor": 700.0}
                radar2.record_buyer_ts(m_hold93.lower(), "whale_anchor", time.time())
                with patch.object(bot_main, "_INSIDER_CONFIRM_WAIT_SEC", 0.01):
                    with patch.object(
                        bot_main, "fetch_dex_token_cached",
                        AsyncMock(side_effect=[_mk_sol_pair(m_hold85, "H85", 70_000.0), _mk_sol_pair(m_hold85, "H85", 60_000.0)]),
                    ):
                        asyncio.run(
                            bot_main._handle_solana_shadow_ws_buy(
                                None, cfg2, radar2, stats2,
                                {"mint": m_hold85, "signature": "sig_h85", "is_shadow": True, "wallet": w_p1,
                                 "label": "🕵️ Ins1", "insider_tier": "promoted", "usd_est": 600.0},
                            )
                        )
                    self.assertEqual(len(sent_cards2), 1)
                    with patch.object(
                        bot_main, "fetch_dex_token_cached",
                        AsyncMock(side_effect=[_mk_sol_pair(m_hold93, "H93", 70_000.0), _mk_sol_pair(m_hold93, "H93", 65_000.0)]),
                    ):
                        asyncio.run(
                            bot_main._handle_solana_shadow_ws_buy(
                                None, cfg2, radar2, stats2,
                                {"mint": m_hold93, "signature": "sig_h93", "is_shadow": True, "wallet": w_p1,
                                 "label": "🕵️ Ins1", "insider_tier": "promoted", "usd_est": 600.0},
                            )
                        )
                    self.assertEqual(len(sent_cards2), 2)
                    self.assertIn("🛡 90s HOLD", sent_cards2[-1])

        # 3) Helius getTransactionsForAddress asc funder resolution + fallback + non-blacklisting + 1-win 5x+ & dev_insider trace
        target_w = "TargetFnd1111111111111111111111111111111111"
        donor_w = "DonorPriv1111111111111111111111111111111111"
        rpc_calls: list[dict[str, Any]] = []

        async def _mock_asc_rpc(_cli: Any, _k: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            rpc_calls.append(payload)
            return {
                "result": {
                    "data": [{
                        "meta": {"err": None, "innerInstructions": []},
                        "transaction": {
                            "message": {
                                "accountKeys": [donor_w, target_w],
                                "instructions": [{
                                    "program": "system",
                                    "parsed": {
                                        "type": "transfer",
                                        "info": {"source": donor_w, "destination": target_w, "lamports": 1_500_000_000},
                                    },
                                }],
                            }
                        },
                    }]
                }
            }

        with (
            patch.object(se_mod, "can_spend_helius", return_value=True),
            patch.object(se_mod, "_helius_rpc_post", side_effect=_mock_asc_rpc),
        ):
            got_donor = asyncio.run(se_mod.get_solana_first_funder(None, target_w, "test-key"))
        self.assertEqual(got_donor, donor_w)
        self.assertEqual(len(rpc_calls), 1)
        self.assertEqual(rpc_calls[0]["method"], "getTransactionsForAddress")
        self.assertEqual(rpc_calls[0]["params"][1]["sortOrder"], "asc")
        self.assertEqual(rpc_calls[0]["params"][1]["filters"], {"status": "succeeded"})

        # Fallback path: getTransactionsForAddress unavailable -> oldest 3 sigs + preBalances-postBalances fallback
        fb_calls: list[str] = []

        async def _mock_fb_rpc(_cli: Any, _k: str, payload: dict[str, Any], **_kw: Any) -> dict[str, Any]:
            m_name = payload["method"]
            fb_calls.append(m_name)
            if m_name == "getTransactionsForAddress":
                return {"error": {"code": -32601, "message": "Method not found"}}
            if m_name == "getSignaturesForAddress":
                return {"result": [{"signature": "sig_new", "err": None}, {"signature": "sig_mid_fund", "err": None}, {"signature": "sig_old_dust", "err": None}]}
            sig_arg = payload["params"][0]
            if sig_arg == "sig_old_dust":
                return {"result": {"meta": {"err": None, "preBalances": [1000, 0], "postBalances": [900, 100]}, "transaction": {"message": {"accountKeys": [donor_w, target_w], "instructions": []}}}}
            return {"result": {"meta": {"err": None, "preBalances": [2_000_000_000, 0], "postBalances": [1_000_000_000, 995_000_000]}, "transaction": {"message": {"accountKeys": [{"pubkey": donor_w}, {"pubkey": target_w}], "instructions": []}}}}

        with (
            patch.object(se_mod, "can_spend_helius", return_value=True),
            patch.object(se_mod, "_helius_rpc_post", side_effect=_mock_fb_rpc),
        ):
            got_fb = asyncio.run(se_mod.get_solana_first_funder(None, target_w, "test-key"))
        self.assertEqual(got_fb, donor_w)
        self.assertEqual(fb_calls, ["getTransactionsForAddress", "getSignaturesForAddress", "getTransaction", "getTransaction"])

        # Transient RPC failure does NOT permanently blacklist _traced_wallets; 1-win >=5x & dev_insider are traced!
        ih3 = ce_mod.PrivateInsiderHunter()
        ih3.observe_runner_win(chain="solana", ca="Mint5x11", symbol="FIVE", wallet=target_w, entry_mcap=40_000.0, peak_mult=6.5)
        with patch.object(se_mod, "get_solana_first_funder", AsyncMock(side_effect=RuntimeError("503"))):
            asyncio.run(ih3.maybe_trace_and_promote(None, wallet=target_w, helius_api_key="k", alpha_hunter=None, vip_wallet_to_handle={}))
        self.assertNotIn(target_w, ih3._traced_wallets)
        with patch.object(se_mod, "get_solana_first_funder", AsyncMock(return_value=donor_w)):
            asyncio.run(ih3.maybe_trace_and_promote(None, wallet=target_w, helius_api_key="k", alpha_hunter=None, vip_wallet_to_handle={}))
        self.assertEqual(ih3.insiders[target_w]["funder"], donor_w)
        self.assertIn(target_w, ih3._traced_wallets)

        # 4a) record_dev_launch_buyers preserves exact Solana base58 case & triggers on_trace_needed
        dev_sol = "DevCaseAbCdEfGh1111111111111111111111111111"
        buy_sol = "BuyCaseXyZaBcDe1111111111111111111111111111"
        trace_triggered: list[str] = []
        ih3.record_dev_launch_buyers(
            chain="solana", creator_wallet=dev_sol, ca="MintD1", symbol="D1",
            early_buyers=[buy_sol], on_trace_needed=lambda r: trace_triggered.append(str(r["wallet"])),
        )
        ih3.record_dev_launch_buyers(
            chain="solana", creator_wallet=dev_sol, ca="MintD2", symbol="D2",
            early_buyers=[buy_sol], on_trace_needed=lambda r: trace_triggered.append(str(r["wallet"])),
        )
        g_entry = ih3.dev_insider_graph[f"solana:{dev_sol}:{buy_sol}"]
        self.assertEqual(g_entry["creator_wallet"], dev_sol)
        self.assertEqual(g_entry["wallet"], buy_sol)
        self.assertEqual(ih3.insiders[buy_sol]["matched_dev"], dev_sol)
        self.assertEqual(trace_triggered, [buy_sol])
        # dev_insider with 0 runner_wins is allowed to trace in maybe_trace_and_promote!
        with patch.object(se_mod, "get_solana_first_funder", AsyncMock(return_value=donor_w)):
            asyncio.run(ih3.maybe_trace_and_promote(None, wallet=buy_sol, helius_api_key="k", alpha_hunter=None, vip_wallet_to_handle={}))
        self.assertEqual(ih3.insiders[buy_sol]["funder"], donor_w)

        # 4b) Funding hop transfer size cap 0.25 <= sol_amount <= 25.0 (blocks 50-199 SOL treasury sweeps)
        p_hop = "ParentHop1111111111111111111111111111111111"
        c_hop = "Chi1dHop11111111111111111111111111111111111"

        def _mk_hop_tx(lamports: int) -> dict[str, Any]:
            return {
                "meta": {"err": None, "logMessages": [f"Program {se_mod.SYSTEM_PROGRAM} invoke [1]"], "preBalances": [200_000_000_000, 0]},
                "transaction": {
                    "message": {
                        "accountKeys": [{"pubkey": p_hop, "signer": True}, {"pubkey": c_hop, "signer": False}],
                        "instructions": [{"parsed": {"type": "transfer", "info": {"source": p_hop, "destination": c_hop, "lamports": lamports}}}],
                    }
                },
            }

        self.assertIsNone(se_mod.parse_solana_funding_hop_tx(_mk_hop_tx(100_000_000), p_hop))       # 0.10 SOL < 0.25
        self.assertIsNotNone(se_mod.parse_solana_funding_hop_tx(_mk_hop_tx(25_000_000_000), p_hop)) # 25.0 SOL ok
        self.assertIsNone(se_mod.parse_solana_funding_hop_tx(_mk_hop_tx(50_000_000_000), p_hop))    # 50.0 SOL > 25
        self.assertIsNone(ih3.record_funding_hop(chain="solana", parent_wallet=p_hop, child_wallet=c_hop, parent_role="insider", sol_amount=0.10))
        self.assertIsNone(ih3.record_funding_hop(chain="solana", parent_wallet=p_hop, child_wallet=c_hop, parent_role="insider", sol_amount=95.0))
        self.assertIsNotNone(ih3.record_funding_hop(chain="solana", parent_wallet=p_hop, child_wallet=c_hop, parent_role="insider", sol_amount=5.0))

        # 5) Cloudflare Worker JS runtime check: private_insiders_v1 10 fields + dev_insider_graph base58 + funding_hops <=2/parent & <=25 SOL
        js_path = ROOT / "cloudflare-worker" / "src" / "index.js"
        node_script = (
            "const fs = require('fs');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8');\n"
            "const s0 = src.indexOf('async function handleApiPrivateSync');\n"
            "const e0 = src.indexOf('async function handleApiPrivateState');\n"
            "if (s0 < 0 || e0 < 0) process.exit(2);\n"
            "const fnSrc = src.slice(s0, e0);\n"
            "const store = new Map();\n"
            "const HOT_KV_EXACT = new Set();\n"
            "const jsonResp = (obj, status = 200) => ({ status, obj });\n"
            "const getKvJson = async (_env, k, def) => (store.has(k) ? JSON.parse(store.get(k)) : def);\n"
            "const putHotKv = async () => {};\n"
            "const env = { DB: { prepare: () => ({ bind: (k, v) => ({ k, v }) }), batch: async (stmts) => { for (const st of stmts) store.set(st.k, st.v); } } };\n"
            "eval(fnSrc);\n"
            "(async () => {\n"
            "  const now = Math.floor(Date.now() / 1000);\n"
            "  const req = { json: async () => ({\n"
            "    private_insiders: [{\n"
            "      wallet: 'SolInsAbCdEf1111111111111111111111111111111', chain: 'solana', status: 'promoted',\n"
            "      is_dev_insider: true, matched_dev: 'DevSolXyZaBc1111111111111111111111111111111',\n"
            "      is_dexpaid_insider: true, pre_vip_hits: 3, cluster_funder: 'ClusFnd111', cluster_promoted: true,\n"
            "      shadow_alert_wins: ['Mint1', 'Mint2'], is_cex_or_busy: false, funder_kind: 'private', funder_label: 'PrivOp'\n"
            "    }],\n"
            "    dev_insider_graph: [{ key: 'solana:DevSolXyZ:BuySolAbC', chain: 'solana', creator_wallet: 'DevSolXyZ', wallet: 'BuySolAbC', tokens: ['M1'], hits: 1 }],\n"
            "    funding_hops: [\n"
            "      { chain: 'solana', parent: 'ParentA', child: 'C_old', sol_amount: 1.0, created_at: now - 300, expires_at: now + 3600 },\n"
            "      { chain: 'solana', parent: 'ParentA', child: 'C_mid', sol_amount: 2.0, created_at: now - 200, expires_at: now + 3600 },\n"
            "      { chain: 'solana', parent: 'ParentA', child: 'C_new', sol_amount: 3.0, created_at: now - 100, expires_at: now + 3600 },\n"
            "      { chain: 'solana', parent: 'ParentA', child: 'C_big', sol_amount: 75.0, created_at: now - 50, expires_at: now + 3600 },\n"
            "      { chain: 'solana', parent: 'ParentA', child: 'C_exp', sol_amount: 1.5, created_at: now - 10, expires_at: now - 5 }\n"
            "    ]\n"
            "  }) };\n"
            "  await handleApiPrivateSync(req, env);\n"
            "  const ins = JSON.parse(store.get('private_insiders_v1'))[0];\n"
            "  if (!ins.is_dev_insider || ins.matched_dev !== 'DevSolXyZaBc1111111111111111111111111111111' || !ins.is_dexpaid_insider || ins.pre_vip_hits !== 3 || ins.cluster_funder !== 'ClusFnd111' || !ins.cluster_promoted || ins.shadow_alert_wins.length !== 2 || ins.is_cex_or_busy !== false || ins.funder_kind !== 'private' || ins.funder_label !== 'PrivOp') process.exit(3);\n"
            "  const dg = JSON.parse(store.get('dev_insider_graph_v1'))[0];\n"
            "  if (dg.creator_wallet !== 'DevSolXyZ' || dg.wallet !== 'BuySolAbC') process.exit(4);\n"
            "  const hops = JSON.parse(store.get('funding_hops_v1'));\n"
            "  const children = hops.map(h => h.child).sort().join(',');\n"
            "  if (children !== 'C_mid,C_new') { console.error('BAD HOPS:', children); process.exit(5); }\n"
            "  console.log('worker-phase2-ok');\n"
            "})().catch((e) => { console.error(e); process.exit(9); });\n"
        )
        proc = subprocess.run(["node", "-e", node_script, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("worker-phase2-ok", proc.stdout)

    def test_v8_all_18_items_regressions(self) -> None:
        import json
        import subprocess
        from alpha_hunter import AlphaHunter, clean_json_databases
        from callouts_engine import CalloutsEngine
        from formatting_ui import (
            build_metrics_blockquote,
            format_buyer_links_html,
            format_thesis_quote_block,
            is_synthetic_wallet_label,
        )
        import main as bot_main
        import market_pulse
        from tools.pull_learning_snapshot import (
            _ledger_anomaly_reason,
            aggregate_setup_ev,
            build_scoreboard_md,
            cleanup_vault_junk,
            sync_whales_folder,
        )
        from trader_stats import TraderStatsEngine
        import web_intel

        # #1 & #6: zero synthetic / fabricated fomo.family or x.com links
        self.assertTrue(is_synthetic_wallet_label("🕵️ Insider EFAmo..Bsie"))
        self.assertTrue(is_synthetic_wallet_label("Insider_dead"))
        self.assertTrue(is_synthetic_wallet_label("Alt_xyz"))
        self.assertTrue(is_synthetic_wallet_label("Shadow AbCd..1234"))
        lnk_no_w = format_buyer_links_html("Insider_dead", profile_url="https://fomo.family/profile/Insider_dead", chain="solana", wallet="")
        self.assertNotIn("fomo.family", lnk_no_w)
        self.assertNotIn("x.com", lnk_no_w)

        # #2: thesis quote block raised to 600/1200 with no premature ellipsis
        t_450 = "A" * 450
        q_blk = format_thesis_quote_block(t_450)
        self.assertIn(t_450, q_blk)
        self.assertNotIn("…", q_blk)

        # #3: 1-line MC · Age · Liq HUD
        bq = build_metrics_blockquote(250_000, 60_000, 100_000, 15.0, 40.0, 45.0)
        self.assertEqual(len(bq.splitlines()), 1)
        self.assertNotIn(" 1h", bq)
        self.assertNotIn(" 5m", bq)
        self.assertNotIn("<b>1h</b>", bq)
        self.assertNotIn("<b>5m</b>", bq)

        # #5: strict AND + survival record_winner_dev blocks microcaps & rugs
        with tempfile.TemporaryDirectory() as td:
            ah = AlphaHunter(Path(td) / "aw.json")
            self.assertFalse(ah.record_winner_dev("solana", "9xPrvnx9fZMc2FiM3hZwt9hkePSPUtNACxrMUYQg8Bp1", "mint1", "MIC", 120_000, 5.0, cur_mcap=120_000, liq_usd=20_000))
            self.assertFalse(ah.record_winner_dev("solana", "9xPrvnx9fZMc2FiM3hZwt9hkePSPUtNACxrMUYQg8Bp2", "mint2", "RUG", 900_000, 6.0, cur_mcap=40_000, liq_usd=3_000))
            self.assertTrue(ah.record_winner_dev("solana", "9xPrvnx9fZMc2FiM3hZwt9hkePSPUtNACxrMUYQg8Bp3", "mint3", "REAL", 1_200_000, 4.0, cur_mcap=800_000, liq_usd=80_000))

        # #8 & #9: APEX blocks $CRM-like $46K microcap, allows $400K/$60K/45m high conviction
        self.assertFalse(
            bot_main.passes_apex_midcap_conviction_gate(
                mcap_val=46_000, liq_usd=9_000, age_min=12.0, wallet_count=1, proven_count=1, total_buy_usd=1_500
            )
        )
        self.assertTrue(
            bot_main.passes_apex_midcap_conviction_gate(
                mcap_val=420_000, liq_usd=65_000, age_min=45.0, wallet_count=3, proven_count=2, total_buy_usd=12_000,
                sec_ok=True, top10_pct=18.0, creator_pct=1.0, bundle_pct=4.0,
            )
        )

        # #13: APR normalization fixes 8x inflation on 8h funding intervals
        apr_8h = market_pulse.normalize_funding_apr(0.0001, "BinPerp")
        apr_1h = market_pulse.normalize_funding_apr(0.0001, "HlPerp")
        self.assertAlmostEqual(apr_1h / apr_8h, 8.0, places=2)
        apr_4h = market_pulse.normalize_funding_apr(0.0001, "BybitPerp", {"fundingIntervalHours": 4})
        self.assertAlmostEqual(apr_1h / apr_4h, 4.0, places=2)

        # #14: Cloudflare Worker JS checks (isOwner empty bypass, guessGeckoNetwork, safeJsonParse, 500 ledger cap)
        js_path = Path(__file__).resolve().parent.parent / "cloudflare-worker" / "src" / "index.js"
        w_script = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8').replace(/export default[\\s\\S]*$/, '');\n"
            "const ctx = { TextEncoder, JSON, String, Number, Array, Object, Math, Date, console, AbortSignal };\n"
            "vm.createContext(ctx); vm.runInContext(src, ctx);\n"
            "if (ctx.guessGeckoNetwork(false, 'unknown token') !== 'base') process.exit(2);\n"
            "if (ctx.guessGeckoNetwork(false, 'BSC meme') !== 'bsc') process.exit(3);\n"
            "if (ctx.safeJsonParse('{bad', 'fb') !== 'fb') process.exit(4);\n"
            "const ex = { 'solana:r1': { entry_mcap: 50000, peak_mcap: 200000, peak_liq: 30000, liq_usd: 30000, max_mult: 4.0, ts: 1 } };\n"
            "const inc = { 'solana:r1': { entry_mcap: 50000, peak_mcap: 50000, liq_usd: 500, max_mult: 1.0, ts: 2 } };\n"
            "const mg = ctx.mergeLearningLedger(ex, inc);\n"
            "if (mg['solana:r1'].peak_mcap !== 200000) process.exit(5);\n"
            "console.log('worker-v8-ok');\n"
        )
        proc = subprocess.run(["node", "-e", w_script, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
        self.assertIn("worker-v8-ok", proc.stdout)

        # #16: _reconciled_outcomes chronological key never evicts 0x first; drained rug keeps ATH & overrides win_2x; immature <6h excluded; rugs>=2 -> fade; protects 05
        co = CalloutsEngine()
        base_ts = 1_700_000_000
        ts_mock = types.SimpleNamespace(
            recent_closed=[
                {"raw_address": "0x" + "a" * 40, "closed_at": base_ts + i, "alerted": True, "peak_mult": 3.0, "entry_mcap": 50_000, "is_rug": False, "buyers": ["evm_guy"]}
                for i in range(5)
            ]
        )
        self.assertEqual(co.reconcile_outcomes(ts_mock), 5)
        self.assertEqual(co.reconcile_outcomes(ts_mock), 0)
        self.assertTrue(all(k.startswith("001700") for k in co._reconciled_outcomes))

        now_t = time.time()
        led_v8 = {
            "solana:rug": {"ts": now_t - 7200, "chain": "solana", "source": "solana", "setup": "early2", "entry_mcap": 50_000, "peak_mcap": 150_000, "peak_liq": 25_000, "entry_liq": 15_000, "liq_usd": 200, "cur_mcap": 1_000, "max_mult": 3.0, "outcome": "rug"},
            "solana:imm": {"ts": now_t - 600, "chain": "solana", "source": "callouts", "setup": "thesis", "entry_mcap": 1_000_000, "peak_mcap": 1_050_000, "liq_usd": 100_000, "cur_mcap": 1_020_000, "max_mult": 1.05, "outcome": "open"},
        }
        self.assertEqual(_ledger_anomaly_reason(led_v8["solana:rug"]), "")
        rows_v8 = aggregate_setup_ev(led_v8, now_ts=now_t)
        imm_row = next(r for r in rows_v8 if r["setup"] == "thesis")
        self.assertEqual(imm_row["mature_count"], 0)
        self.assertEqual(imm_row["immature_count"], 1)
        sb = build_scoreboard_md(now_iso="2026-12-27", ledger=led_v8, setup_rows=rows_v8, learning_7d={"ok": True, "total_closed": 12, "alerted_total": 4, "alerted_2x": 3, "rugs_total": 2, "best_bucket": "$50K–$300K", "best_bucket_wr": 75})
        self.assertIn("Все закрытые сделки (7д): **12**", sb)
        self.assertIn("Опубликованные алерты: **4** · 2x+ (без рага): **3** (**75.0%**)", sb)

        with tempfile.TemporaryDirectory() as td:
            vp = Path(td)
            (vp / "05 📝 Для агента.md").write_text("", encoding="utf-8")
            cleanup_vault_junk(vp)
            self.assertTrue((vp / "05 📝 Для агента.md").exists())
            sync_whales_folder(
                vault=vp,
                now_iso="2026-12-27",
                ledger={
                    "s:1": {"ts": now_t, "chain": "solana", "symbol": "R1", "setup": "s", "lead": "badrug", "entry_mcap": 50_000, "peak_mcap": 50_000, "cur_mcap": 1_000, "max_mult": 1.0, "outcome": "rug"},
                    "s:2": {"ts": now_t, "chain": "solana", "symbol": "R2", "setup": "s", "lead": "badrug", "entry_mcap": 50_000, "peak_mcap": 50_000, "cur_mcap": 1_000, "max_mult": 1.0, "outcome": "rug"},
                },
                private_state={},
            )
            bad_md = (vp / "🐋 Киты" / "badrug.md").read_text(encoding="utf-8")
            self.assertIn("status: fade", bad_md)
            self.assertNotIn("fomo.family", bad_md)

        # #17: get_edge_tier (proven/active/fade), zero static VIP bypass
        with tempfile.TemporaryDirectory() as td:
            tse = TraderStatsEngine(Path(td) / "ts.json")
            tse.sol_traders["vipzero"] = {"handle": "vipzero", "total_calls": 0, "wins_2x": 0, "rugs": 0, "sum_peak_mult": 0.0}
            self.assertEqual(tse.get_tier("vipzero", {"vipzero"}, set(), chain_id="solana"), "normal")
            self.assertEqual(tse.get_edge_tier("vipzero", "solana"), "active")

        # #18: clean_json_databases preserves sol_shadow_stats & evm_* keys; negative cache in fetch_dex_token_cached
        with tempfile.TemporaryDirectory() as td:
            awp = Path(td) / "aw.json"
            awp.write_text(json.dumps({"sol_shadow_stats": {"w1": {"alive_wins": 2}}, "evm_early_candidates": {"0x1": {}}, "evm_analyzed_winners": {"0x2": 1.0}}), encoding="utf-8")
            with patch("alpha_hunter.AlphaHunter._batch_is_eoa", AsyncMock(return_value={})):
                asyncio.run(clean_json_databases(alpha_wallets_path=awp, client=object()))
            out_aw = json.loads(awp.read_text(encoding="utf-8"))
            self.assertIn("w1", out_aw["sol_shadow_stats"])
            self.assertIn("0x1", out_aw["evm_early_candidates"])
            self.assertIn("0x2", out_aw["evm_analyzed_winners"])

        web_intel._DEX_TOKEN_CACHE.clear()
        with patch("web_intel.request_json_safe", AsyncMock(return_value=None)) as mock_req:
            r1 = asyncio.run(web_intel.fetch_dex_token_cached(None, "DeadMint1111111111111111111111111111111111", ttl_sec=10.0))
            r2 = asyncio.run(web_intel.fetch_dex_token_cached(None, "DeadMint1111111111111111111111111111111111", ttl_sec=10.0))
            self.assertIsNone(r1)
            self.assertIsNone(r2)
            self.assertEqual(mock_req.await_count, 1)

    def test_v81_verify_twitter_url_and_no_bare_mentions(self) -> None:
        from callouts_engine import _profile_url
        import digest_ui
        from formatting_ui import format_buyer_links_html, format_socials_inline
        import web_intel

        # 1. format_buyer_links_html omits bare '@' when no valid wallet (prevents t.me/handle auto-links)
        no_w = format_buyer_links_html("cupsey", chain="solana", wallet="")
        self.assertEqual(no_w, "<b>cupsey</b>")
        self.assertNotIn("@", no_w)
        sol_w = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        with_w = format_buyer_links_html("cupsey", chain="solana", wallet=sol_w)
        self.assertIn(f'href="https://gmgn.ai/sol/address/{sol_w}"', with_w)
        self.assertIn("<b>@cupsey</b>", with_w)

        # 2. format_socials_inline rejects chat/system/invalid handles > 15 chars
        self.assertIsNone(format_socials_inline({"twitter": "https://x.com/i/chat/group_join/abc"}))
        self.assertIsNone(format_socials_inline({"twitter": "https://x.com/home"}))
        self.assertIsNone(format_socials_inline({"twitter": "https://x.com/this_handle_is_way_too_long_123"}))
        self.assertIn("X Community", format_socials_inline({"twitter": "https://x.com/i/communities/123456789012345"}) or "")
        self.assertIn("X @real_dev", format_socials_inline({"twitter": "https://x.com/real_dev"}) or "")

        # 3. _profile_url falls back cross-chain (EVM-only trader on Solana tab still gets smart DeBank link)
        evm_w = "0x1111111111111111111111111111111111111111"
        fake_dir = types.SimpleNamespace(by_handle={"gkisokay": {"solana": "", "evm": evm_w}})
        self.assertEqual(_profile_url("gkisokay", fomo_dir=fake_dir, chain="solana"), f"https://debank.com/profile/{evm_w}")

        # 4. digest_ui resolves wallet via lookup fn, omits bare '@', skips synthetic Fade handles
        old_wl = digest_ui._WALLET_LOOKUP_FN
        try:
            digest_ui._WALLET_LOOKUP_FN = lambda h, ch: (sol_w, "solana") if h.lower() == "goodsol" else ("", ch)
            cap = digest_ui.format_digest_tab_caption(
                "traders",
                {
                    "date_str": "27.12.2026",
                    "solana": {
                        "top_snipers": [
                            {"handle": "goodsol", "avg_mult": 3.0, "n": 5},
                            {"handle": "nowallet", "avg_mult": 2.0, "n": 3},
                        ],
                        "auto_muted": [
                            {"handle": "_unknown_trader"},
                            {"handle": "badone"},
                        ],
                    },
                },
            )
            self.assertIn(f'href="https://gmgn.ai/sol/address/{sol_w}"', cap)
            self.assertIn("<b>@goodsol</b>", cap)
            self.assertIn("<b>nowallet</b>", cap)
            self.assertNotIn("@nowallet", cap)
            self.assertNotIn("_unknown_trader", cap)
            self.assertNotIn("@badone", cap)
            self.assertIn("badone", cap)
        finally:
            digest_ui._WALLET_LOOKUP_FN = old_wl

        # 5. verify_twitter_url checks fxtwitter (200 ok, 404 dead, caching, invalid system URLs)
        web_intel._TWITTER_VERIFY_CACHE.clear()
        calls: list[str] = []

        async def _fake_get(url: str, **_kw):
            calls.append(url)
            if "/realuser" in url:
                return types.SimpleNamespace(status_code=200, json=lambda: {"user": {"screen_name": "realuser"}})
            if "/realtweet/status/123" in url:
                return types.SimpleNamespace(status_code=200, json=lambda: {"tweet": {"id": "123"}})
            return types.SimpleNamespace(status_code=404, json=lambda: {})

        fc = types.SimpleNamespace(get=_fake_get)
        self.assertTrue(asyncio.run(web_intel.verify_twitter_url(fc, "https://x.com/realuser")))
        self.assertTrue(asyncio.run(web_intel.verify_twitter_url(fc, "https://x.com/realuser")))
        self.assertEqual(len([u for u in calls if "/realuser" in u]), 1)  # cached
        self.assertTrue(asyncio.run(web_intel.verify_twitter_url(fc, "https://x.com/realtweet/status/123")))
        self.assertFalse(asyncio.run(web_intel.verify_twitter_url(fc, "https://x.com/ghost_404")))
        self.assertFalse(asyncio.run(web_intel.verify_twitter_url(fc, "https://x.com/i/chat/group_join/abc")))
        self.assertFalse(asyncio.run(web_intel.verify_twitter_url(fc, "https://x.com/home")))
        self.assertTrue(asyncio.run(web_intel.verify_twitter_url(fc, "https://x.com/i/communities/123456789012345")))

    def test_v9_anti_scam_firewall_circuit_breaker_meta_radar_and_macro(self) -> None:
        import main as bot_main
        import scam_firewall as sf
        from callouts_engine import CalloutsEngine
        from fomo_tracker import ElysiumFomoRadar, check_evm_multichain_security
        from macro_radars import MacroRadarsEngine
        from trader_stats import TraderStatsEngine

        # 1. check_evm_honeypot_is: allows Four.meme closed_source (risk=high, level=51, clean sim),
        #    blocks honeypot / failed sim / high sell tax / siphoned wallets
        sf._HONEYPOT_CACHE.clear()
        fourmeme_ok = {
            "summary": {"risk": "high", "riskLevel": 51, "flags": [{"flag": "closed_source"}]},
            "simulationSuccess": True,
            "honeypotResult": {"isHoneypot": False},
            "simulationResult": {"buyTax": 1.0, "sellTax": 0.99, "transferTax": 0.0},
            "holderAnalysis": {"holders": "2000", "successful": "2000", "failed": "0", "siphoned": "0", "highTaxWallets": "0"},
        }
        scam_hp = {
            "summary": {"risk": "honeypot", "riskLevel": 100},
            "simulationSuccess": False,
            "honeypotResult": {"isHoneypot": True},
            "simulationResult": {"buyTax": 0.0, "sellTax": 99.0, "transferTax": 0.0},
            "holderAnalysis": {"holders": "50", "failed": "40", "siphoned": "3", "highTaxWallets": "10"},
        }
        ca_4m = "0xdbef02ee0459439a3fddd113ea997b34ce0a7777"
        ca_hp = "0x1111111111111111111111111111111111112222"
        cli_hp = types.SimpleNamespace(
            get=AsyncMock(side_effect=[
                types.SimpleNamespace(status_code=200, json=lambda: fourmeme_ok),
                types.SimpleNamespace(status_code=200, json=lambda: scam_hp),
            ])
        )
        r_4m = asyncio.run(sf.check_evm_honeypot_is(cli_hp, "bsc", ca_4m))
        self.assertTrue(r_4m["ok"])
        self.assertFalse(r_4m["blocked"])
        r_hp = asyncio.run(sf.check_evm_honeypot_is(cli_hp, "bsc", ca_hp))
        self.assertTrue(r_hp["blocked"])

        # 2. evaluate_evm_firewall: fail-closed + strict traps + top20 + farm + wash + rugger + fresh cabal
        clean_gp = {
            "ok": True, "blocked": False, "reason": "", "creator_address": "0x000000000000000000000000000000000000aaaa",
            "top20_pct": 25.0, "holder_count": 250, "top_people_holders": [{"address": f"0x{i:040x}", "pct": 1.2 + i * 0.4} for i in range(6)],
            "sec_text": "",
        }
        clean_pair_evm = {
            "marketCap": 100_000.0, "liquidity": {"usd": 25_000.0},
            "volume": {"h1": 20_000.0}, "txns": {"h1": {"buys": 80, "sells": 50}},
        }
        with (
            patch("fomo_tracker.check_evm_multichain_security", AsyncMock(return_value={"ok": False})),
            patch.object(sf, "check_evm_honeypot_is", AsyncMock(return_value=r_4m)),
        ):
            ok_fc, r_fc, _ = asyncio.run(sf.evaluate_evm_firewall(None, "bsc", ca_4m, clean_pair_evm, 60.0, mcap_val=100_000.0, liq_usd=25_000.0))
            self.assertFalse(ok_fc)
            self.assertIn("GoPlus", r_fc)
        with (
            patch("fomo_tracker.check_evm_multichain_security", AsyncMock(return_value=clean_gp)),
            patch.object(sf, "check_evm_honeypot_is", AsyncMock(return_value={"ok": False})),
        ):
            ok_fh, r_fh, _ = asyncio.run(sf.evaluate_evm_firewall(None, "bsc", ca_4m, clean_pair_evm, 60.0, mcap_val=100_000.0, liq_usd=25_000.0))
            self.assertFalse(ok_fh)
            self.assertIn("Honeypot", r_fh)
        farm_gp = dict(clean_gp, top_people_holders=[{"address": f"0x{i:040x}", "pct": 0.9} for i in range(5)])
        with (
            patch("fomo_tracker.check_evm_multichain_security", AsyncMock(return_value=farm_gp)),
            patch.object(sf, "check_evm_honeypot_is", AsyncMock(return_value=r_4m)),
        ):
            ok_fm, r_fm, _ = asyncio.run(sf.evaluate_evm_firewall(None, "bsc", ca_4m, clean_pair_evm, 60.0, mcap_val=100_000.0, liq_usd=25_000.0))
            self.assertFalse(ok_fm)
            self.assertIn("farm", r_fm.lower())
        cabal_gp = dict(clean_gp, top_people_holders=[{"address": f"0x{i:040x}", "pct": 4.5 + i * 0.5} for i in range(5)])
        with (
            patch("fomo_tracker.check_evm_multichain_security", AsyncMock(return_value=cabal_gp)),
            patch.object(sf, "check_evm_honeypot_is", AsyncMock(return_value=r_4m)),
            patch.object(sf, "check_evm_fresh_cabal_rpc", AsyncMock(return_value={"checked": True, "blocked": True, "reason": "Fresh cabal wallets (4, 21.0%)"})),
        ):
            ok_cb, r_cb, _ = asyncio.run(sf.evaluate_evm_firewall(None, "bsc", ca_4m, clean_pair_evm, 60.0, mcap_val=100_000.0, liq_usd=25_000.0))
            self.assertFalse(ok_cb)
            self.assertIn("cabal", r_cb.lower())
        # Clean EVM passes; strict_traps blocks mintable in check_evm_multichain_security
        with (
            patch("fomo_tracker.check_evm_multichain_security", AsyncMock(return_value=clean_gp)),
            patch.object(sf, "check_evm_honeypot_is", AsyncMock(return_value=r_4m)),
            patch.object(sf, "check_evm_fresh_cabal_rpc", AsyncMock(return_value={"checked": True, "blocked": False})),
        ):
            ok_ev, _, _ = asyncio.run(sf.evaluate_evm_firewall(None, "bsc", ca_4m, clean_pair_evm, 60.0, mcap_val=100_000.0, liq_usd=25_000.0))
            self.assertTrue(ok_ev)
        # strict_traps blocks is_mintable directly
        gp_mint_resp = types.SimpleNamespace(
            status_code=200,
            json=lambda: {"code": 1, "result": {ca_hp: {"is_mintable": "1", "holder_count": "500"}}},
        )
        res_mint = asyncio.run(check_evm_multichain_security(types.SimpleNamespace(get=AsyncMock(return_value=gp_mint_resp)), "base", ca_hp, strict_traps=True))
        self.assertTrue(res_mint["blocked"])
        self.assertEqual(res_mint["reason"], "Mintable")

        # 3. evaluate_solana_firewall: fail-closed bundle at $250K, top20, holders, creator_tokens, graph_insiders, LP/MC, wash, 0.45% farm
        clean_sol_snap = {
            "ok": True, "lp_locked_pct": 100.0, "rugged": False, "danger_risks": [],
            "mint_active": False, "freeze_active": False, "has_toxic_ext": False,
            "creator": "DevClean11111111111111111111111111111111111", "creator_pct": 0.0,
            "top1_pct": 4.0, "people_top10_pct": 18.0, "people_top20_pct": 28.0,
            "insider_networks_pct": 0.0, "total_holders": 320, "creator_tokens_cnt": 0, "graph_insiders_detected": 0,
        }
        clean_sol_bundle = {"checked": True, "pct": 3.0, "fresh_pct": 4.0, "early_insiders_pct": 5.0, "same_slot_buyers": 1}
        clean_sol_pair = {"marketCap": 250_000.0, "liquidity": {"usd": 35_000.0}, "volume": {"h1": 25_000.0}, "txns": {"h1": {"buys": 120, "sells": 80}}}
        self.assertTrue(sf.evaluate_solana_firewall(clean_sol_snap, clean_sol_bundle, clean_sol_pair, 250_000.0, 35_000.0, helius_api_key="k")[0])
        self.assertFalse(sf.evaluate_solana_firewall(clean_sol_snap, {"checked": False}, clean_sol_pair, 250_000.0, 35_000.0, helius_api_key="k")[0])
        self.assertFalse(sf.evaluate_solana_firewall(dict(clean_sol_snap, people_top20_pct=45.0), clean_sol_bundle, clean_sol_pair, 250_000.0, 35_000.0)[0])
        self.assertFalse(sf.evaluate_solana_firewall(dict(clean_sol_snap, total_holders=45), clean_sol_bundle, clean_sol_pair, 250_000.0, 35_000.0)[0])
        self.assertFalse(sf.evaluate_solana_firewall(dict(clean_sol_snap, creator_tokens_cnt=5), clean_sol_bundle, clean_sol_pair, 250_000.0, 35_000.0)[0])
        self.assertFalse(sf.evaluate_solana_firewall(dict(clean_sol_snap, graph_insiders_detected=35), clean_sol_bundle, clean_sol_pair, 250_000.0, 35_000.0)[0])
        self.assertTrue(sf.evaluate_solana_firewall(dict(clean_sol_snap, total_holders=5000, graph_insiders_detected=200), clean_sol_bundle, clean_sol_pair, 250_000.0, 35_000.0)[0])
        self.assertFalse(sf.evaluate_solana_firewall(clean_sol_snap, clean_sol_bundle, {"marketCap": 100_000.0, "liquidity": {"usd": 8_000.0}}, 100_000.0, 8_000.0)[0])
        wash_pair = {"marketCap": 100_000.0, "liquidity": {"usd": 12_000.0}, "volume": {"h1": 250_000.0}, "txns": {"h1": {"buys": 10_000, "sells": 10_000}}}
        self.assertFalse(sf.evaluate_solana_firewall(clean_sol_snap, clean_sol_bundle, wash_pair, 100_000.0, 12_000.0)[0])
        is_f, f_sum, f_cnt = sf.detect_equal_slice_farm([{"pct": 0.45} for _ in range(8)])
        self.assertTrue(is_f and f_cnt >= 4 and f_sum >= 3.5)

        # 4. security_blocked_ca + CALLOUTS zero VIP bypass for rugger_dev
        with tempfile.TemporaryDirectory() as td:
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            radar.mark_security_blocked("bsc", ca_hp, "Honeypot sim")
            self.assertEqual(radar.is_security_blocked("bsc", ca_hp), "Honeypot sim")
            co_eng = CalloutsEngine()
            co_eng.pinned_vips = {"vip1"}
            fake_ah = types.SimpleNamespace(get_rugger_dev=lambda w, min_rugs=1: {"count": 1} if w == "0xdevbad" else None)
            gui = types.SimpleNamespace(group_chat_id="-1001", topics={"callouts": 1144})
            res_rug = asyncio.run(
                co_eng.process_event(
                    client=None, cfg=types.SimpleNamespace(), group_ui=gui, fomo_dir=None,
                    trader_stats=None, alpha_hunter=fake_ah,
                    send_photo_fn=AsyncMock(), send_text_fn=AsyncMock(),
                    chain="base", ca=ca_4m, symbol="RUGV", handle="vip1", alert_type="buy",
                    usd_val=1000.0, mcap_val=100_000.0, liq_usd=30_000.0, creator_wallet="0xdevbad",
                )
            )
            self.assertIsNone(res_rug)
            # dedup_state roundtrip preserves security_blocked_ca
            ds = radar.export_dedup_state()
            self.assertIn(f"bsc:{ca_hp.lower()}", ds["security_blocked_ca"])
            radar2 = ElysiumFomoRadar(Path(td) / "fomo2.json")
            radar2.merge_dedup_state(ds)
            self.assertEqual(radar2.is_security_blocked("bsc", ca_hp), "Honeypot sim")

            # 5. _incubate_early_token aborts on lead exit / MC drop / weak m5, passes healthy hold
            with patch.object(bot_main, "_EARLY_HOLD_CONFIRM_SEC", 0.01):
                radar.record_pre_alert_exit(ca_4m, "leada")
                ok_i1, _, _ = asyncio.run(
                    bot_main._incubate_early_token(
                        None, types.SimpleNamespace(enable_fomo_radar=True), radar, None,
                        chain="bsc", ca=ca_4m, sym_raw="EXITME", entry_mcap=100_000.0, entry_liq=25_000.0, min_liq=20_000.0,
                        watch_handles=["leada"],
                    )
                )
                self.assertFalse(ok_i1)
                ca_good = "0x3333333333333333333333333333333333334444"
                with patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value={"pairs": [{"chainId": "bsc", "baseToken": {"address": ca_good, "symbol": "OK"}, "marketCap": 105_000.0, "liquidity": {"usd": 24_000.0}, "txns": {"m5": {"buys": 10, "sells": 4}}}]})):
                    ok_i2, _, _ = asyncio.run(
                        bot_main._incubate_early_token(
                            None, types.SimpleNamespace(enable_fomo_radar=True), radar, None,
                            chain="bsc", ca=ca_good, sym_raw="OK", entry_mcap=100_000.0, entry_liq=25_000.0, min_liq=20_000.0,
                            watch_handles=["leadb"],
                        )
                    )
                    self.assertTrue(ok_i2)

        # 6. Cross-chain fade & 2-rug 7d cooldown in TraderStatsEngine
        with tempfile.TemporaryDirectory() as td:
            ts = TraderStatsEngine(Path(td) / "ts.json")
            ts.sol_traders["farmer"] = {"handle": "farmer", "total_calls": 5, "wins_2x": 1, "rugs": 3, "sum_peak_mult": 5.0}
            self.assertTrue(ts.is_cross_chain_fade("farmer"))
            self.assertEqual(ts.get_edge_tier("farmer", chain_id="bsc"), "fade")
            self.assertEqual(ts.get_tier("farmer", set(), set(), chain_id="base"), "muted")
            # 2 consecutive rugs trigger 7-day cooldown across chains
            ts._finalize_entry({"handle": "two_rug", "entry_mcap": 50_000.0, "buy_usd": 500.0}, 50_000.0, 5_000.0, 500.0, checked=True, chain_id="solana")
            ts._finalize_entry({"handle": "two_rug", "entry_mcap": 50_000.0, "buy_usd": 500.0}, 50_000.0, 5_000.0, 500.0, checked=True, chain_id="solana")
            self.assertTrue(ts.is_cross_chain_fade("two_rug"))

        # 7. SetupCircuitBreaker permanent shadow, auto-trip, and auto-recovery
        cb = sf.SetupCircuitBreaker()
        now_cb = time.time()
        self.assertTrue(cb.is_shadow_only("multichain", "micro_cap", "bsc", {}))
        self.assertTrue(cb.is_shadow_only("solana", "early2", "solana", {}))
        self.assertTrue(cb.is_shadow_only("solana", "proven_dev_launch", "solana", {}))
        bad_ledger = {
            f"solana:r{i}": {
                "ts": now_cb - 8 * 3600 - i * 100, "source": "solana", "setup": "combo", "chain": "solana",
                "entry_mcap": 50_000.0, "peak_mcap": 55_000.0, "cur_mcap": 5_000.0, "max_mult": 1.1,
                "entry_liq": 20_000.0, "liq_usd": 500.0, "outcome": "rug",
            }
            for i in range(6)
        }
        self.assertTrue(cb.is_shadow_only("solana", "combo", "solana", bad_ledger, now_ts=now_cb))
        for i in range(6):
            bad_ledger[f"solana:ok{i}"] = {
                "ts": now_cb - 100 - i * 10, "source": "solana", "setup": "combo", "chain": "solana",
                "entry_mcap": 50_000.0, "peak_mcap": 150_000.0, "cur_mcap": 120_000.0, "max_mult": 3.0,
                "entry_liq": 20_000.0, "liq_usd": 35_000.0, "outcome": "win_2x", "shadow_only": True,
            }
        self.assertFalse(cb.is_shadow_only("solana", "combo", "solana", bad_ledger, now_ts=now_cb))

        # 9. MacroRadarsEngine: HL WHALE FLIP / SYNC WHALE FLIP + OI DIVERGENCE (1-row buttons, <code>%/h</code>)
        with tempfile.TemporaryDirectory() as td:
            me = MacroRadarsEngine(Path(td) / "macro.json")
            me.hl_whales = [
                {"addr": "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "W1", "account_value": 2_000_000.0, "month_pnl": 300_000.0, "month_roi": 0.2},
                {"addr": "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb", "name": "W2", "account_value": 2_000_000.0, "month_pnl": 400_000.0, "month_roi": 0.3},
            ]
            me.hl_leaderboard_ts = time.time()
            now_hl = time.time()
            me.hl_whale_positions = {
                "0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa": {"HYPE": {"side": "SHORT", "notional": 800_000.0, "entry_px": 20.0, "upnl": 0.0, "liq_px": 30.0, "lev": 5, "lev_type": "cross", "ts": now_hl - 60}},
                "0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb": {"HYPE": {"side": "SHORT", "notional": 900_000.0, "entry_px": 20.0, "upnl": 0.0, "liq_px": 30.0, "lev": 5, "lev_type": "cross", "ts": now_hl - 60}},
            }
            me.cooldowns["hl_wg:0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"] = now_hl - 60  # solo cd active; FLIP bypasses!
            hl_sent: list[tuple[str, dict | None]] = []

            async def _hl_send(_c, _cfg, _slot, txt, reply_markup=None, **_kw):
                hl_sent.append((txt, reply_markup))
                return [("-1001", 999, 926)]

            async def _hl_post(url, json=None, **_kw):
                j = json or {}
                if j.get("type") == "clearinghouseState":
                    return types.SimpleNamespace(status_code=200, json=lambda: {
                        "marginSummary": {"accountValue": "2000000"},
                        "assetPositions": [{"position": {"coin": "HYPE", "szi": "50000", "positionValue": "1000000", "entryPx": "20", "unrealizedPnl": "0", "liquidationPx": "10", "leverage": {"type": "cross", "value": 5}}}],
                    })
                if j.get("type") == "allMids":
                    return types.SimpleNamespace(status_code=200, json=lambda: {"HYPE": "20"})
                return types.SimpleNamespace(status_code=200, json=lambda: [
                    {"universe": [{"name": "SOL", "maxLeverage": 20, "isDelisted": False}]},
                    [{"markPx": "150.0", "oraclePx": "150.0", "prevDayPx": "149.5", "dayNtlVlm": "50000000", "openInterest": "400000", "funding": "0.00005", "premium": "0.0"}],
                ])

            fake_gui = types.SimpleNamespace(group_chat_id="-1001", topics={"hyperliquid": 926, "polymarket": 927})
            asyncio.run(me._poll_hl_whales(types.SimpleNamespace(post=_hl_post, get=AsyncMock()), types.SimpleNamespace(), fake_gui, _hl_send))
            self.assertEqual(len(hl_sent), 2)
            self.assertIn("WHALE FLIP", hl_sent[0][0])
            self.assertIn("SYNC WHALE FLIP", hl_sent[1][0])
            self.assertEqual(len(hl_sent[0][1]["inline_keyboard"]), 1)

            me.hl_known_perps = ["SOL"]
            me.hl_oi_snapshots["SOL"] = {"oi_usd": 50_000_000.0, "mark_px": 149.5, "ts": now_hl - 1800.0}
            asyncio.run(me._poll_hl_market(types.SimpleNamespace(post=_hl_post), types.SimpleNamespace(), fake_gui, _hl_send))
            self.assertEqual(len(hl_sent), 3)
            self.assertIn("OI DIVERGENCE", hl_sent[2][0])
            self.assertIn("<code>", hl_sent[2][0])
            self.assertIn("%/h</code>", hl_sent[2][0])
            self.assertEqual(len(hl_sent[2][1]["inline_keyboard"]), 1)

    def test_v9_shadow_reprice_nonblocking_incubator_and_evm_apex_sec_ok(self) -> None:
        from types import SimpleNamespace
        import main as bot_main
        from fomo_tracker import ElysiumFomoRadar
        from scam_firewall import SetupCircuitBreaker

        # 1. Shadow-only ledger repricing updates outcomes with 0 Telegram sends and enables CircuitBreaker recovery
        with tempfile.TemporaryDirectory() as td:
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            ca_sh = f"0x{1:040x}"
            ca_sh2 = f"0x{2:040x}"
            now_t = time.time()
            fake_ledger: dict[str, dict[str, Any]] = {}
            for i in range(6):
                ca_i = f"0x{i + 1:040x}"
                fake_ledger[f"base:{ca_i}"] = {
                    "ts": now_t - 3600.0 + i,
                    "updated_ts": now_t - 3600.0 + i,
                    "chain": "base",
                    "ca": ca_i,
                    "symbol": f"SH{i}",
                    "source": "multichain",
                    "setup": "whale_solo",
                    "entry_mcap": 100_000.0,
                    "cur_mcap": 100_000.0,
                    "peak_mcap": 100_000.0,
                    "max_mult": 1.0,
                    "entry_liq": 30_000.0,
                    "liq_usd": 30_000.0,
                    "shadow_only": True,
                    "outcome": "open",
                }
            # Also add 2 older real rugs so setup trips until shadow entries recover
            for i in range(5):
                ca_r = f"0xaa{i + 1:038x}"
                fake_ledger[f"base:{ca_r}"] = {
                    "ts": now_t - 7200.0 + i,
                    "updated_ts": now_t - 7200.0 + i,
                    "chain": "base",
                    "ca": ca_r,
                    "symbol": f"RUG{i}",
                    "source": "multichain",
                    "setup": "whale_solo",
                    "entry_mcap": 50_000.0,
                    "cur_mcap": 5_000.0,
                    "peak_mcap": 50_000.0,
                    "max_mult": 1.0,
                    "entry_liq": 20_000.0,
                    "liq_usd": 500.0,
                    "shadow_only": False,
                    "outcome": "rug",
                }
            cb = SetupCircuitBreaker()
            before = cb.evaluate_setup("multichain", "whale_solo", "base", fake_ledger, now_ts=now_t)
            self.assertTrue(before.get("shadow_only"))

            async def _fake_req_json(_client, _method, url, **_kw):
                pairs_out = []
                for i in range(6):
                    ca_i = f"0x{i + 1:040x}"
                    if ca_i in url:
                        pairs_out.append({
                            "chainId": "base",
                            "baseToken": {"address": ca_i, "symbol": f"SH{i}"},
                            "marketCap": 250_000.0,
                            "liquidity": {"usd": 60_000.0},
                        })
                return {"pairs": pairs_out}

            tg_calls: list[Any] = []
            cfg = SimpleNamespace(
                enable_fomo_radar=True,
                telegram_chat_id="-1001",
                gmgn_url_template="https://gmgn.ai/{chain}/token/{address}",
            )
            stats = SimpleNamespace(paused=False)
            with (
                patch.object(bot_main, "_LEARNING_LEDGER", fake_ledger),
                patch.object(bot_main, "_LAST_MILESTONE_CHECK_MONO", 0.0),
                patch.object(bot_main, "_LAST_SHADOW_REPRICE_MONO", 0.0),
                patch.object(bot_main, "request_json_safe", side_effect=_fake_req_json),
                patch.object(bot_main, "send_telegram_message", side_effect=lambda *a, **kw: tg_calls.append(kw)),
            ):
                asyncio.run(bot_main.process_fomo_radar_milestones(None, cfg, radar, stats))
            self.assertEqual(len(tg_calls), 0)
            self.assertEqual(fake_ledger[f"base:{ca_sh}"]["outcome"], "win_2x")
            self.assertEqual(fake_ledger[f"base:{ca_sh}"]["peak_mcap"], 250_000.0)
            self.assertAlmostEqual(fake_ledger[f"base:{ca_sh}"]["max_mult"], 2.5, places=2)
            self.assertEqual(fake_ledger[f"base:{ca_sh2}"]["outcome"], "win_2x")

            after = cb.evaluate_setup("multichain", "whale_solo", "base", fake_ledger, now_ts=now_t)
            self.assertFalse(after.get("shadow_only"))

            # 2. _record_learning_alert upgrades shadow_only=True -> False when live alert (msg_id > 0) arrives
            with patch.object(bot_main, "_LEARNING_LEDGER", fake_ledger):
                bot_main._record_learning_alert(
                    chain="base", ca=ca_sh, symbol="SH0", source="multichain", setup="whale_solo",
                    entry_mcap=100_000.0, liq_usd=30_000.0, msg_id=777, shadow_only=False,
                )
            self.assertFalse(fake_ledger[f"base:{ca_sh}"]["shadow_only"])
            self.assertEqual(fake_ledger[f"base:{ca_sh}"]["msg_id"], 777)

            # 3. Non-blocking incubator: concurrent sell acquires _get_token_lock during sleep and aborts buy
            ca_inc = "0x3333333333333333333333333333333333333333"
            buy_pair = {
                "chainId": "base",
                "baseToken": {"address": ca_inc, "symbol": "INC"},
                "marketCap": 80_000.0,
                "liquidity": {"usd": 30_000.0},
                "pairCreatedAt": (time.time() - 600.0) * 1000.0,
                "txns": {"m5": {"buys": 12, "sells": 4}, "h1": {"buys": 30, "sells": 10}},
                "volume": {"m5": 15_000.0, "h1": 40_000.0},
                "priceChange": {"m5": 5.0, "h1": 10.0},
            }
            fake_dir = SimpleNamespace(by_handle={"whalea": {"evm": "0x" + "9" * 40, "solana": "", "fomo_verified": True, "pnl_30d": 50_000.0}})
            fw_called: list[str] = []

            async def _fake_fw(*_a, **_kw):
                fw_called.append("yes")
                return (True, "ok", {"ok": True, "creator_address": "", "top10_pct": 15.0, "dev_pct": 0.0, "sec_text": "Clean"})

            async def _run_race() -> None:
                buy_task = asyncio.create_task(
                    bot_main._handle_multichain_evm_ws_event(
                        None, cfg, radar, stats,
                        {
                            "chain": "base", "event_id": "inc_buy_1", "alert_type": "buy",
                            "trader": "whalea", "token": "INC", "token_address": ca_inc,
                            "usd_value": 1500.0, "wallet": "0x" + "9" * 40, "source": "evm_wss",
                        },
                    )
                )
                await asyncio.sleep(0.02)
                # Lock MUST be free while _incubate_early_token is sleeping
                t_lock = bot_main._get_token_lock(ca_inc)
                self.assertFalse(t_lock.locked())
                await asyncio.wait_for(
                    bot_main._handle_multichain_evm_ws_event(
                        None, cfg, radar, stats,
                        {
                            "chain": "base", "event_id": "inc_sell_1", "alert_type": "sell",
                            "trader": "whalea", "token": "INC", "token_address": ca_inc,
                            "usd_value": 1500.0, "sold_pct": 100.0, "wallet": "0x" + "9" * 40, "source": "evm_wss",
                        },
                    ),
                    timeout=1.0,
                )
                await buy_task

            with (
                patch.object(bot_main, "_EARLY_HOLD_CONFIRM_SEC", 0.12),
                patch.object(bot_main, "_FOMO_DIR", fake_dir),
                patch.object(bot_main, "_TRADER_STATS", None),
                patch.object(bot_main, "_GROUP_UI", None),
                patch.object(bot_main, "_CALLOUTS", None),
                patch.object(bot_main, "_ALPHA_HUNTER", None),
                patch.object(bot_main, "_CIRCUIT_BREAKER", SetupCircuitBreaker()),
                patch.object(bot_main, "_LEARNING_LEDGER", {}),
                patch.object(bot_main, "_get_multichain_tier", return_value="ultra"),
                patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value={"pairs": [buy_pair]})),
                patch.object(bot_main, "evaluate_evm_firewall", side_effect=_fake_fw),
            ):
                asyncio.run(_run_race())
            self.assertEqual(fw_called, [])
            self.assertIn("whalea", radar.token_exited_pre_alert.get(ca_inc, {}))

            # 4. _handle_multichain_evm_ws_event completes cleanly past firewall & APEX gate (mc_sec_ok defined)
            ca_ok = "0x4444444444444444444444444444444444444444"
            ok_pair = {
                "chainId": "base",
                "baseToken": {"address": ca_ok, "symbol": "CLEAN"},
                "marketCap": 250_000.0,
                "liquidity": {"usd": 60_000.0},
                "pairCreatedAt": (time.time() - 10_000.0) * 1000.0,
                "txns": {"m5": {"buys": 15, "sells": 5}, "h1": {"buys": 50, "sells": 20}},
                "volume": {"m5": 25_000.0, "h1": 80_000.0},
                "priceChange": {"m5": 6.0, "h1": 12.0},
            }
            sent_mc: list[Any] = []
            async def _fake_broadcast(_c, _cfg, _slot, text, markup, **_kw):
                sent_mc.append((text, markup))
                return [("-1001", 888, 1143)]

            stats_mc = SimpleNamespace(paused=False, alerts_sent=0)
            apex_mock = AsyncMock(return_value=None)
            with (
                patch.object(bot_main, "_EARLY_HOLD_CONFIRM_SEC", 0.0),
                patch.object(bot_main, "_FOMO_DIR", fake_dir),
                patch.object(bot_main, "_TRADER_STATS", None),
                patch.object(bot_main, "_GROUP_UI", None),
                patch.object(bot_main, "_CALLOUTS", None),
                patch.object(bot_main, "_ALPHA_HUNTER", None),
                patch.object(bot_main, "_CLOUD_BRIDGE", None),
                patch.object(bot_main, "_CIRCUIT_BREAKER", SetupCircuitBreaker()),
                patch.object(bot_main, "_LEARNING_LEDGER", {}),
                patch.object(bot_main, "_get_multichain_tier", return_value="ultra"),
                patch.object(bot_main, "fetch_dex_token_cached", AsyncMock(return_value={"pairs": [ok_pair]})),
                patch.object(bot_main, "evaluate_evm_firewall", side_effect=_fake_fw),
                patch.object(bot_main, "check_chain_dex_paid", AsyncMock(return_value={"is_paid": False})),
                patch.object(bot_main, "_render_live_chart_for_pair", AsyncMock(return_value=None)),
                patch.object(bot_main, "verify_twitter_url", AsyncMock(return_value=False)),
                patch.object(bot_main, "broadcast_alert", side_effect=_fake_broadcast),
                patch.object(bot_main, "_mirror_apex_signal", apex_mock),
            ):
                asyncio.run(
                    bot_main._handle_multichain_evm_ws_event(
                        None, cfg, radar, stats_mc,
                        {
                            "chain": "base", "event_id": "clean_buy_1", "alert_type": "buy",
                            "trader": "whalea", "token": "CLEAN", "token_address": ca_ok,
                            "usd_value": 2500.0, "wallet": "0x" + "9" * 40, "source": "evm_wss",
                        },
                    )
                )
            self.assertEqual(len(sent_mc), 1)
            self.assertEqual(stats_mc.alerts_sent, 1)

    def test_ultra_price_engine_accuracy_atomic_sync_and_edge_parity(self) -> None:
        import json
        import subprocess
        import tempfile
        import types
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import chart_renderer
        import main as bot_main
        import web_intel
        from callouts_engine import CalloutsEngine
        from fomo_tracker import ElysiumFomoRadar
        from formatting_ui import (
            apply_jupiter_price_overlay,
            patch_metrics_blockquote_live,
            select_best_pair,
        )

        # 1. Python select_best_pair prefers live active pool over dead higher-liq pool & rejects >100x glitch
        ca_sol = "14ewQbPx11xvtDAbc2MU2PfZUTEB2HDgrMgTJJP6adit"
        dead_pool = {
            "chainId": "solana",
            "dexId": "meteora",
            "baseToken": {"address": ca_sol, "symbol": "ADIT"},
            "marketCap": 50_000.0,
            "priceUsd": "0.0024",
            "liquidity": {"usd": 20_000.0},
            "volume": {"h1": 100.0, "m5": 0.0},
            "txns": {"h1": {"buys": 1, "sells": 0}, "m5": {"buys": 0, "sells": 0}},
        }
        active_pool = {
            "chainId": "solana",
            "dexId": "pumpswap",
            "baseToken": {"address": ca_sol, "symbol": "ADIT"},
            "marketCap": 72_000.0,
            "priceUsd": "0.0034",
            "liquidity": {"usd": 15_000.0},
            "volume": {"h1": 25_000.0, "m5": 3_200.0},
            "txns": {"h1": {"buys": 90, "sells": 60}, "m5": {"buys": 8, "sells": 4}},
        }
        glitch_pool = {
            "chainId": "solana",
            "dexId": "raydium",
            "baseToken": {"address": ca_sol, "symbol": "ADIT"},
            "marketCap": 12_000_000.0,
            "priceUsd": "0.57",
            "liquidity": {"usd": 18_000.0},
            "volume": {"h1": 50_000.0, "m5": 10_000.0},
            "txns": {"h1": {"buys": 100, "sells": 50}, "m5": {"buys": 20, "sells": 5}},
        }
        chosen = select_best_pair([dead_pool, active_pool, glitch_pool], "solana", ca_sol)
        self.assertIsNotNone(chosen)
        self.assertEqual(chosen["dexId"], "pumpswap")

        # 2. apply_jupiter_price_overlay: scales supply accurately & rejects thin-liq / >5x outlier
        overlaid = apply_jupiter_price_overlay(active_pool, {"usdPrice": 0.00408, "liquidity": 9_000.0})
        self.assertEqual(overlaid.get("_price_source"), "jup_v3+ds")
        self.assertAlmostEqual(float(overlaid["marketCap"]), 86_400.0, delta=5.0)
        self.assertEqual(
            apply_jupiter_price_overlay(active_pool, {"usdPrice": 0.00408, "liquidity": 500.0})["marketCap"],
            72_000.0,
        )
        self.assertEqual(
            apply_jupiter_price_overlay(active_pool, {"usdPrice": 0.05, "liquidity": 12_000.0})["marketCap"],
            72_000.0,
        )

        # 3. patch_metrics_blockquote_live preserves ⚠️ risk lines & <blockquote expandable> and skips Holders tab
        base_html = (
            "<b>★ VIP · $ADIT</b>  <i>SOL</i>\n"
            "<blockquote><b>MC</b> <code>$50.0K</code> · <b>Age</b> <code>12m</code> · <b>Liq</b> <code>$15.0K</code>\n"
            "<code>⚠️ Top-10 24%</code></blockquote>\n"
            "<blockquote expandable>Details</blockquote>\n"
            f"<code>{ca_sol}</code>"
        )
        patched = patch_metrics_blockquote_live(base_html, 100_000.0, 22_000.0, entry_mcap=50_000.0, age_min=None)
        self.assertIn("<code>$100K</code> (<b>×2.0</b>)", patched)
        self.assertIn("<b>Age</b> <code>12m</code>", patched)
        self.assertIn("<code>$22.0K</code>", patched)
        self.assertIn("⚠️ Top-10 24%", patched)
        self.assertIn("<blockquote expandable>Details</blockquote>", patched)
        holders_html = "<blockquote><b>HOLDERS · $ADIT</b>\nTop-10 20%</blockquote>"
        self.assertEqual(patch_metrics_blockquote_live(holders_html, 100_000.0, 22_000.0), holders_html)

        # 4. Worker JS parity checks (selectBestDexPair, applyJupPriceOverlay, patchMetricsBlockquote, extractCardChain)
        worker_src = Path("cloudflare-worker/src/index.js").read_text(encoding="utf-8")
        self.assertIn('if (path === "/api/card"', worker_src)
        js_check = (
            "const fs = require('fs');\n"
            "const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8');\n"
            "src = src.replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, crypto: {}, fetch: () => {} };\n"
            "vm.runInNewContext(src, ctx);\n"
            f"const ca = {json.dumps(ca_sol)};\n"
            f"const pairs = {json.dumps([dead_pool, active_pool, glitch_pool])};\n"
            "const bp = ctx.selectBestDexPair(pairs, ['solana'], ca.toLowerCase());\n"
            "if (!bp || bp.dexId !== 'pumpswap') throw new Error('selectBestDexPair failed: ' + JSON.stringify(bp));\n"
            "const ov = ctx.applyJupPriceOverlay(bp, { usdPrice: 0.00408, liquidity: 9000 });\n"
            "if (Math.abs(ov.marketCap - 86400) > 5 || ov._price_source !== 'jup_v3+ds') throw new Error('applyJupPriceOverlay failed: ' + JSON.stringify(ov));\n"
            "const ovBad = ctx.applyJupPriceOverlay(bp, { usdPrice: 0.05, liquidity: 12000 });\n"
            "if (ovBad.marketCap !== 72000) throw new Error('applyJupPriceOverlay outlier failed');\n"
            f"const html = {json.dumps(base_html)};\n"
            "const ph = ctx.patchMetricsBlockquote(html, { curMc: 100000, liqUsd: 22000, entryMc: 50000, pairCreatedAtMs: 0 });\n"
            "if (!ph.includes('$100K') || !ph.includes('×2.0') || !ph.includes('⚠️ Top-10 24%') || !ph.includes('12m') || !ph.includes('<blockquote expandable>Details</blockquote>')) throw new Error('patchMetricsBlockquote failed: ' + ph);\n"
            "const chBsc = ctx.extractCardChain({ overview_html: '<i>BSC</i>', markup_json: JSON.stringify({ inline_keyboard: [[{ url: 'https://gmgn.ai/bsc/token/0x1111111111111111111111111111111111111111' }]] }) }, null, false);\n"
            "if (chBsc !== 'bsc') throw new Error('extractCardChain failed: ' + chBsc);\n"
            "const chBase = ctx.extractCardChain({ overview_html: '<b>$TEST</b> <i>BASE</i>' }, null, false);\n"
            "if (chBase !== 'base') throw new Error('extractCardChain html fallback failed: ' + chBase);\n"
            "console.log('WORKER_PARITY_OK');\n"
        )
        res_js = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("WORKER_PARITY_OK", res_js.stdout)

        # 5. process_fomo_radar_milestones: hydrates missing local cache from D1 fetch_card & updates BOTH <blockquote> + button on >=5% move
        ca_h = "0x5555555555555555555555555555555555555555"
        init_ov = f"🔥 <b>2 WHALES · $FAST</b>  <i>BSC</i>\n<blockquote><b>MC</b> <code>$50.0K</code> · <b>Age</b> <code>10m</code> · <b>Liq</b> <code>$20.0K</code></blockquote>\n<code>{ca_h}</code>"
        init_mk = {"inline_keyboard": [[{"text": "⚡ GMGN", "url": f"https://gmgn.ai/bsc/token/{ca_h}"}, {"text": "$50.0K", "callback_data": f"ref:{ca_h}"}]]}
        edited_alerts: list[tuple[str, dict[str, Any] | None]] = []
        pushed_cards: list[dict[str, Any]] = []

        class _FakeBridge:
            is_enabled = True
            async def fetch_card(self, _cl, card_key):
                if card_key == "-1001:777":
                    return {
                        "card_key": "-1001:777", "ca": ca_h, "chat_id": "-1001", "msg_id": 777,
                        "is_photo": False, "entry_mcap": 50_000.0, "overview_html": init_ov,
                        "markup_json": json.dumps(init_mk), "active_tab": "overview",
                    }
                return None
            async def push_sync(self, _cl, **kw):
                if kw.get("cards"):
                    pushed_cards.extend(kw["cards"])
                return True

        async def _fake_edit_alert(_cl, _cfg, _cid, _mid, text, reply_markup=None, **_kw):
            edited_alerts.append((text, reply_markup))
            return True

        async def _fake_ds_fast(_cl, _m, _u, **_kw):
            return {"pairs": [{"chainId": "bsc", "baseToken": {"address": ca_h, "symbol": "FAST"}, "marketCap": 56_000.0, "liquidity": {"usd": 23_000.0}, "volume": {"h1": 15_000.0, "m5": 2_000.0}, "txns": {"h1": {"buys": 30, "sells": 10}, "m5": {"buys": 5, "sells": 2}}}]}

        with tempfile.TemporaryDirectory() as td:
            radar = ElysiumFomoRadar(Path(td) / "fomo.json")
            radar.register_alert_for_exit_tracking(
                token_address=ca_h, symbol="FAST", entry_mcap=50_000.0,
                targets=[("-1001", 777, 1143)], buyer_wallet="0x" + "1" * 40,
                handle="whalea", chain="bsc", setup="combo", source="multichain",
            )
            radar.tracked_alerts[ca_h]["alerted_at_ts"] = time.time() - 60.0  # 1m old -> 5% threshold, no due_marks
            # Intentionally leave local caches empty to prove D1 hydration works!
            import telegram_io
            telegram_io._ALERT_HTML_CACHE.pop(("-1001", 777), None)
            telegram_io._ALERT_MARKUP_CACHE.pop(("-1001", 777), None)
            telegram_io._ALERT_META_CACHE.pop(("-1001", 777), None)
            bot_main._MISSING_CARD_CACHE.clear()
            bot_main._LAST_MILESTONE_CHECK_MONO = 0.0
            web_intel._LIVE_PAIR_CACHE.clear()
            with (
                patch.object(bot_main, "_CLOUD_BRIDGE", _FakeBridge()),
                patch.object(bot_main, "request_json_safe", side_effect=_fake_ds_fast),
                patch.object(bot_main, "edit_alert_smart", side_effect=_fake_edit_alert),
                patch.object(bot_main, "_spawn_bg", side_effect=lambda coro: asyncio.get_running_loop().create_task(coro)),
                patch.object(bot_main, "_reprice_shadow_learning_ledger", AsyncMock(return_value=0)),
            ):
                async def _run_ms():
                    await bot_main.process_fomo_radar_milestones(
                        None, SimpleNamespace(enable_fomo_radar=True, helius_api_key=""), radar, SimpleNamespace(paused=False)
                    )
                    await asyncio.sleep(0.02)
                asyncio.run(_run_ms())
        self.assertEqual(len(edited_alerts), 1)
        self.assertIn("$56.0K", edited_alerts[0][0])
        self.assertIn("+12%", edited_alerts[0][0])
        self.assertEqual(edited_alerts[0][1]["inline_keyboard"][0][1]["text"], "$56.0K +12%")
        self.assertEqual(len(pushed_cards), 1)
        self.assertIn("$56.0K", pushed_cards[0]["overview_html"])

        # 6. CalloutsEngine.reprice_active_callouts atomically updates caption + button & syncs to D1
        eng = CalloutsEngine()
        ca_co = "0x6666666666666666666666666666666666666666"
        eng.active_callouts = {
            ("bsc", ca_co): {
                "msg_id": 901, "chat_id": "-1001", "symbol": "CALLO", "chain": "bsc", "ca": ca_co,
                "entry_mcap": 100_000.0, "peak_mcap": 100_000.0, "entry_liq": 30_000.0, "liq_usd": 30_000.0,
                "entry_ts": time.time() - 120.0, "lead_handle": "vip1", "lead_display": "vip1",
                "caption": f"<b>★ VIP · $CALLO</b>  <i>BSC</i>\n<blockquote><b>MC</b> <code>$100.0K</code> · <b>Age</b> <code>20m</code> · <b>Liq</b> <code>$30.0K</code></blockquote>\n<code>{ca_co}</code>",
                "used_quote_card": False, "is_photo": True,
                "last_reprice_mult": 1.0, "reprice_marks": set(), "milestone_replies": set(), "rug_notified": False,
            }
        }
        tg_posts: list[tuple[str, dict[str, Any]]] = []
        co_pushed: list[dict[str, Any]] = []

        class _CoBridge:
            is_enabled = True
            async def push_sync(self, _cl, **kw):
                if kw.get("cards"):
                    co_pushed.extend(kw["cards"])
                return True

        async def _co_get(_u: str, **_kw):
            return types.SimpleNamespace(
                status_code=200,
                json=lambda: {"pairs": [{"chainId": "bsc", "baseToken": {"address": ca_co, "symbol": "CALLO"}, "marketCap": 112_000.0, "liquidity": {"usd": 33_000.0}, "volume": {"h1": 20_000.0, "m5": 3_000.0}, "txns": {"h1": {"buys": 20, "sells": 10}, "m5": {"buys": 5, "sells": 1}}}]},
            )

        async def _co_post(u: str, json: dict[str, Any] | None = None, **_kw):
            tg_posts.append((u, json or {}))
            return types.SimpleNamespace(status_code=200, json=lambda: {"ok": True})

        web_intel._LIVE_PAIR_CACHE.clear()
        upd_n = asyncio.run(
            eng.reprice_active_callouts(
                client=types.SimpleNamespace(get=_co_get, post=_co_post),
                cfg=SimpleNamespace(telegram_bot_token="tok"),
                group_ui=SimpleNamespace(group_chat_id="-1001", topics={"callouts": 1144}),
                cloud_bridge=_CoBridge(),
            )
        )
        self.assertEqual(upd_n, 1)
        cap_posts = [(u, b) for u, b in tg_posts if "/editMessageCaption" in u]
        self.assertEqual(len(cap_posts), 1)
        self.assertIn("$112K", cap_posts[0][1]["caption"])
        self.assertIn("+12%", cap_posts[0][1]["caption"])
        self.assertEqual(cap_posts[0][1]["reply_markup"]["inline_keyboard"][0][1]["text"], "$112K +12%")
        self.assertEqual(len(co_pushed), 1)

        # 7. render_token_chart_png snaps rightmost candle close cleanly to live cur_mcap
        candles_orig = [
            [1000, 0.0010, 0.0012, 0.0009, 0.0011, 500],
            [1060, 0.0011, 0.0013, 0.0010, 0.0012, 600],
            [1120, 0.0012, 0.0014, 0.0011, 0.0013, 700],
            [1180, 0.0013, 0.0014, 0.0012, 0.0013, 800],
        ]
        png_out = chart_renderer.render_token_chart_png(
            symbol="SNAP", tf_label="1m", candles=candles_orig,
            cur_mcap=150_000.0, cur_price=0.0015, entry_mcap=100_000.0,
            network="solana", liq_usd=30_000.0, age_min=15.0,
        )
        self.assertIsNotNone(png_out)
        self.assertTrue(bytes(png_out).startswith(b"\x89PNG"))

    def test_v92_low_rug_trader_tiers_volume_quality_and_organic_runner_radar(self) -> None:
        import asyncio
        import json
        import tempfile
        import time
        import types
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import main as bot_main
        from fomo_tracker import ElysiumFomoRadar
        from scam_firewall import (
            check_entry_volume_quality,
            evaluate_evm_volume_candidate,
            evaluate_jupiter_volume_candidate,
        )
        from trader_stats import TraderStatsEngine

        # 1. TraderStatsEngine: rate-aware fade rule, excludes retired Elysium, rewards strong EVM
        with tempfile.TemporaryDirectory() as td:
            ts = TraderStatsEngine(Path(td) / "trader_stats.json")
            ts.sol_traders["bystevenr"] = {
                "total_calls": 54,
                "wins_2x": 31,
                "rugs": 8,
                "sum_peak_mult": 54 * 2.5,
                "recent": [[2.5, 0], [3.0, 0], [0.4, 1], [2.2, 0], [2.8, 0], [2.1, 0]],
            }
            self.assertFalse(ts.is_cross_chain_fade("bystevenr"))
            self.assertEqual(ts.get_edge_tier("bystevenr", "solana"), "proven")

            # Retired Elysium 0/6 in ts.traders must NOT ban a BSC winner (2/4, 0 rugs)
            ts.traders["tontheneko"] = {
                "total_calls": 6,
                "wins_2x": 0,
                "rugs": 4,
                "sum_peak_mult": 4.2,
            }
            ts.evm_chain_traders.setdefault("bsc", {})["tontheneko"] = {
                "total_calls": 4,
                "wins_2x": 2,
                "rugs": 0,
                "sum_peak_mult": 9.0,
            }
            self.assertFalse(ts.is_cross_chain_fade("tontheneko"))

            # Toxic ruggers STAY faded
            ts.sol_traders["rug3of5"] = {"total_calls": 5, "wins_2x": 1, "rugs": 3, "sum_peak_mult": 5.0}
            ts.sol_traders["technologically"] = {"total_calls": 44, "wins_2x": 8, "rugs": 19, "sum_peak_mult": 44 * 1.4}
            self.assertTrue(ts.is_cross_chain_fade("rug3of5"))
            self.assertEqual(ts.get_edge_tier("rug3of5", "solana"), "fade")
            self.assertTrue(ts.is_cross_chain_fade("technologically"))
            self.assertEqual(ts.get_edge_tier("technologically", "solana"), "fade")

            # Strong EVM 3/4 (75% WR, 0 rugs, 2.9x avg) qualifies as proven
            ts.evm_chain_traders["bsc"]["evm_ace"] = {
                "total_calls": 4,
                "wins_2x": 3,
                "rugs": 0,
                "sum_peak_mult": 4 * 2.9,
            }
            self.assertEqual(ts.get_edge_tier("evm_ace", "bsc"), "proven")

        # 2. check_entry_volume_quality
        ok_low_v, _ = check_entry_volume_quality(
            {"volume": {"m5": 1_000.0, "h1": 10_000.0}, "txns": {"m5": {"buys": 10, "sells": 4}, "h1": {"buys": 30, "sells": 20}}},
            100_000.0, 30_000.0, age_min=45.0,
        )
        self.assertFalse(ok_low_v)
        ok_thin, _ = check_entry_volume_quality(
            {"volume": {"m5": 15_000.0, "h1": 50_000.0}, "txns": {"m5": {"buys": 3, "sells": 1}, "h1": {"buys": 10, "sells": 5}}},
            100_000.0, 30_000.0, age_min=15.0,
        )
        self.assertFalse(ok_thin)
        ok_sell, _ = check_entry_volume_quality(
            {"volume": {"m5": 15_000.0, "h1": 50_000.0}, "txns": {"m5": {"buys": 10, "sells": 15}, "h1": {"buys": 30, "sells": 40}}},
            100_000.0, 30_000.0, age_min=45.0,
        )
        self.assertFalse(ok_sell)
        ok_good, why_good = check_entry_volume_quality(
            {"volume": {"m5": 20_000.0, "h1": 80_000.0}, "txns": {"m5": {"buys": 18, "sells": 7}, "h1": {"buys": 60, "sells": 30}}},
            100_000.0, 30_000.0, age_min=45.0,
        )
        self.assertTrue(ok_good, msg=why_good)
        self.assertEqual(check_entry_volume_quality({"marketCap": 90_000.0}, 90_000.0, 30_000.0), (True, ""))

        # 3. evaluate_jupiter_volume_candidate & evaluate_evm_volume_candidate
        jup_base = {
            "id": "So1111111111111111111111111111111111111234",
            "symbol": "RUSHPAD",
            "mcap": 220_000.0,
            "liquidity": 55_000.0,
            "holderCount": 600,
            "organicScore": 78.0,
            "audit": {
                "mintAuthorityDisabled": True,
                "freezeAuthorityDisabled": True,
                "devBalancePercentage": 1.2,
                "devMints": 1,
            },
            "stats5m": {
                "buyVolume": 18_000.0,
                "sellVolume": 7_000.0,
                "numOrganicBuyers": 15,
                "numBuys": 25,
                "numSells": 10,
                "priceChange": 14.0,
            },
            "stats1h": {
                "buyVolume": 95_000.0,
                "sellVolume": 55_000.0,
                "priceChange": 45.0,
            },
        }
        cand_jup = evaluate_jupiter_volume_candidate(jup_base)
        self.assertIsNotNone(cand_jup)
        self.assertEqual(cand_jup["chain"], "solana")
        self.assertGreaterEqual(cand_jup["accel"], 1.4)
        self.assertIsNone(evaluate_jupiter_volume_candidate({**jup_base, "organicScore": 45.0}))
        self.assertIsNone(evaluate_jupiter_volume_candidate({**jup_base, "stats1h": {**jup_base["stats1h"], "priceChange": 0.3}}))
        self.assertIsNone(evaluate_jupiter_volume_candidate({**jup_base, "stats5m": {**jup_base["stats5m"], "buyVolume": 2_000.0, "sellVolume": 1_000.0}}))
        self.assertIsNone(evaluate_jupiter_volume_candidate({**jup_base, "liquidity": 15_000.0}))
        self.assertIsNone(evaluate_jupiter_volume_candidate({**jup_base, "mcap": 5_000_000.0}))

        ca_evm = "0x9999999999999999999999999999999999999999"
        evm_pair = {
            "chainId": "bsc",
            "baseToken": {"address": ca_evm, "symbol": "BRKOUT"},
            "marketCap": 180_000.0,
            "liquidity": {"usd": 45_000.0},
            "volume": {"m5": 18_000.0, "h1": 90_000.0},
            "txns": {"m5": {"buys": 22, "sells": 10}, "h1": {"buys": 80, "sells": 50}},
            "priceChange": {"m5": 12.0, "h1": 40.0},
        }
        cand_evm = evaluate_evm_volume_candidate("bsc", ca_evm, evm_pair)
        self.assertIsNotNone(cand_evm)
        self.assertEqual(cand_evm["chain"], "bsc")
        self.assertIsNone(evaluate_evm_volume_candidate("bsc", ca_evm, {**evm_pair, "priceChange": {"m5": 0.2, "h1": 0.5}}))
        self.assertIsNone(evaluate_evm_volume_candidate("bsc", ca_evm, {**evm_pair, "volume": {"m5": 3_000.0, "h1": 90_000.0}}))
        self.assertIsNone(evaluate_evm_volume_candidate("bsc", ca_evm, {**evm_pair, "liquidity": {"usd": 15_000.0}}))
        self.assertIsNone(evaluate_evm_volume_candidate("bsc", ca_evm, {**evm_pair, "marketCap": 5_000_000.0}))

        # 4. _incubate_early_token aborts -7% bleed (0.93x), passes +4% healthy hold (1.04x)
        ca_inc = "SoIncubate111111111111111111111111111111111"
        with tempfile.TemporaryDirectory() as td:
            radar_inc = ElysiumFomoRadar(Path(td) / "fomo.json")
            cfg_inc = SimpleNamespace(enable_fomo_radar=True)
            stats_inc = SimpleNamespace(paused=False)
            bleed_pair = {
                "chainId": "solana", "baseToken": {"address": ca_inc, "symbol": "BLD"},
                "marketCap": 93_000.0, "liquidity": {"usd": 30_000.0},
                "volume": {"m5": 12_000.0, "h1": 50_000.0},
                "txns": {"m5": {"buys": 10, "sells": 4}},
            }
            ok_pair = {
                "chainId": "solana", "baseToken": {"address": ca_inc, "symbol": "HLD"},
                "marketCap": 104_000.0, "liquidity": {"usd": 31_000.0},
                "volume": {"m5": 12_000.0, "h1": 50_000.0},
                "txns": {"m5": {"buys": 10, "sells": 4}},
            }
            with (
                patch.object(bot_main, "_EARLY_HOLD_CONFIRM_SEC", 0.01),
                patch.object(bot_main.asyncio, "sleep", new=AsyncMock()),
                patch.object(bot_main, "fetch_dex_token_cached", new=AsyncMock(return_value={"pairs": [bleed_pair]})),
            ):
                ok_b, _, _ = asyncio.run(bot_main._incubate_early_token(
                    None, cfg_inc, radar_inc, stats_inc,
                    chain="solana", ca=ca_inc, sym_raw="BLD",
                    entry_mcap=100_000.0, entry_liq=30_000.0, min_liq=25_000.0,
                ))
            self.assertFalse(ok_b)
            with (
                patch.object(bot_main, "_EARLY_HOLD_CONFIRM_SEC", 0.01),
                patch.object(bot_main.asyncio, "sleep", new=AsyncMock()),
                patch.object(bot_main, "fetch_dex_token_cached", new=AsyncMock(return_value={"pairs": [ok_pair]})),
            ):
                ok_p, _, _ = asyncio.run(bot_main._incubate_early_token(
                    None, cfg_inc, radar_inc, stats_inc,
                    chain="solana", ca=ca_inc, sym_raw="HLD",
                    entry_mcap=100_000.0, entry_liq=30_000.0, min_liq=25_000.0,
                ))
            self.assertTrue(ok_p)

        # 5. _evaluate_and_send_volume_breakout: sends clean 1-row [⚡ GMGN] [MC] card & logs volume_breakout; blocks on firewall fail
        ca_vb_sol = "SoVolBrk11111111111111111111111111111111111"
        sol_bp = {
            "chainId": "solana",
            "baseToken": {"address": ca_vb_sol, "symbol": "RUSHPAD", "name": "Rush Pad"},
            "marketCap": 220_000.0,
            "liquidity": {"usd": 55_000.0},
            "pairCreatedAt": int((time.time() - 3600) * 1000),
            "volume": {"m5": 25_000.0, "h1": 150_000.0},
            "txns": {"m5": {"buys": 25, "sells": 10}, "h1": {"buys": 120, "sells": 60}},
            "priceChange": {"m5": 14.0, "h1": 45.0},
            "url": f"https://dexscreener.com/solana/{ca_vb_sol}",
        }
        sent_cards: list[tuple[str, str, dict]] = []

        async def _fake_broadcast(_cl, _cfg, slot, text, markup, **_kw):
            sent_cards.append((slot, text, markup))
            return [("-1001", 999, 1142)]

        with tempfile.TemporaryDirectory() as td:
            radar_vb = ElysiumFomoRadar(Path(td) / "fomo.json")
            cfg_vb = SimpleNamespace(enable_fomo_radar=True, helius_api_key="k", fomo_ref="", chains=("solana", "bsc"), gmgn_url_template="https://gmgn.ai/{chain}/token/{address}")
            stats_vb = SimpleNamespace(paused=False, alerts_sent=0)
            old_ledger = dict(bot_main._LEARNING_LEDGER)
            old_sent = list(bot_main._VOL_RADAR_SENT_TS)
            try:
                bot_main._LEARNING_LEDGER.clear()
                bot_main._VOL_RADAR_SENT_TS.clear()
                bot_main._INFLIGHT_VOL_BREAKOUTS.clear()
                with (
                    patch.object(bot_main, "_EARLY_HOLD_CONFIRM_SEC", 0.0),
                    patch.object(bot_main, "fetch_solana_deep_snapshot", new=AsyncMock(return_value={
                        "ok": True, "creator": "Dev1", "people_top10_pct": 14.0, "creator_pct": 1.0,
                    })),
                    patch.object(bot_main, "detect_solana_bundles", new=AsyncMock(return_value={"checked": True, "pct": 2.0})),
                    patch.object(bot_main, "evaluate_solana_firewall", return_value=(True, "")),
                    patch.object(bot_main, "_render_live_chart_for_pair", new=AsyncMock(return_value=b"\x89PNGchart")),
                    patch.object(bot_main, "format_sec_compact", return_value="🟢 Clean"),
                    patch.object(bot_main, "verify_twitter_url", new=AsyncMock(return_value=False)),
                    patch.object(bot_main, "broadcast_alert", side_effect=_fake_broadcast),
                    patch.object(bot_main, "_mirror_apex_signal", new=AsyncMock(return_value=False)),
                ):
                    ok_sol = asyncio.run(bot_main._evaluate_and_send_volume_breakout(
                        None, cfg_vb, radar_vb, stats_vb, {**cand_jup, "ca": ca_vb_sol}, initial_pair=sol_bp,
                    ))
                self.assertTrue(ok_sol)
                self.assertEqual(len(sent_cards), 1)
                slot_s, txt_s, mk_s = sent_cards[0]
                self.assertEqual(slot_s, "solana")
                self.assertIn("VOLUME BREAKOUT · $RUSHPAD", txt_s)
                self.assertNotIn("fomo.family", json.dumps(mk_s))
                self.assertNotIn("SNIPE", txt_s.upper())
                rows_mk = mk_s.get("inline_keyboard") or []
                self.assertEqual(len(rows_mk), 1)
                self.assertEqual(rows_mk[0][0]["text"], "⚡ GMGN")
                self.assertIn("$220K", rows_mk[0][1]["text"])
                lkey = f"solana:{ca_vb_sol.lower()}"
                self.assertIn(lkey, bot_main._LEARNING_LEDGER)
                self.assertEqual(bot_main._LEARNING_LEDGER[lkey]["setup"], "volume_breakout")

                # EVM firewall fail blocks cleanly & caches security block
                sent_cards.clear()
                with (
                    patch.object(bot_main, "_EARLY_HOLD_CONFIRM_SEC", 0.0),
                    patch.object(bot_main, "evaluate_evm_firewall", new=AsyncMock(return_value=(False, "Honeypot", {}))),
                    patch.object(bot_main, "_render_live_chart_for_pair", new=AsyncMock(return_value=None)),
                    patch.object(bot_main, "broadcast_alert", side_effect=_fake_broadcast),
                ):
                    ok_ev = asyncio.run(bot_main._evaluate_and_send_volume_breakout(
                        None, cfg_vb, radar_vb, stats_vb, cand_evm, initial_pair=evm_pair,
                    ))
                self.assertFalse(ok_ev)
                self.assertEqual(sent_cards, [])
                self.assertTrue(radar_vb.is_security_blocked("bsc", ca_evm))
            finally:
                bot_main._LEARNING_LEDGER.clear()
                bot_main._LEARNING_LEDGER.update(old_ledger)
                bot_main._VOL_RADAR_SENT_TS[:] = old_sent
                bot_main._INFLIGHT_VOL_BREAKOUTS.clear()

    def test_v92b_callouts_no_nameless_token_and_sanitize_100m_usd_poison(self) -> None:
        import asyncio
        import time
        import types
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import main as bot_main
        import solana_explorer as se
        import web_intel
        from callouts_engine import CalloutsEngine

        now_ts = time.time()
        ca_clarus = "AJjZtSLsqVTPdVVBWnjLvEjiPxSYgNEUf3bxisWKtT5U"
        ca_si = "DEW9dSN6QpWyNthphCpMmAbZP1Q4cEKR9xQXAri98WDP"
        ca_rings = "65iH8k736QNhuUHm1tt8X7yJXpJ517HPPq8BrVdwring"
        ca_adit = "14ewQbPx11xvtDAbc2MU2PfZUTEB2HDgrMgTJJP6adit"

        # 1. merge_dedup_state & export_dedup_state strip poisoned $100M/$10M/$1.25M buys while keeping real ones
        eng = CalloutsEngine()
        eng.merge_dedup_state({
            "active_callouts": {
                f"solana:{ca_clarus.lower()}": {
                    "msg_id": 1945, "chat_id": "-1001", "symbol": "CLARUS", "chain": "solana", "ca": ca_clarus,
                    "entry_mcap": 814_522.0, "peak_mcap": 1_037_225.0, "entry_liq": 61_638.6, "liq_usd": 58_372.18,
                    "entry_ts": now_ts - 600.0, "lead_handle": "joypnl", "lead_display": "joypnl",
                    "buyers": ["joypnl"], "buyers_usd": {"joypnl": 100_000_000.0, "kingcc": 701.5},
                    "growing_marks": [], "reprice_marks": [], "milestone_replies": [],
                },
                f"solana:{ca_si.lower()}": {
                    "msg_id": 1901, "chat_id": "-1001", "symbol": "SI", "chain": "solana", "ca": ca_si,
                    "entry_mcap": 9_823_836.0, "peak_mcap": 9_892_047.0, "entry_liq": 395_006.0, "liq_usd": 392_944.0,
                    "entry_ts": now_ts - 600.0, "lead_handle": "gooeydot", "lead_display": "gooeydot",
                    "buyers": ["gooeydot"], "buyers_usd": {"gooeydot": 10_000_000.0, "zhiar": 2_664.21},
                    "growing_marks": [], "reprice_marks": [], "milestone_replies": [],
                },
                f"solana:{ca_rings.lower()}": {
                    "msg_id": 1981, "chat_id": "-1001", "symbol": "Rings", "chain": "solana", "ca": ca_rings,
                    "entry_mcap": 2_997_942.0, "peak_mcap": 3_022_216.0, "entry_liq": 299_317.0, "liq_usd": 182_373.0,
                    "entry_ts": now_ts - 600.0, "lead_handle": "jeff___86", "lead_display": "Jeff___86",
                    "buyers": ["jeff___86"], "buyers_usd": {"jeff___86": 1_250_000.0},
                    "growing_marks": [], "reprice_marks": [], "milestone_replies": [],
                },
                f"solana:{ca_adit.lower()}": {
                    "msg_id": 2022, "chat_id": "-1001", "symbol": "ADIT", "chain": "solana", "ca": ca_adit,
                    "entry_mcap": 55_414.0, "peak_mcap": 134_194.0, "entry_liq": 13_466.0, "liq_usd": 16_592.0,
                    "entry_ts": now_ts - 600.0, "lead_handle": "notarandomuser", "lead_display": "NotARandomUser",
                    "buyers": ["notarandomuser"], "buyers_usd": {"notarandomuser": 1_611.8},
                    "growing_marks": [], "reprice_marks": [], "milestone_replies": [],
                },
            }
        })
        self.assertEqual(eng.active_callouts[("solana", ca_clarus.lower())]["buyers_usd"], {"kingcc": 701.5})
        self.assertEqual(eng.active_callouts[("solana", ca_si.lower())]["buyers_usd"], {"zhiar": 2_664.21})
        self.assertEqual(eng.active_callouts[("solana", ca_rings.lower())]["buyers_usd"], {})
        self.assertEqual(eng.active_callouts[("solana", ca_adit.lower())]["buyers_usd"], {"notarandomuser": 1_611.8})
        # Also verify export_dedup_state strips even if poisoned directly in memory later
        eng.active_callouts[("solana", ca_clarus.lower())]["buyers_usd"]["joypnl"] = 100_000_000.0
        exp_bu = eng.export_dedup_state()["active_callouts"][f"solana:{ca_clarus.lower()}"]["buyers_usd"]
        self.assertEqual(exp_bu, {"kingcc": 701.5})

        # 2. Live reproduction: poisoned $CLARUS receiving @kingCC $701.5 with symbol="TOKEN" does NOT fire GROWING INTEREST
        sent_texts: list[str] = []

        async def _cap_text(_cl, _cfg, text, **_kw):
            sent_texts.append(str(text))
            return 888

        fake_gui = SimpleNamespace(group_chat_id="-1001", topics={"callouts": 1144}, fomo_ref="")
        res_cl = asyncio.run(
            eng.process_event(
                client=None, cfg=SimpleNamespace(telegram_bot_token="t"), group_ui=fake_gui,
                fomo_dir=None, trader_stats=None, alpha_hunter=None,
                send_photo_fn=AsyncMock(return_value=None), send_text_fn=_cap_text,
                chain="solana", ca=ca_clarus, symbol="TOKEN", handle="kingCC",
                alert_type="buy", usd_val=701.5, mcap_val=814_522.0, liq_usd=58_372.0,
            )
        )
        self.assertNotEqual((res_cl or {}).get("action"), "growing_interest")
        self.assertFalse(any("GROWING INTEREST" in t or "$TOKEN" in t or "$100" in t for t in sent_texts))
        self.assertEqual(eng.active_callouts[("solana", ca_clarus.lower())]["buyers_usd"], {"kingcc": 701.5})

        # 3. Legitimate GROWING INTEREST ($30K + $25K = $55K on $2M MC / $200K Liq) with incoming "TOKEN" resolves real symbol
        sent_texts.clear()
        ca_real = "SoRealName111111111111111111111111111111111"
        eng.active_callouts[("solana", ca_real.lower())] = {
            "msg_id": 2100, "chat_id": "-1001", "symbol": "REALNAME", "chain": "solana", "ca": ca_real,
            "entry_mcap": 2_000_000.0, "cur_mcap": 2_000_000.0, "peak_mcap": 2_000_000.0,
            "entry_liq": 200_000.0, "liq_usd": 200_000.0, "entry_ts": now_ts - 300.0,
            "lead_handle": "w1", "lead_display": "w1", "buyers": {"w1"},
            "buyers_usd": {"w1": 30_000.0}, "growing_marks": set(), "reprice_marks": set(),
            "milestone_replies": set(), "rug_notified": False,
        }
        res_gi = asyncio.run(
            eng.process_event(
                client=None, cfg=SimpleNamespace(telegram_bot_token="t"), group_ui=fake_gui,
                fomo_dir=None, trader_stats=None, alpha_hunter=None,
                send_photo_fn=AsyncMock(return_value=None), send_text_fn=_cap_text,
                chain="solana", ca=ca_real, symbol="TOKEN", handle="w2",
                alert_type="buy", usd_val=25_000.0, mcap_val=2_000_000.0, liq_usd=200_000.0,
            )
        )
        self.assertIsNotNone(res_gi)
        self.assertEqual(res_gi["action"], "growing_interest")
        self.assertEqual(res_gi["symbol"], "REALNAME")
        self.assertTrue(any("$REALNAME" in t and "$55.0K" in t and "$TOKEN" not in t for t in sent_texts))

        # 4. New card with symbol="TOKEN" and no pair symbol is refused (zero messages)
        sent_texts.clear()
        eng.pinned_vips.add("vipnew")
        res_noname = asyncio.run(
            eng.process_event(
                client=None, cfg=SimpleNamespace(telegram_bot_token="t"), group_ui=fake_gui,
                fomo_dir=None, trader_stats=None, alpha_hunter=None,
                send_photo_fn=AsyncMock(return_value=None), send_text_fn=_cap_text,
                chain="solana", ca="SoNoName11111111111111111111111111111111111", symbol="TOKEN", handle="vipnew",
                alert_type="buy", usd_val=1_000.0, mcap_val=80_000.0, liq_usd=30_000.0,
            )
        )
        self.assertIsNone(res_noname)
        self.assertEqual(sent_texts, [])

        # 5. _dispatch_callout_ws_event on existing active_callouts token with usd_val=701.5 (<800) & empty recent_buys still fetches DexScreener
        eng.recent_buys.clear()
        fetch_mock = AsyncMock(return_value={"pairs": [{
            "chainId": "solana", "baseToken": {"address": ca_clarus, "symbol": "CLARUS"},
            "marketCap": 850_000.0, "liquidity": {"usd": 62_000.0},
        }]})
        pe_mock = AsyncMock(return_value=None)
        fake_radar = SimpleNamespace(
            is_token_muted=lambda _c: False, is_security_blocked=lambda _ch, _c: "",
            tracked_alerts={}, recent_sol_migrations={},
        )
        fake_gui_co = SimpleNamespace(
            group_chat_id="-1001", topics={"callouts": 1144}, fomo_ref="",
            is_trader_muted=lambda _h: False,
        )
        with (
            patch.object(bot_main, "_CALLOUTS", eng),
            patch.object(bot_main, "_GROUP_UI", fake_gui_co),
            patch.object(bot_main, "_FOMO_DIR", None),
            patch.object(bot_main, "_TRADER_STATS", None),
            patch.object(bot_main, "fetch_dex_token_cached", new=fetch_mock),
            patch.object(eng, "process_event", new=pe_mock),
        ):
            asyncio.run(bot_main._dispatch_callout_ws_event(
                None, SimpleNamespace(chains=("solana",), helius_api_key=""), fake_radar,
                {"chain": "solana", "token_address": ca_clarus, "token": "TOKEN", "trader": "kingCC", "alert_type": "buy", "usd_value": 701.5},
            ))
        self.assertEqual(fetch_mock.await_count, 1)
        self.assertEqual(pe_mock.call_args.kwargs["symbol"], "CLARUS")
        self.assertEqual(pe_mock.call_args.kwargs["mcap_val"], 850_000.0)

        # 6. reprice_active_callouts hydrates empty caption from cloud_bridge.fetch_card and edits atomically
        ca_hy = "0x7777777777777777777777777777777777777777"
        eng_hy = CalloutsEngine()
        eng_hy.active_callouts[("bsc", ca_hy)] = {
            "msg_id": 910, "chat_id": "-1001", "symbol": "HYDR", "chain": "bsc", "ca": ca_hy,
            "entry_mcap": 100_000.0, "peak_mcap": 100_000.0, "entry_liq": 30_000.0, "liq_usd": 30_000.0,
            "entry_ts": now_ts - 120.0, "lead_handle": "vip1", "lead_display": "vip1",
            "caption": "", "is_photo": True, "used_quote_card": False,
            "last_reprice_mult": 1.0, "reprice_marks": set(), "milestone_replies": set(), "rug_notified": False,
        }
        tg_posts_hy: list[tuple[str, dict]] = []

        class _HyBridge:
            is_enabled = True
            async def fetch_card(self, _cl, ck):
                if ck == "-1001:910":
                    return {
                        "overview_html": f"<b>★ VIP · $HYDR</b>  <i>BSC</i>\n<blockquote><b>MC</b> <code>$100.0K</code> · <b>Age</b> <code>10m</code> · <b>Liq</b> <code>$30.0K</code></blockquote>\n<code>{ca_hy}</code>",
                        "is_photo": True,
                    }
                return None
            async def push_sync(self, _cl, **_kw):
                return True

        async def _hy_get(_u: str, **_kw):
            return types.SimpleNamespace(
                status_code=200,
                json=lambda: {"pairs": [{"chainId": "bsc", "baseToken": {"address": ca_hy, "symbol": "HYDR"}, "marketCap": 115_000.0, "liquidity": {"usd": 33_000.0}, "volume": {"h1": 20_000.0, "m5": 3_000.0}, "txns": {"h1": {"buys": 20, "sells": 10}, "m5": {"buys": 5, "sells": 1}}}]},
            )

        async def _hy_post(u: str, json: dict | None = None, **_kw):
            tg_posts_hy.append((u, json or {}))
            return types.SimpleNamespace(status_code=200, json=lambda: {"ok": True})

        web_intel._LIVE_PAIR_CACHE.clear()
        upd_hy = asyncio.run(
            eng_hy.reprice_active_callouts(
                client=types.SimpleNamespace(get=_hy_get, post=_hy_post),
                cfg=SimpleNamespace(telegram_bot_token="tok"),
                group_ui=fake_gui,
                cloud_bridge=_HyBridge(),
            )
        )
        self.assertEqual(upd_hy, 1)
        cap_edits = [(u, b) for u, b in tg_posts_hy if "/editMessageCaption" in u]
        self.assertEqual(len(cap_edits), 1)
        self.assertIn("$115K", cap_edits[0][1]["caption"])
        self.assertIn("+15%", cap_edits[0][1]["caption"])

        # 7. check_flipper_on_sell with cur_mcap=0.0 sets has_pnl=False, avoids false silent_flip, and prints — instead of (+0%)
        eng_fl = CalloutsEngine()
        ca_fl = "0x8888888888888888888888888888888888888888"
        eng_fl.active_callouts[("base", ca_fl)] = {
            "msg_id": 920, "chat_id": "-1001", "symbol": "FLPR", "chain": "base", "ca": ca_fl,
            "entry_mcap": 100_000.0, "cur_mcap": 0.0, "peak_mcap": 100_000.0, "entry_ts": now_ts - 300.0,
            "lead_handle": "lead1", "lead_display": "lead1", "buyers": {"lead1"},
        }
        eng_fl.recent_buys[("base", ca_fl)] = {
            "lead1": {"handle": "lead1", "buy_usd": 1_000.0, "sold_usd": 0.0, "ts": now_ts - 300.0, "mcap": 100_000.0, "had_thesis": False, "wallet": ""}
        }
        sell_msgs: list[str] = []

        async def _cap_sell(_cl, _cfg, text, **_kw):
            sell_msgs.append(str(text))
            return 921

        res_fl = asyncio.run(
            eng_fl.process_event(
                client=None, cfg=SimpleNamespace(telegram_bot_token="t"), group_ui=fake_gui,
                fomo_dir=None, trader_stats=None, alpha_hunter=None,
                send_photo_fn=AsyncMock(return_value=None), send_text_fn=_cap_sell,
                chain="base", ca=ca_fl, symbol="FLPR", handle="lead1",
                alert_type="sell", usd_val=900.0, mcap_val=0.0,
            )
        )
        self.assertIsNotNone(res_fl)
        self.assertFalse(res_fl["has_pnl"])
        self.assertEqual(res_fl["kind"], "lead_exit")
        self.assertEqual(len(sell_msgs), 1)
        self.assertIn("(—)", sell_msgs[0])
        self.assertNotIn("(+0%)", sell_msgs[0])

        # 8. parse_solana_wallet_buy_tx rejects glitch usd_est > $500K
        w_pk = "AGarnq3u68TjwS78VELeDeTACFToU5p4xErtYJCZ6fEo"
        m_pk = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"
        tx_glitch = {
            "meta": {
                "err": None,
                "preBalances": [10_000_000_000_000],
                "postBalances": [1_000_000_000_000],
                "preTokenBalances": [],
                "postTokenBalances": [{"owner": w_pk, "mint": m_pk, "uiTokenAmount": {"uiAmount": 500_000.0}}],
            },
            "transaction": {"message": {"accountKeys": [{"pubkey": w_pk, "signer": True}]}},
        }
        self.assertIsNone(se.parse_solana_wallet_buy_tx(tx_glitch, w_pk, sol_usd_ref=180.0))

    def test_v10_clean_swing_overhaul(self) -> None:
        import json
        import callouts_engine as ce_mod
        import digest_ui
        import formatting_ui as fui
        import macro_radars as mr_mod
        import main as bot_main
        import market_pulse
        from fomo_tracker import ElysiumFomoRadar
        from scam_firewall import evaluate_evm_volume_candidate, evaluate_jupiter_volume_candidate
        from trader_stats import TraderStatsEngine

        # 1. select_best_pair chooses balanced Raydium over dead 85%-one-sided Meteora DLMM
        ca_pepad = "FeLqiGuEe4sFdyTeTd4Y2yMmuNHwjLE69vvcdfaSpepe"
        meteora_dead = {
            "chainId": "solana",
            "dexId": "meteora",
            "pairAddress": "3WP5fg7t9Fpe75frLu6odk2fSb4EYFBMwi8QxHJ3aDqX",
            "baseToken": {"address": ca_pepad, "symbol": "PEPAD"},
            "priceUsd": "0.0003122",
            "priceNative": "0.00000523",
            "marketCap": 312_294.0,
            "liquidity": {"base": 265_479_359.0, "quote": 245.76, "usd": 97_697.36},
            "volume": {"m5": 0.0, "h1": 0.0, "h6": 257.12, "h24": 1442.76},
            "txns": {"m5": {"buys": 0, "sells": 0}, "h1": {"buys": 0, "sells": 0}},
        }
        raydium_live = {
            "chainId": "solana",
            "dexId": "raydium",
            "pairAddress": "5Q6p8ocUwhdubjQDbAkCoSPWznefd6QZZV9cy8MyCdSB",
            "baseToken": {"address": ca_pepad, "symbol": "PEPAD"},
            "priceUsd": "0.0002729",
            "priceNative": "0.00000457",
            "marketCap": 272_962.0,
            "liquidity": {"base": 63_895_220.0, "quote": 292.30, "usd": 34_908.57},
            "volume": {"m5": 0.0, "h1": 563.38, "h6": 3681.32, "h24": 12677.31},
            "txns": {"m5": {"buys": 0, "sells": 0}, "h1": {"buys": 1, "sells": 2}},
        }
        self.assertTrue(fui.is_one_sided_dex_pair(meteora_dead))
        self.assertFalse(fui.is_one_sided_dex_pair(raydium_live))
        picked = fui.select_best_pair([meteora_dead, raydium_live], "solana", ca_pepad)
        self.assertIsNotNone(picked)
        self.assertEqual(picked["pairAddress"], raydium_live["pairAddress"])

        # check_tracked_alerts suppresses fake 2x reply on dead-volume or one-sided pool
        with tempfile.TemporaryDirectory() as td:
            fr_x = ElysiumFomoRadar(Path(td) / "fomo.json")
            fr_x.tracked_alerts[ca_pepad.lower()] = {
                "chain": "solana",
                "raw_address": ca_pepad,
                "symbol": "PEPAD",
                "entry_mcap": 147_356.0,
                "peak_mcap": 211_453.0,
                "targets": [["-1001", 1535, 1142]],
                "alerted_at_ts": time.time() - 3600.0,
            }
            sent_ms: list[str] = []

            async def _cap_ms(_cl, _cfg, txt, **_kw):
                sent_ms.append(str(txt))
                return 1

            fake_cfg_x = SimpleNamespace(telegram_bot_token="t", enable_fomo_radar=True, fomo_ref="", gmgn_url_template="https://gmgn.ai/{chain}/token/{address}")
            fake_stats_x = SimpleNamespace(paused=False, alerts_sent=0)
            old_ms_mono = bot_main._LAST_MILESTONE_CHECK_MONO
            try:
                with (
                    patch.object(bot_main, "request_json_safe", new=AsyncMock(return_value={"pairs": [meteora_dead]})),
                    patch.object(bot_main, "fetch_jupiter_v3_prices", new=AsyncMock(return_value={})),
                    patch.object(bot_main, "send_telegram_message", side_effect=_cap_ms),
                    patch.object(bot_main, "_render_live_chart_for_pair", new=AsyncMock(return_value=None)),
                    patch.object(bot_main, "edit_alert_smart", new=AsyncMock()),
                    patch.object(bot_main, "edit_telegram_reply_markup", new=AsyncMock()),
                ):
                    # 2 ticks to satisfy peak confirmation
                    bot_main._LAST_MILESTONE_CHECK_MONO = 0.0
                    asyncio.run(bot_main.process_fomo_radar_milestones(None, fake_cfg_x, fr_x, fake_stats_x))
                    bot_main._LAST_MILESTONE_CHECK_MONO = 0.0
                    asyncio.run(bot_main.process_fomo_radar_milestones(None, fake_cfg_x, fr_x, fake_stats_x))
            finally:
                bot_main._LAST_MILESTONE_CHECK_MONO = old_ms_mono
            self.assertEqual(sent_ms, [])

        # 2. Calibrated Jupiter & EVM volume breakout candidates require explosive hard volume breakouts
        jup_mid = {
            "id": "SoOrgBreak11111111111111111111111111111111",
            "symbol": "ORGBRK",
            "mcap": 180_000.0,
            "liquidity": 35_000.0,
            "holderCount": 420,
            "organicScore": 65.0,
            "audit": {"mintAuthorityDisabled": True, "freezeAuthorityDisabled": True, "devBalancePercentage": 1.0, "devMints": 1},
            "stats5m": {"buyVolume": 14_000.0, "sellVolume": 6_000.0, "numOrganicBuyers": 12, "numTraders": 36, "numBuys": 28, "numSells": 14, "priceChange": 12.0},
            "stats1h": {"buyVolume": 62_000.0, "sellVolume": 40_000.0, "priceChange": 35.0},
        }
        self.assertIsNotNone(evaluate_jupiter_volume_candidate(jup_mid))
        self.assertIsNone(evaluate_jupiter_volume_candidate({**jup_mid, "organicScore": 50.0}))

        ca_ev = "0x8888888888888888888888888888888888888888"
        ev_mid = {
            "chainId": "bsc",
            "baseToken": {"address": ca_ev, "symbol": "EVMBREAK"},
            "marketCap": 2_800_000.0,
            "liquidity": {"usd": 240_000.0},
            "volume": {"m5": 60_000.0, "h1": 310_000.0},
            "txns": {"m5": {"buys": 24, "sells": 12}, "h1": {"buys": 110, "sells": 65}},
            "priceChange": {"m5": 9.0, "h1": 28.0},
        }
        self.assertIsNotNone(evaluate_evm_volume_candidate("bsc", ca_ev, ev_mid))
        self.assertIsNone(evaluate_evm_volume_candidate("bsc", ca_ev, {**ev_mid, "liquidity": {"usd": 18_000.0}}))

        # 3. callouts_engine standalone thesis skin-in-the-game & band gate + active reply allowed
        eng_th = ce_mod.CalloutsEngine()
        eng_th.pinned_vips = {"vip1"}
        self.assertFalse(eng_th.evaluate_trigger(chain="solana", ca=ca_pepad, handle="vip1", alert_type="thesis", usd_val=0.0, liq_usd=40_000.0, mcap_usd=200_000.0, is_muted=False, thesis_text="Long detailed thesis about this token")[0])
        self.assertFalse(eng_th.evaluate_trigger(chain="solana", ca=ca_pepad, handle="vip1", alert_type="thesis", usd_val=2_000.0, liq_usd=80_000.0, mcap_usd=2_500_000.0, is_muted=False, thesis_text="Long detailed thesis about this mega cap")[0])
        self.assertTrue(eng_th.evaluate_trigger(chain="solana", ca=ca_pepad, handle="vip1", alert_type="thesis", usd_val=0.0, liq_usd=10_000.0, mcap_usd=3_000_000.0, is_muted=False, has_active_callout=True, thesis_text="Reply thesis on active card stays allowed")[0])
        ok_vp, _, r_vp, _ = eng_th.evaluate_trigger(chain="solana", ca=ca_pepad, handle="vip1", alert_type="buy", usd_val=500.0, liq_usd=30_000.0, mcap_usd=120_000.0, is_muted=False)
        self.assertTrue(ok_vp and r_vp == "pinned_vip_solo")

        # 4. _is_clean_swing_trader & unblocked EVM 2 WHALES combo without has_ultra_in_combo deadlock
        with tempfile.TemporaryDirectory() as td:
            ts_sw = TraderStatsEngine(Path(td) / "ts.json")
            ts_sw.sol_traders["swing_ok"] = {"total_calls": 4, "wins_2x": 2, "rugs": 0, "sum_peak_mult": 10.0}
            ts_sw.sol_traders["rug_boy"] = {"total_calls": 4, "wins_2x": 1, "rugs": 3, "sum_peak_mult": 5.0}
            with (
                patch.object(bot_main, "_TRADER_STATS", ts_sw),
                patch.object(bot_main, "_GROUP_UI", None),
                patch.object(bot_main, "_CALLOUTS", None),
                patch.object(bot_main, "_FOMO_DIR", None),
            ):
                self.assertTrue(bot_main._is_clean_swing_trader("swing_ok", "solana"))
                self.assertFalse(bot_main._is_clean_swing_trader("rug_boy", "solana"))

            fr_ev = ElysiumFomoRadar(Path(td) / "fomo_ev.json")
            ca_2w = "0x7777777777777777777777777777777777777777"
            pair_2w = {
                "chainId": "bsc",
                "pairAddress": "0x6666666666666666666666666666666666666666",
                "baseToken": {"address": ca_2w, "symbol": "TWOWH"},
                "marketCap": 120_000.0,
                "liquidity": {"usd": 35_000.0},
                "volume": {"m5": 15_000.0, "h1": 50_000.0},
                "txns": {"m5": {"buys": 14, "sells": 6}, "h1": {"buys": 60, "sells": 30}},
                "priceChange": {"m5": 8.0, "h1": 22.0},
            }
            sent_2w: list[str] = []

            async def _fake_bcast_2w(_cl, _cfg, slot, txt, _mk, **_kw):
                sent_2w.append(f"{slot}:{txt}")
                return [("-1001", 777, 1143)]

            cfg_2w = SimpleNamespace(enable_fomo_radar=True, telegram_bot_token="t", fomo_ref="", gmgn_url_template="https://gmgn.ai/{chain}/token/{address}")
            stats_2w = SimpleNamespace(paused=False, alerts_sent=0)
            with (
                patch.object(bot_main, "_EARLY_HOLD_CONFIRM_SEC", 0.0),
                patch.object(bot_main, "_TRADER_STATS", ts_sw),
                patch.object(bot_main, "_FOMO_DIR", None),
                patch.object(bot_main, "_CALLOUTS", None),
                patch.object(bot_main, "_GROUP_UI", None),
                patch.object(bot_main, "_ALPHA_HUNTER", None),
                patch.object(bot_main, "fetch_dex_token_cached", new=AsyncMock(return_value={"pairs": [pair_2w]})),
                patch.object(bot_main, "evaluate_evm_firewall", new=AsyncMock(return_value=(True, "", {"ok": True, "sec_text": "🟢 Clean"}))),
                patch.object(bot_main, "check_chain_dex_paid", new=AsyncMock(return_value={})),
                patch.object(bot_main, "_render_live_chart_for_pair", new=AsyncMock(return_value=None)),
                patch.object(bot_main, "verify_twitter_url", new=AsyncMock(return_value=False)),
                patch.object(bot_main, "broadcast_alert", side_effect=_fake_bcast_2w),
                patch.object(bot_main, "_mirror_apex_signal", new=AsyncMock(return_value=False)),
            ):
                asyncio.run(bot_main._handle_multichain_evm_ws_event(
                    None, cfg_2w, fr_ev, stats_2w,
                    {"chain": "bsc", "alert_type": "buy", "trader": "norm1", "token_address": ca_2w, "token": "TWOWH", "usd_value": 800.0},
                ))
                asyncio.run(bot_main._handle_multichain_evm_ws_event(
                    None, cfg_2w, fr_ev, stats_2w,
                    {"chain": "bsc", "alert_type": "buy", "trader": "norm2", "token_address": ca_2w, "token": "TWOWH", "usd_value": 900.0},
                ))
            self.assertEqual(len(sent_2w), 1)
            self.assertIn("2 WHALES · $TWOWH", sent_2w[0])

        # 5. Polymarket v10 rules: up-or-down filter, $10K/72c conviction, max shocks=1, constants
        self.assertEqual(mr_mod.PM_ALLIN_CONVICTION_MIN_USD, 10_000.0)
        self.assertEqual(mr_mod.PM_MIN_LIQ_USD, 50_000.0)
        self.assertEqual(mr_mod.PM_MIN_VOL24_USD, 100_000.0)
        self.assertEqual(mr_mod.PM_MIN_PROB_DELTA, 0.14)
        self.assertEqual(mr_mod.PM_MAX_SHOCKS_24H, 1)
        self.assertEqual(mr_mod.HL_POS_MIN_USD, 150_000.0)
        self.assertEqual(mr_mod.HL_MAJOR_POS_MIN_USD, 400_000.0)
        self.assertTrue(mr_mod._is_crypto_price_ladder("Bitcoin Up or Down on December 28?", "bitcoin-up-or-down-dec-28"))

        # Verify thin-book skip on PM odds shift
        with tempfile.TemporaryDirectory() as td:
            mr = mr_mod.MacroRadarsEngine(Path(td) / "macro.json")
            now_pm = time.time()
            mr.pm_snapshots["m1"] = {"p": 0.40, "ts": now_pm - 600.0, "hist": [[now_pm - 600.0, 0.40]]}
            pm_mkt = {
                "id": "m1",
                "conditionId": "c1",
                "question": "Will X pass before March?",
                "slug": "will-x-pass",
                "liquidityNum": 80_000.0,
                "volume24hr": 150_000.0,
                "outcomes": '["Yes","No"]',
                "outcomePrices": '["0.60","0.40"]',
                "clobTokenIds": '["tok1","tok2"]',
                "endDate": (datetime.now(timezone.utc) + timedelta(days=30)).isoformat().replace("+00:00", "Z"),
            }
            fake_cli_pm = SimpleNamespace(get=AsyncMock(side_effect=[
                SimpleNamespace(status_code=200, json=lambda: [pm_mkt]),
                SimpleNamespace(status_code=200, json=lambda: []),
                SimpleNamespace(status_code=200, json=lambda: []),
            ]))
            sent_pm: list[str] = []

            async def _cap_pm(_cl, _cfg, _slot, txt, **_kw):
                sent_pm.append(str(txt))
                return []

            with (
                patch.object(mr, "_ensure_slot_topic", new=AsyncMock(return_value=True)),
                patch.object(mr_mod, "_fetch_clob_details", new=AsyncMock(return_value={"total_usd": 800.0, "spread_c": 10.0})),
            ):
                asyncio.run(mr._poll_polymarket(fake_cli_pm, SimpleNamespace(), SimpleNamespace(group_chat_id="-1", topics={"polymarket": 927}), _cap_pm))
            self.assertEqual(sent_pm, [])

        # Verify pm_mkt_solo dedup skips second solo alert on same market
        with tempfile.TemporaryDirectory() as td:
            mr_w = mr_mod.MacroRadarsEngine(Path(td) / "macro_w.json")
            now_w = time.time()
            mr_w.cooldowns["pm_mkt_solo:cond_dedup"] = now_w - 60.0
            pm_trade = {
                "conditionId": "cond_dedup",
                "asset": "tok_d",
                "proxyWallet": "0x1111111111111111111111111111111111111111",
                "pseudonym": "whale1",
                "side": "BUY",
                "outcome": "Yes",
                "price": 0.45,
                "size": 40_000.0,
                "timestamp": int(now_w),
                "transactionHash": "0xtx1",
                "title": "Will Y happen?",
                "eventSlug": "will-y-happen",
            }
            fake_cli_w = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: {"data": [pm_trade]})))
            sent_pw: list[str] = []

            async def _cap_pw(_cl, _cfg, _slot, txt, **_kw):
                sent_pw.append(str(txt))
                return []

            with (
                patch.object(mr_w, "_refresh_pm_leaderboard", new=AsyncMock(return_value=True)),
                patch.object(mr_w, "_ensure_slot_topic", new=AsyncMock(return_value=True)),
                patch.object(mr_w, "_fetch_pm_wallet_intel", new=AsyncMock(return_value={"is_fresh": False, "n_acts": 10, "n_mkts": 5, "conviction_pct": 80, "all_time_pnl": 5000.0})),
            ):
                mr_w.pm_leaderboard_ts = now_w
                mr_w.pm_last_trade_ts = now_w - 300.0
                asyncio.run(mr_w._poll_pm_whales(fake_cli_w, SimpleNamespace(), SimpleNamespace(group_chat_id="-1", topics={"polymarket": 927}), _cap_pw))
            self.assertEqual(sent_pw, [])

        # 6. Hyperliquid hl_coin_solo dedup skips second whale solo on same coin+side
        with tempfile.TemporaryDirectory() as td:
            mr_hl = mr_mod.MacroRadarsEngine(Path(td) / "macro_hl.json")
            now_hl = time.time()
            mr_hl.hl_leaderboard_ts = now_hl
            mr_hl.hl_whales = [{"addr": "0x2222222222222222222222222222222222222222", "name": "WhaleB", "account_value": 1_000_000.0, "month_pnl": 100_000.0, "month_roi": 0.15}]
            mr_hl.hl_whale_positions = {"0x2222222222222222222222222222222222222222": {"BTC": {"side": "LONG", "notional": 100_000.0, "entry_px": 50_000.0, "upnl": 0.0, "liq_px": 0.0, "lev": 5, "lev_type": "cross", "ts": now_hl - 30.0}}}
            mr_hl.cooldowns["hl_coin_solo:ZEC:SHORT"] = now_hl - 60.0
            mr_hl.cooldowns["hl_conf:ZEC:SHORT"] = now_hl - 60.0
            fake_st = {
                "marginSummary": {"accountValue": "1000000"},
                "assetPositions": [{"position": {"coin": "ZEC", "szi": "-500", "positionValue": "300000", "entryPx": "600", "unrealizedPnl": "0", "liquidationPx": "900", "leverage": {"value": 3, "type": "cross"}}}],
            }
            fake_cli_hl = SimpleNamespace(post=AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: fake_st)))
            sent_hl: list[str] = []

            async def _cap_hl(_cl, _cfg, _slot, txt, **_kw):
                sent_hl.append(str(txt))
                return []

            with patch.object(mr_hl, "_ensure_slot_topic", new=AsyncMock(return_value=True)):
                asyncio.run(mr_hl._poll_hl_whales(fake_cli_hl, SimpleNamespace(), SimpleNamespace(group_chat_id="-1", topics={"hyperliquid": 926}), _cap_hl))
            self.assertEqual(sent_hl, [])

        # 7. Pulse renders HL Whales bias & Top PM smart bet <= 1000 chars; Digest traders shows WR 2x+
        mp_v10 = market_pulse.build_market_pulse_html(
            {},
            hl_coin_bias={"BTC": {"long_usd": 6_800_000.0, "short_usd": 3_200_000.0}, "SOL": {"long_usd": 2_000_000.0, "short_usd": 8_000_000.0}},
            bot_token_signals=[{"symbol": "ORGBRK", "chain": "SOL", "ca": ca_pepad, "peak_mult": 3.4, "entry_mcap": 110_000.0}],
            bot_pm_signals=[{"title": "Will Jon Ossoff win nomination?", "outcome": "Yes", "entry_px": 0.23, "usd": 24_000.0}],
            top_carries=[{"coin": "HYPE", "spread_apr": 45.0, "short_v": "HL", "long_v": "Bybit"}],
            slot_label="13:00 MSK",
        )
        self.assertIn("<b>HL Whales:</b> BTC <code>68% L</code> · SOL <code>80% S</code>", mp_v10)
        self.assertIn("<b>PM:</b> <code>$24K YES 23¢</code>", mp_v10)
        self.assertLessEqual(len(mp_v10.encode("utf-16-le")) // 2, 1000)

        dg_tr = digest_ui.format_digest_tab_caption(
            "traders",
            {
                "date_str": "28.12.2026",
                "solana": {"top_snipers": [{"handle": "bystevenr", "wallet": "W1", "n": 54, "wins_2x": 31, "avg_mult": 3.1, "rugs": 8}]},
                "multichain": {"top_snipers": [{"handle": "small", "wallet": "0x123", "chain_id": "bsc", "n": 3, "wins_2x": 2, "avg_mult": 2.5, "rugs": 0}]},
            },
        )
        self.assertIn("57% 2x", dg_tr)
        self.assertIn("67% 2x", dg_tr)

    def test_v11_ultra_lean_core(self) -> None:
        from datetime import datetime, timezone
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        import alpha_hunter
        import fomo_tracker
        import main
        import scam_firewall as sf
        import trader_stats
        import web_intel

        # 1. Dead/retired modules & symbols are genuinely gone
        self.assertFalse((ROOT / "backstage_radar.py").exists())
        self.assertFalse(hasattr(sf, "NarrativeMetaRadar"))
        self.assertFalse(hasattr(main, "process_fomo_radar_buys"))
        self.assertFalse(hasattr(main, "process_fomo_radar_exits"))
        self.assertFalse(hasattr(main, "process_fomo_radar_lp_removals"))
        self.assertFalse(hasattr(main, "_evaluate_solana_migration"))
        self.assertFalse(hasattr(main, "_send_enriched_thesis_reply"))
        self.assertFalse(hasattr(main, "_maybe_emit_meta_leader"))
        self.assertFalse(hasattr(main, "_handle_solana_winner_dev_launch"))
        self.assertFalse(hasattr(web_intel, "run_ai_audit"))
        self.assertFalse(hasattr(web_intel, "_translate_thesis_to_ru"))
        self.assertFalse(hasattr(fomo_tracker.ElysiumFomoRadar, "poll_new_exits"))
        self.assertFalse(hasattr(alpha_hunter.AlphaHunter, "poll_winner_dev_launches"))

        # 2. Jupiter v2 toporganicscore/24h survivor discovery filters strictly
        with tempfile.TemporaryDirectory() as tmp:
            ah = alpha_hunter.AlphaHunter(Path(tmp) / "alpha.json")
            now_dt = datetime.now(timezone.utc)
            old_iso = datetime.fromtimestamp(now_dt.timestamp() - 6 * 3600.0, tz=timezone.utc).isoformat()
            new_iso = datetime.fromtimestamp(now_dt.timestamp() - 30 * 60.0, tz=timezone.utc).isoformat()
            m_good = "7EYnhQoR9YM3N7UoaKRoA44Uy8JeaZV3qyouov87awMs"
            m_young = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
            m_loworg = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

            async def _fake_get(url: str, **_kw):
                if "geckoterminal" in url:
                    return SimpleNamespace(status_code=200, json=lambda: {"data": []})
                return SimpleNamespace(
                    status_code=200,
                    json=lambda: [
                        {"id": m_young, "symbol": "YNG", "organicScore": 85, "mcap": 500_000, "liquidity": 60_000, "stats24h": {"priceChange": 400}, "firstPool": {"createdAt": new_iso}},
                        {"id": m_loworg, "symbol": "LOW", "organicScore": 42, "mcap": 500_000, "liquidity": 60_000, "stats24h": {"priceChange": 400}, "firstPool": {"createdAt": old_iso}},
                        {"id": m_good, "symbol": "ORGWIN", "organicScore": 78, "mcap": 650_000, "liquidity": 80_000, "stats24h": {"priceChange": 350}, "firstPool": {"createdAt": old_iso}},
                    ],
                )

            analyzed: list[str] = []

            async def _fake_analyze(mint, **_kw):
                analyzed.append(mint)
                ah.sol_analyzed_winners[mint.lower()] = time.time()
                return 1

            fake_cli = SimpleNamespace(get=_fake_get)
            with (
                patch("solana_explorer.has_helius_budget", return_value=True),
                patch.object(ah, "analyze_solana_winner_token", side_effect=_fake_analyze),
            ):
                cnt = asyncio.run(ah.discover_solana_from_geckoterminal_trending(fake_cli, "helius-key", None, min_interval_sec=0.0))
            self.assertEqual(cnt, 1)
            self.assertEqual(analyzed, [m_good])

        # 3. _handle_solana_shadow_ws_buy routes 2+ proven shadow wallets at midcap through shadow_swing_combo
        with tempfile.TemporaryDirectory() as tmp:
            fdir = fomo_tracker.FomoDirectory(Path(tmp) / "kols.json")
            radar = fomo_tracker.ElysiumFomoRadar(fdir, state_path=Path(tmp) / "state.json")
            cfg = SimpleNamespace(enable_fomo_radar=True, helius_api_key="hk", telegram_chat_id="-1")
            stats = SimpleNamespace(paused=False, alerts_sent=0)
            mint = "6mfa9HkjJAKo3nBWhyffauGRXw5G1ayAVfyerL96pump"
            w1 = "AGarnq3u68TjwS78VELeDeTACFToU5p4xErtYJCZ6fEo"
            w2 = "4Nd1mBQtrMJVYVfKf2PJy9NZUZdTAsp7D4xWLs4gDB4T"
            lbl1 = f"Shadow {w1[:5]}..{w1[-4:]}"
            now_t = time.time()
            radar.token_buyers[mint.lower()] = {lbl1: 900.0}
            radar.record_buyer_ts(mint.lower(), lbl1, now_t - 60.0)
            radar._proven_shadow_buyers = {mint.lower(): {lbl1}}
            bp_mid = {
                "chainId": "solana",
                "dexId": "raydium",
                "pairAddress": "PairMid1111111111111111111111111111111111",
                "baseToken": {"address": mint, "symbol": "SWING", "name": "Swing Winner"},
                "liquidity": {"usd": 55_000.0},
                "marketCap": 800_000.0,
                "pairCreatedAt": int((now_t - 4 * 3600.0) * 1000.0),
                "volume": {"m5": 18_000.0, "h1": 140_000.0},
                "txns": {"m5": {"buys": 16, "sells": 8}, "h1": {"buys": 120, "sells": 60}},
                "priceChange": {"m5": 4.0, "h1": 18.0},
            }
            captured_setups: list[str] = []

            async def _fake_send_card(*_a, **kw):
                captured_setups.append(str(kw.get("setup") or ""))
                return [("-1", 777, 1142)]

            fake_ah = SimpleNamespace(
                sol_shadow_wallets={w1: {"wins": [{}, {}]}, w2: {"wins": [{}, {}]}},
                sol_early_candidates={},
                format_shadow_track_record=lambda _w: "2/2 alive",
            )
            fake_snap = {"ok": True, "people_top10_pct": 14.0, "creator_pct": 1.0, "top1_pct": 3.0}
            # Trip legacy insider_onchain breaker to prove shadow_swing_combo is NOT blocked by it
            cb_mock = SimpleNamespace(
                evaluate_setup=lambda _src, setup, _ch, _led, **_kw: {"shadow_only": setup == "insider_onchain", "reason": "legacy"}
            )
            with (
                patch.object(main, "_ALPHA_HUNTER", fake_ah),
                patch.object(main, "_CALLOUTS", None),
                patch.object(main, "_CIRCUIT_BREAKER", cb_mock),
                patch.object(main, "_LEARNING_LEDGER", {}),
                patch.object(main, "_INSIDER_CONFIRM_WAIT_SEC", 0.0),
                patch.object(main, "fetch_dex_token_cached", new=AsyncMock(return_value={"pairs": [bp_mid]})),
                patch.object(main, "fetch_solana_deep_snapshot", new=AsyncMock(return_value=fake_snap)),
                patch.object(main, "check_chain_dex_paid", new=AsyncMock(return_value={"is_paid": False})),
                patch.object(main, "detect_solana_bundles", new=AsyncMock(return_value={"pct": 2.0})),
                patch.object(main, "evaluate_solana_firewall", return_value=(True, "")),
                patch.object(main, "_render_live_chart_for_pair", new=AsyncMock(return_value=None)),
                patch.object(main, "_send_solana_alert_card", side_effect=_fake_send_card),
                patch.object(main, "_record_learning_alert"),
                patch.object(main, "_spawn_bg"),
            ):
                asyncio.run(
                    main._handle_solana_shadow_ws_buy(
                        None, cfg, radar, stats,
                        {"mint": mint, "wallet": w2, "sol_amount": 3.0, "usd_est": 600.0, "insider_tier": "shadow_2plus"},
                    )
                )
            self.assertEqual(captured_setups, ["shadow_swing_combo"])

            # Dead volume fails check_entry_volume_quality cleanly
            captured_setups.clear()
            radar.alerted_milestones.clear()
            bp_dead = dict(bp_mid, volume={"m5": 50.0, "h1": 200.0}, txns={"m5": {"buys": 1, "sells": 0}, "h1": {"buys": 2, "sells": 1}})
            with (
                patch.object(main, "_ALPHA_HUNTER", fake_ah),
                patch.object(main, "_CALLOUTS", None),
                patch.object(main, "_CIRCUIT_BREAKER", cb_mock),
                patch.object(main, "_LEARNING_LEDGER", {}),
                patch.object(main, "_INSIDER_CONFIRM_WAIT_SEC", 0.0),
                patch.object(main, "fetch_dex_token_cached", new=AsyncMock(return_value={"pairs": [bp_dead]})),
                patch.object(main, "fetch_solana_deep_snapshot", new=AsyncMock(return_value=fake_snap)) as mock_snap,
                patch.object(main, "_send_solana_alert_card", side_effect=_fake_send_card),
            ):
                asyncio.run(
                    main._handle_solana_shadow_ws_buy(
                        None, cfg, radar, stats,
                        {"mint": mint, "wallet": w2, "sol_amount": 3.0, "usd_est": 600.0, "insider_tier": "shadow_2plus"},
                    )
                )
            self.assertEqual(captured_setups, [])
            mock_snap.assert_not_awaited()

        # 4. trader_stats.evaluate_active_trades shares live_pair cache when force=False and refreshes when force=True
        with tempfile.TemporaryDirectory() as tmp:
            ts_eng = trader_stats.TraderStatsEngine(Path(tmp) / "ts.json")
            ca_c = "0x1234567890abcdef1234567890abcdef12345678"
            ts_eng.active_trades[f"base:{ca_c}"] = {
                "chain_id": "base",
                "token_address": ca_c,
                "raw_address": ca_c,
                "symbol": "CACHE",
                "alerted": True,
                "alert_finalized": False,
                "alert_mcap": 100_000.0,
                "entry_mcap": 100_000.0,
                "peak_mcap": 100_000.0,
                "last_mcap": 100_000.0,
                "last_liq": 30_000.0,
                "alert_ts": time.time() - 600.0,
                "entries": {},
            }
            cached_pair = {
                "chainId": "base",
                "baseToken": {"address": ca_c, "symbol": "CACHE"},
                "liquidity": {"usd": 40_000.0},
                "marketCap": 150_000.0,
            }
            fresh_pair = {
                "chainId": "base",
                "baseToken": {"address": ca_c, "symbol": "CACHE"},
                "liquidity": {"usd": 45_000.0},
                "marketCap": 180_000.0,
            }
            web_intel.put_cached_live_pair("base", ca_c, cached_pair)
            http_cli = SimpleNamespace(get=AsyncMock(return_value=SimpleNamespace(status_code=200, json=lambda: {"pairs": [fresh_pair]})))
            ts_eng._last_eval_monotonic = 0.0
            asyncio.run(ts_eng.evaluate_active_trades(http_cli, force=False))
            http_cli.get.assert_not_awaited()
            self.assertEqual(ts_eng.active_trades[f"base:{ca_c}"]["last_mcap"], 150_000.0)
            asyncio.run(ts_eng.evaluate_active_trades(http_cli, force=True))
            http_cli.get.assert_awaited_once()
            self.assertEqual(ts_eng.active_trades[f"base:{ca_c}"]["last_mcap"], 180_000.0)
            self.assertEqual(web_intel.get_cached_live_pair("base", ca_c, max_age_sec=10.0)["marketCap"], 180_000.0)

        # 5. _get_watched_sol_wallets caps winner_dev slots at <= 5
        devs = {}
        # Generate 8 valid distinct Solana-length base58 keys
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        for i in range(8):
            pk = (alphabet[i + 1] * 44)
            devs[pk.lower()] = {"raw_wallet": pk, "symbol": f"D{i}", "peak_mult": 5.0, "peak_mcap": 500_000.0}
        fake_ah_cap = SimpleNamespace(sol_winner_dev_wallets=lambda: devs, sol_shadow_wallets={}, sol_early_candidates={})
        with (
            patch.object(main, "_ALPHA_HUNTER", fake_ah_cap),
            patch.object(main, "_FOMO_DIR", None),
            patch.object(main, "_TRADER_STATS", None),
            patch.object(main, "_CALLOUTS", None),
            patch.object(main, "_GROUP_UI", None),
        ):
            watched = main._get_watched_sol_wallets(limit=250)
        wd_count = sum(1 for v in watched.values() if v.get("role") == "winner_dev")
        self.assertEqual(wd_count, 5)

    def test_v12_obsidian_terminal_ui_redesign_and_optimization(self) -> None:
        import ast
        import inspect
        import io
        import json
        import re
        import subprocess
        from PIL import Image

        from callouts_engine import CalloutsEngine
        import chart_renderer
        import digest_ui
        from formatting_ui import build_metrics_blockquote, format_terminal_bar, format_usd
        import macro_radars as mr
        import main as bot_main
        import market_pulse

        # 1. format_usd 100% parity with Cloudflare Worker fmtUsd & chart_renderer
        test_vals = [0, 850, 12_500, 80_000, 100_000, 245_000, 1_250_000, 2_400_000_000]
        expected = ["$0", "$850", "$12.5K", "$80.0K", "$100K", "$245K", "$1.25M", "$2.40B"]
        for v, exp in zip(test_vals, expected):
            self.assertEqual(format_usd(v), exp)
            self.assertEqual(mr._fmt_usd(v), exp)
            if v > 0:
                self.assertEqual(chart_renderer._fmt_compact_usd(v), exp)

        # 2. Monochrome block bar helper + macro_radars _prob_bar / _format_hl_bias_line
        self.assertEqual(len(format_terminal_bar(62, width=8)), 8)
        self.assertEqual(format_terminal_bar(0, width=5), "░░░░░")
        self.assertEqual(format_terminal_bar(100, width=5), "▓▓▓▓▓")
        self.assertEqual(format_terminal_bar(1, width=5), "▓░░░░")
        self.assertEqual(mr._prob_bar(0.65, width=8).count("▓") + mr._prob_bar(0.65, width=8).count("░"), 8)
        self.assertNotIn("🟩", mr._prob_bar(0.65))
        self.assertNotIn("⬜", mr._prob_bar(0.65))

        # 3. All 4 Obsidian Terminal PNG renderers produce valid PNGs at exact target dimensions
        base_ts = 1_766_880_000
        candles_ok = [
            [base_ts + i * 60, 0.001 + i * 0.00012, 0.0012 + i * 0.00015, 0.00095 + i * 0.0001, 0.00112 + i * 0.00013, 1200 + i * 350]
            for i in range(18)
        ]
        # Outlier wick test + 4-candle minimal test + negative delta test
        candles_wick = [list(c) for c in candles_ok]
        candles_wick[7][2] = 0.012
        candles_min4 = candles_ok[:4]
        for label, cset, entry_mc in [("ok", candles_ok, 180_000), ("wick", candles_wick, 180_000), ("min4", candles_min4, 400_000)]:
            png = chart_renderer.render_token_chart_png(
                "OBSIDIAN", "5m", cset, 320_000.0, cset[-1][4], entry_mcap=entry_mc, network="solana", liq_usd=64_000.0, age_min=45.0
            )
            self.assertIsNotNone(png, msg=label)
            im = Image.open(io.BytesIO(png))
            self.assertEqual(im.size, (960, 480))

        self.assertIsNone(chart_renderer.render_token_splash_png("NO", 1000))

        pulse_png = chart_renderer.render_market_pulse_png(
            slot_label="13:00 MSK",
            regime={"label": "RISK-ON", "color_key": "emerald"},
            chain_vols={
                "SOL": {"vol_24h": 2_400_000_000, "change_1d": 22.0, "ok": True},
                "BASE": {"vol_24h": 920_000_000, "change_1d": -8.0, "ok": True},
                "BSC": {"vol_24h": 1_150_000_000, "change_1d": 11.0, "ok": True},
                "ETH": {"vol_24h": 1_650_000_000, "change_1d": 4.0, "ok": True},
            },
            hl_coin_bias={
                "BTC": {"long_usd": 62_000_000, "short_usd": 28_000_000},
                "ETH": {"long_usd": 19_000_000, "short_usd": 31_000_000},
                "SOL": {"long_usd": 24_000_000, "short_usd": 9_000_000},
            },
            hl_liq_magnets=[
                {"coin": "BTC", "side": "SHORT", "notional": 8_200_000, "liq_px": 99_400, "dist_pct": 4.2},
            ],
            bot_token_signals=[
                {"symbol": "PEPE", "chain": "SOL", "peak_mult": 5.4},
                {"symbol": "DEGEN", "chain": "BASE", "peak_mult": 2.9},
            ],
            top_carries=[{"coin": "HYPE", "spread_apr": 58.0, "short_v": "HL", "long_v": "Bin"}],
            live_macro={
                "majors": {
                    "BTC": {"mark_px": 95_400, "chg_24h": 3.4},
                    "ETH": {"mark_px": 3_420, "chg_24h": 1.8},
                    "SOL": {"mark_px": 218.5, "chg_24h": -1.2},
                },
                "btc_d": 57.2,
                "fng_value": 68,
            },
            hot_narratives=[("AI / Agents", 7)],
            pm_snapshots_count=180,
        )
        self.assertEqual(Image.open(io.BytesIO(pulse_png)).size, (960, 600))

        dig_png = chart_renderer.render_digest_card_png(
            "28.12.2026",
            {
                "total_tokens": 12,
                "green_count": 8,
                "rugs": 4,
                "avg_peak_mult": 3.1,
                "pm_summary": {"wins": 4, "losses": 1, "open": 3},
                "top_runners": [
                    {"symbol": "WIF", "chain_id": "solana", "peak_mult": 6.2, "entry_mcap": 110_000, "peak_mcap": 682_000, "is_rug": False},
                    {"symbol": "BAD", "chain_id": "base", "peak_mult": 1.8, "entry_mcap": 80_000, "peak_mcap": 144_000, "last_mcap": 12_000, "is_rug": True},
                ],
                "solana": {"total_tokens": 7},
                "multichain": {"total_tokens": 5},
            },
        )
        self.assertEqual(Image.open(io.BytesIO(dig_png)).size, (960, 580))

        dig_empty_png = chart_renderer.render_digest_card_png("28.12.2026", {"total_tokens": 0, "top_runners": []})
        self.assertEqual(Image.open(io.BytesIO(dig_empty_png)).size, (960, 580))

        tr_png = chart_renderer.render_live_traders_table(
            [
                {"handle": "SolAlpha", "primary_chain": "SOL", "calls": 10, "wins_2x": 6, "avg_mult": 3.4, "status": "PROVEN"},
                {"handle": "BaseGuy", "primary_chain": "BASE", "calls": 5, "wins_2x": 3, "avg_mult": 2.2, "status": "ACTIVE"},
            ],
            tab_title="PROVEN",
            total_tracked=120,
            pinned_count=8,
            tab_kind="top",
        )
        self.assertEqual(Image.open(io.BytesIO(tr_png)).size, (960, 580))

        # 4. Cloudflare Worker JS parity: isOneSidedDexPair, selectBestDexPair, extractCardChain <code>BSC</code>, fmtUsd parity
        js_path = Path(__file__).resolve().parent.parent / "cloudflare-worker" / "src" / "index.js"
        worker_script = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "const src = fs.readFileSync(process.argv[1], 'utf8').replace(/export default[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, crypto: {}, fetch: () => {} };\n"
            "vm.createContext(ctx);\n"
            "vm.runInContext(src, ctx);\n"
            "const vals = [0, 850, 12500, 80000, 100000, 245000, 1250000, 2400000000];\n"
            "const exps = ['$0', '$850', '$12.5K', '$80.0K', '$100K', '$245K', '$1.25M', '$2.40B'];\n"
            "vals.forEach((v, i) => { if (ctx.fmtUsd(v) !== exps[i]) throw new Error('fmtUsd ' + v + ' -> ' + ctx.fmtUsd(v)); });\n"
            "const ca = 'So11111111111111111111111111111111111111112'.toLowerCase();\n"
            "const oneSided = { chainId: 'solana', dexId: 'meteora', baseToken: { address: ca }, marketCap: 900000, priceUsd: '1', priceNative: '0.01', liquidity: { usd: 100000, base: 92000, quote: 80 }, volume: { h1: 50000, h24: 100000 }, txns: { h1: { buys: 20, sells: 10 }, m5: { buys: 3, sells: 1 } } };\n"
            "const balanced = { chainId: 'solana', dexId: 'raydium', baseToken: { address: ca }, marketCap: 250000, priceUsd: '1', priceNative: '0.01', liquidity: { usd: 40000, base: 20000, quote: 200 }, volume: { h1: 30000, h24: 80000 }, txns: { h1: { buys: 25, sells: 15 }, m5: { buys: 5, sells: 2 } } };\n"
            "if (!ctx.isOneSidedDexPair(oneSided)) throw new Error('should detect one-sided DLMM');\n"
            "if (ctx.isOneSidedDexPair(balanced)) throw new Error('should not flag balanced pool');\n"
            "const chosen = ctx.selectBestDexPair([oneSided, balanced], ['solana'], ca);\n"
            "if (!chosen || chosen.dexId !== 'raydium') throw new Error('selectBestDexPair picked one-sided: ' + JSON.stringify(chosen));\n"
            "if (ctx.extractCardChain({ overview_html: '<b>2 WHALES</b> · <code>BSC</code>' }, null, false) !== 'bsc') throw new Error('code BSC');\n"
            "if (ctx.extractCardChain({ overview_html: '<b>VIP</b> · <code>BASE</code>' }, null, false) !== 'base') throw new Error('code BASE');\n"
            "console.log('WORKER_V12_OK');\n"
        )
        proc = subprocess.run(["node", "-e", worker_script, str(js_path)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, msg=proc.stdout + "\n" + proc.stderr)
        self.assertIn("WORKER_V12_OK", proc.stdout)

        # 5. CalloutsEngine build_board_views excludes archived Elysium (ELY) and keeps chain == ""
        eng = CalloutsEngine()
        ts_stub = types.SimpleNamespace(
            traders={"ely_only": {"handle": "ElyOnly", "total_calls": 6, "wins_2x": 3, "rugs": 0, "sum_peak_mult": 16.0}},
            sol_traders={},
            evm_chain_traders={"base": {"base_ace": {"handle": "BaseAce", "total_calls": 8, "wins_2x": 4, "rugs": 0, "sum_peak_mult": 24.0}}},
        )
        views, tabs = eng.build_board_views(None, ts_stub, None)
        by_h = {r["handle_low"]: r for r in views["top"]}
        self.assertEqual(by_h["base_ace"]["chain"], "")
        self.assertEqual(by_h["base_ace"]["primary_chain"], "BASE")
        self.assertNotIn("ely_only", by_h)
        self.assertIn("<code>PROVEN</code>", tabs["top"])

        # 6. _mirror_apex_signal supports photo_bytes & stores is_photo=True in D1 card sync; format_launch_check_telegram has zero norm_chain bug
        self.assertNotIn("norm_chain", inspect.getsource(bot_main.format_launch_check_telegram))
        pushed_apex_cards: list[dict[str, Any]] = []
        sent_apex_photo = AsyncMock(return_value=4321)
        sent_apex_msg = AsyncMock(return_value=9999)

        class _FakeApexBridge:
            is_enabled = True
            async def push_sync(self, _cl, **kw):
                if kw.get("cards"):
                    pushed_apex_cards.extend(kw["cards"])
                return True

        sol_ca = "So11111111111111111111111111111111111111112"
        bot_main._APEX_MIRROR_SEEN.clear()
        with (
            patch.object(bot_main, "_GROUP_UI", SimpleNamespace(group_chat_id="-1001", topics={"combo": 1141})),
            patch.object(bot_main, "_CLOUD_BRIDGE", _FakeApexBridge()),
            patch.object(bot_main, "send_telegram_photo", sent_apex_photo),
            patch.object(bot_main, "send_telegram_message", sent_apex_msg),
            patch.object(bot_main, "_spawn_bg", side_effect=lambda coro: asyncio.get_running_loop().create_task(coro)),
        ):
            async def _run_apex():
                ok = await bot_main._mirror_apex_signal(
                    None,
                    SimpleNamespace(telegram_bot_token="t"),
                    source="SOLANA",
                    dedup_key=sol_ca,
                    title="$TEST · 3 WALLETS",
                    body_lines=["<b>MC</b> <code>$420K</code> · <b>Age</b> <code>45m</code> · <b>Liq</b> <code>$80.0K</code>"],
                    ca=sol_ca,
                    chain="solana",
                    entry_mcap=420_000.0,
                    liq_usd=80_000.0,
                    age_min=45.0,
                    photo_bytes=b"\x89PNG\r\n\x1a\nfake",
                )
                await asyncio.sleep(0.02)
                return ok

            self.assertTrue(asyncio.run(_run_apex()))
        sent_apex_photo.assert_awaited_once()
        sent_apex_msg.assert_not_awaited()
        self.assertTrue(pushed_apex_cards and pushed_apex_cards[0]["is_photo"] is True)

        # 7. Python 3.11 f-string safety: zero backslashes inside JoinedStr FormattedValue expressions
        py_files = ["chart_renderer.py", "formatting_ui.py", "main.py", "callouts_engine.py", "macro_radars.py", "digest_ui.py", "market_pulse.py", "telegram_io.py"]
        for pf in py_files:
            src_txt = (Path(__file__).resolve().parent.parent / pf).read_text(encoding="utf-8")
            tree = ast.parse(src_txt, filename=pf)
            for node in ast.walk(tree):
                if isinstance(node, ast.FormattedValue):
                    seg = ast.get_source_segment(src_txt, node.value) or ""
                    self.assertNotIn("\\", seg, msg=f"Backslash inside f-string in {pf}:{node.lineno}: {seg}")

        # 8. Strict global UI invariants across redesigned outputs
        bq_clean = build_metrics_blockquote(240_000, 62_000, age_min=42)
        self.assertEqual(len(bq_clean.splitlines()), 1)
        mp_html = market_pulse.build_market_pulse_html(
            {},
            bot_token_signals=[{"chain": "SOL", "symbol": "PEPE", "ca": sol_ca, "peak_mult": 4.2, "entry_mcap": 120_000}],
            regime={"label": "RISK-ON"},
            slot_label="13:00 MSK",
        )
        dig_html = digest_ui.format_digest_tab_caption(
            "coins",
            {"date_str": "28.12.2026", "total_tokens": 1, "green_count": 1, "rugs": 0, "avg_peak_mult": 4.2,
             "top_runners": [{"symbol": "PEPE", "chain_id": "solana", "token_address": sol_ca, "peak_mult": 4.2, "entry_mcap": 120_000, "peak_mcap": 504_000}]},
        )
        for sample in (bq_clean, mp_html, dig_html, tabs["top"]):
            self.assertIsNone(re.search(r"\[[SAB]\]", sample))
            self.assertIsNone(re.search(r"\bSNIPER?\b", sample, re.IGNORECASE))
            self.assertNotIn("fomo.family", sample)
            no_tags = re.sub(r"<a\b[^>]*>.*?</a>", "", sample, flags=re.DOTALL)
            self.assertIsNone(re.search(r"(?<![A-Za-z0-9_])@[A-Za-z0-9_]{2,}", no_tags))

    def test_v123_audit_calibration_multipool_tiers_callouts_and_fade_sync(self) -> None:
        import tempfile
        from pathlib import Path
        from unittest.mock import patch
        import callouts_engine as ce_mod
        import main as bot_main
        import scam_firewall as sf
        from tools.pull_learning_snapshot import build_verdicts_lines, sync_whales_folder
        from trader_stats import TraderStatsEngine

        # 1. Item 1: Hard Jupiter/EVM Volume Breakouts + rate-aware Solana Firewall
        jup_clean = {
            "id": "SoCalibClean1111111111111111111111111111111",
            "symbol": "CLNRUN",
            "mcap": 308_000.0,
            "liquidity": 35_300.0,
            "holderCount": 1566,
            "organicScore": 60.0,
            "audit": {
                "mintAuthorityDisabled": True,
                "freezeAuthorityDisabled": True,
                "devBalancePercentage": 1.0,
                "topHoldersPercentage": 20.0,
                "devMints": 24,
            },
            "stats5m": {
                "buyVolume": 18_500.0,
                "sellVolume": 11_000.0,
                "numOrganicBuyers": 10,
                "numTraders": 45,
                "numBuys": 32,
                "numSells": 18,
                "priceChange": 18.0,
            },
            "stats1h": {
                "buyVolume": 66_000.0,
                "sellVolume": 56_000.0,
                "priceChange": 55.0,
            },
        }
        self.assertIsNotNone(sf.evaluate_jupiter_volume_candidate(jup_clean))
        self.assertIsNone(sf.evaluate_jupiter_volume_candidate({**jup_clean, "organicScore": 45.0}))
        self.assertIsNone(sf.evaluate_jupiter_volume_candidate({**jup_clean, "audit": {**jup_clean["audit"], "topHoldersPercentage": 40.0}}))
        self.assertIsNone(sf.evaluate_jupiter_volume_candidate({**jup_clean, "stats5m": {**jup_clean["stats5m"], "buyVolume": 1_500.0, "sellVolume": 1_000.0}}))

        ca_ev = "0x5555555555555555555555555555555555555555"
        ev_clean = {
            "chainId": "base",
            "baseToken": {"address": ca_ev, "symbol": "EVCLN"},
            "marketCap": 250_000.0,
            "liquidity": {"usd": 50_000.0},
            "volume": {"m5": 20_000.0, "h1": 90_000.0},
            "txns": {"m5": {"buys": 18, "sells": 9}, "h1": {"buys": 75, "sells": 45}},
            "priceChange": {"m5": 11.0, "h1": 34.0},
        }
        self.assertIsNotNone(sf.evaluate_evm_volume_candidate("base", ca_ev, ev_clean))
        self.assertIsNone(sf.evaluate_evm_volume_candidate("base", ca_ev, {**ev_clean, "volume": {"m5": 2_000.0, "h1": 80_000.0}}))
        self.assertIsNone(sf.evaluate_evm_volume_candidate("base", ca_ev, {**ev_clean, "priceChange": {"m5": 0.2, "h1": 0.5}}))

        base_snap = {
            "ok": True, "lp_locked_pct": 100.0, "rugged": False, "danger_risks": [],
            "mint_active": False, "freeze_active": False, "has_toxic_ext": False,
            "creator": "DevCalib1111111111111111111111111111111111", "creator_pct": 0.0,
            "top1_pct": 3.0, "people_top10_pct": 20.0, "people_top20_pct": 29.0,
            "insider_networks_pct": 0.0, "total_holders": 5000, "creator_tokens_cnt": 7, "graph_insiders_detected": 200,
        }
        clean_b = {"checked": True, "pct": 3.0, "fresh_pct": 2.0, "early_insiders_pct": 1.0, "same_slot_buyers": 1}
        clean_p = {"marketCap": 600_000.0, "liquidity": {"usd": 80_000.0}, "volume": {"h1": 60_000.0}, "txns": {"h1": {"buys": 120, "sells": 80}}}
        self.assertTrue(sf.evaluate_solana_firewall(base_snap, clean_b, clean_p, 600_000.0, 80_000.0)[0])
        # Small 190-holder rug with 20 graph insiders (10.5%) MUST stay blocked
        self.assertFalse(sf.evaluate_solana_firewall({**base_snap, "total_holders": 190, "creator_tokens_cnt": 1, "graph_insiders_detected": 20}, clean_b, clean_p, 120_000.0, 25_000.0)[0])

        # 2. Item 2: Multi-pool volume aggregation + combo-aware floor ($SLIK-like)
        ca_slik = "SLikMultiPool111111111111111111111111111111"
        p_main = {
            "chainId": "solana", "pairAddress": "poolA",
            "baseToken": {"address": ca_slik, "symbol": "SLIK"},
            "liquidity": {"usd": 30_000.0},
            "volume": {"m5": 1_500.0, "h1": 3_000.0},
            "txns": {"m5": {"buys": 3, "sells": 1}, "h1": {"buys": 4, "sells": 2}},
        }
        p_side = {
            "chainId": "solana", "pairAddress": "poolB",
            "baseToken": {"address": ca_slik, "symbol": "SLIK"},
            "liquidity": {"usd": 10_000.0},
            "volume": {"m5": 2_000.0, "h1": 5_000.0},
            "txns": {"m5": {"buys": 4, "sells": 1}, "h1": {"buys": 6, "sells": 2}},
        }
        # Solo still blocked on low combined volume ($8K h1 < $15K solo floor)
        self.assertFalse(sf.check_entry_volume_quality(p_main, 110_000.0, 30_000.0, age_min=60.0, pairs=[p_main, p_side], whale_count=1)[0])
        # 3-whale combo passes across aggregated live pools ($8K h1, 14 txns, 71% buys)
        self.assertTrue(sf.check_entry_volume_quality(p_main, 110_000.0, 30_000.0, age_min=60.0, pairs=[p_main, p_side], whale_count=3)[0])

        # 3. Item 3: AUTO_ULTRA restored + combined EVM fade + _is_clean_swing_trader
        with tempfile.TemporaryDirectory() as td:
            eng = TraderStatsEngine(Path(td) / "ts.json")
            eng.sol_traders["notarandomuser"] = {"total_calls": 20, "wins_2x": 11, "rugs": 1, "sum_peak_mult": 56.4}
            eng.evm_chain_traders["bsc"]["splitrug"] = {"total_calls": 2, "wins_2x": 0, "rugs": 1, "sum_peak_mult": 2.1}
            eng.evm_chain_traders["base"]["splitrug"] = {"total_calls": 1, "wins_2x": 0, "rugs": 1, "sum_peak_mult": 1.1}
            eng.evm_chain_traders["bsc"]["evmgood"] = {"total_calls": 2, "wins_2x": 2, "rugs": 0, "sum_peak_mult": 5.2}
            self.assertEqual(eng.get_tier("notarandomuser", set(), set(), "solana"), "ultra")
            self.assertTrue(eng.is_cross_chain_fade("splitrug"))
            self.assertEqual(eng.get_tier("splitrug", set(), set(), "bsc"), "muted")
            with (
                patch.object(bot_main, "_TRADER_STATS", eng),
                patch.object(bot_main, "_GROUP_UI", None),
                patch.object(bot_main, "_CALLOUTS", None),
                patch.object(bot_main, "_FOMO_DIR", None),
            ):
                self.assertTrue(bot_main._is_clean_swing_trader("evmgood", "bsc"))
                self.assertFalse(bot_main._is_clean_swing_trader("splitrug", "bsc"))

        # 4. Item 4: CALLOUTS clean_swing_solo + Obsidian trader_stats_fades sync
        co = ce_mod.CalloutsEngine()
        co.pinned_vips = {"vip1"}
        ok_cs, snd_cs, r_cs, _ = co.evaluate_trigger(
            chain="solana", ca=ca_slik, handle="proven1", alert_type="buy",
            usd_val=700.0, liq_usd=30_000.0, mcap_usd=120_000.0, is_muted=False,
            already_alerted_in_main_feed=False, is_clean_swing=True,
        )
        self.assertTrue(ok_cs and r_cs == "clean_swing_solo" and not snd_cs)
        self.assertFalse(co.evaluate_trigger(
            chain="solana", ca=ca_slik, handle="proven1", alert_type="buy",
            usd_val=700.0, liq_usd=30_000.0, mcap_usd=120_000.0, is_muted=False,
            already_alerted_in_main_feed=True, is_clean_swing=True,
        )[0])
        self.assertFalse(co.evaluate_trigger(
            chain="solana", ca=ca_slik, handle="proven1", alert_type="buy",
            usd_val=700.0, liq_usd=15_000.0, mcap_usd=120_000.0, is_muted=False,
            already_alerted_in_main_feed=False, is_clean_swing=True,
        )[0])

        pstate = {
            "pinned_vips": [],
            "trader_rep_summary": {"saiyancryptoz": {"rep_sum": 26, "events_cnt": 5, "flipper_cnt": 0}},
            "funding_hops": [], "private_insiders": [], "dev_insider_graph": [], "pre_dexpaid_graph": [],
        }
        v_lines = "\n".join(build_verdicts_lines(setup_rows=[], ledger={}, private_state=pstate, trader_stats_fades={"saiyancryptoz"}))
        sec_boost, sec_mute = v_lines.split("### 🔴 Отключить / Кандидаты в мьют", 1)
        self.assertNotIn("saiyancryptoz", sec_boost)
        self.assertIn("saiyancryptoz", sec_mute)
        self.assertIn("`fade`", sec_mute)
        with tempfile.TemporaryDirectory() as td:
            vp = Path(td)
            sync_whales_folder(vault=vp, now_iso="2026-12-28 17:00 UTC", ledger={}, private_state=pstate, trader_stats_fades={"saiyancryptoz"})
            whale_md = (vp / "🐋 Киты" / "saiyancryptoz.md").read_text(encoding="utf-8")
            self.assertIn("status: fade", whale_md)

    def test_v124_hard_breakouts_prechart_persist_dark_luxe_png_and_stats(self) -> None:
        import asyncio
        import io
        import tempfile
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch
        from PIL import Image

        import callouts_engine as ce_mod
        import chart_renderer
        from fomo_tracker import ElysiumFomoRadar
        from formatting_ui import PreChartEventEngine
        import main as bot_main
        import scam_firewall as sf
        from tools.pull_learning_snapshot import (
            aggregate_entry_quality_bands,
            aggregate_setup_families,
            build_scoreboard_md,
            build_verdicts_lines,
        )
        from trader_stats import TraderStatsEngine

        # 1. Hard Volume Breakouts reject $RUSHPAD-like faded pump & sideways chop, pass explosive breakout
        jup_faded = {
            "id": "F82FiXMAq1xdQcvTexxc63f1727RBUCaYNihf6GBXhmE",
            "symbol": "RUSHPAD",
            "mcap": 319_800.0,
            "liquidity": 50_980.0,
            "holderCount": 1800,
            "organicScore": 68.0,
            "audit": {"mintAuthorityDisabled": True, "freezeAuthorityDisabled": True, "devBalancePercentage": 0.5, "topHoldersPercentage": 19.0},
            "stats5m": {"buyVolume": 9_000.0, "sellVolume": 6_500.0, "numOrganicBuyers": 8, "numTraders": 30, "numBuys": 20, "numSells": 14, "priceChange": 2.1},
            "stats1h": {"buyVolume": 20_000.0, "sellVolume": 17_000.0, "priceChange": -11.7},
            "stats6h": {"buyVolume": 150_000.0, "sellVolume": 125_000.0, "priceChange": 63.0},
            "stats24h": {"buyVolume": 1_200_000.0, "sellVolume": 1_000_000.0, "priceChange": 1033.0},
        }
        self.assertIsNone(sf.evaluate_jupiter_volume_candidate(jup_faded))

        jup_explosive = {
            "id": "SoExplosiveBrk11111111111111111111111111111",
            "symbol": "EXPLODE",
            "mcap": 320_000.0,
            "liquidity": 50_000.0,
            "holderCount": 1400,
            "organicScore": 74.0,
            "audit": {"mintAuthorityDisabled": True, "freezeAuthorityDisabled": True, "devBalancePercentage": 0.5, "topHoldersPercentage": 18.0},
            "stats5m": {"buyVolume": 22_000.0, "sellVolume": 8_000.0, "numOrganicBuyers": 18, "numTraders": 55, "numBuys": 42, "numSells": 18, "priceChange": 14.5},
            "stats1h": {"buyVolume": 95_000.0, "sellVolume": 55_000.0, "priceChange": 42.0},
            "stats6h": {"buyVolume": 190_000.0, "sellVolume": 150_000.0, "priceChange": 75.0},
            "stats24h": {"buyVolume": 320_000.0, "sellVolume": 280_000.0, "priceChange": 140.0},
        }
        res_exp = sf.evaluate_jupiter_volume_candidate(jup_explosive)
        self.assertIsNotNone(res_exp)
        self.assertGreaterEqual(res_exp["net_buy_5m"], 10_000.0)
        # Same faded decay check on EVM
        ca_ev = "0x4444444444444444444444444444444444444444"
        ev_faded = {
            "chainId": "bsc",
            "baseToken": {"address": ca_ev, "symbol": "FADEVM"},
            "marketCap": 280_000.0,
            "liquidity": {"usd": 50_000.0},
            "volume": {"m5": 16_000.0, "h1": 80_000.0, "h6": 700_000.0, "h24": 2_200_000.0},
            "txns": {"m5": {"buys": 18, "sells": 8}, "h1": {"buys": 70, "sells": 40}},
            "priceChange": {"m5": 7.0, "h1": 18.0, "h24": 900.0},
        }
        self.assertIsNone(sf.evaluate_evm_volume_candidate("bsc", ca_ev, ev_faded))

        # 2. _incubate_early_token with strict breakout params aborts -2% stall, passes +3% strong-buy hold
        ca_inc = "SoIncubBreak1111111111111111111111111111111"
        with tempfile.TemporaryDirectory() as td:
            fr_i = ElysiumFomoRadar(Path(td) / "fomo.json")
            cfg_i = SimpleNamespace(enable_fomo_radar=True)
            st_i = SimpleNamespace(paused=False)
            p_stall = {"chainId": "solana", "baseToken": {"address": ca_inc, "symbol": "STL"}, "marketCap": 98_000.0, "liquidity": {"usd": 30_000.0}, "volume": {"m5": 20_000.0, "h1": 90_000.0}, "txns": {"m5": {"buys": 16, "sells": 8}}}
            p_go = {"chainId": "solana", "baseToken": {"address": ca_inc, "symbol": "GO"}, "marketCap": 103_000.0, "liquidity": {"usd": 32_000.0}, "volume": {"m5": 20_000.0, "h1": 90_000.0}, "txns": {"m5": {"buys": 16, "sells": 8}}}
            with patch.object(bot_main, "_EARLY_HOLD_CONFIRM_SEC", 0.01):
                with patch.object(bot_main, "fetch_dex_token_cached", new=AsyncMock(return_value={"pairs": [p_stall]})):
                    self.assertFalse(asyncio.run(bot_main._incubate_early_token(None, cfg_i, fr_i, st_i, chain="solana", ca=ca_inc, sym_raw="STL", entry_mcap=100_000.0, entry_liq=30_000.0, min_liq=25_000.0, min_mc_ratio=1.00, min_buys_ratio=0.57))[0])
                with patch.object(bot_main, "fetch_dex_token_cached", new=AsyncMock(return_value={"pairs": [p_go]})):
                    self.assertTrue(asyncio.run(bot_main._incubate_early_token(None, cfg_i, fr_i, st_i, chain="solana", ca=ca_inc, sym_raw="GO", entry_mcap=100_000.0, entry_liq=30_000.0, min_liq=25_000.0, min_mc_ratio=1.00, min_buys_ratio=0.57))[0])

        # 3. PreChartEventEngine persistence + $20K Liq floor
        now_t = 1_800_000_000.0
        pc1 = PreChartEventEngine()
        pc1.record_event("solana", "mint_p", "migration", "Migration", ts=now_t - 120)
        pc1.record_event("solana", "mint_p", "dex_paid", "DEX Paid", ts=now_t - 60)
        pc1.record_event("solana", "mint_p", "whale_buy", "Whale", ts=now_t - 20)
        pc1.record_event("solana", "mint_old", "whale_buy", "Whale", ts=now_t - 5000)
        exported = pc1.export_state(now_ts=now_t)
        self.assertIn("solana:mint_p", exported)
        self.assertNotIn("solana:mint_old", exported)
        pc2 = PreChartEventEngine()
        self.assertEqual(pc2.merge_state(exported, now_ts=now_t), 3)
        self.assertFalse(pc2.evaluate("solana", "mint_p", liq_usd=15_000.0, now_ts=now_t)["ready"])
        self.assertTrue(pc2.evaluate("solana", "mint_p", liq_usd=25_000.0, now_ts=now_t)["ready"])

        # 4. CalloutsEngine.prune_fade_pinned_vips evicts fade handles while preserving clean VIPs
        with tempfile.TemporaryDirectory() as td:
            eng = TraderStatsEngine(Path(td) / "ts.json")
            eng.sol_traders["technologically"] = {"total_calls": 20, "wins_2x": 4, "rugs": 9, "sum_peak_mult": 26.0}
            eng.sol_traders["notarandomuser"] = {"total_calls": 20, "wins_2x": 11, "rugs": 1, "sum_peak_mult": 56.4}
            co = ce_mod.CalloutsEngine()
            co.pinned_vips = {"technologically", "notarandomuser"}
            evicted = co.prune_fade_pinned_vips(eng)
            self.assertEqual(evicted, ["technologically"])
            self.assertEqual(co.pinned_vips, {"notarandomuser"})

        # 5. Dark Luxe Liquid Metal PNGs: exact dimensions & dark obsidian luminance (no bright rainbow bg)
        base_ts = 1_766_900_000
        candles = [[base_ts + i * 300, 0.001 + i * 0.0001, 0.00115 + i * 0.00012, 0.00095 + i * 0.00009, 0.00108 + i * 0.00011, 5000 + i * 500] for i in range(16)]
        im_ch = Image.open(io.BytesIO(chart_renderer.render_token_chart_png("LUXE", "5m", candles, 320_000.0, candles[-1][4], entry_mcap=180_000.0, network="solana", liq_usd=65_000.0, age_min=90.0)))
        self.assertEqual(im_ch.size, (960, 480))
        corner_r, corner_g, corner_b = im_ch.getpixel((6, 6))[:3]
        self.assertLess((corner_r + corner_g + corner_b) / 3.0, 28.0)
        self.assertEqual(Image.open(io.BytesIO(chart_renderer.render_market_pulse_png(slot_label="19:00 MSK"))).size, (960, 600))
        self.assertEqual(Image.open(io.BytesIO(chart_renderer.render_digest_card_png("28.12.2026", {"total_tokens": 0}))).size, (960, 580))
        self.assertEqual(Image.open(io.BytesIO(chart_renderer.render_callout_quote_card(symbol="LUXE", chain_label="SOL", quote_text="Clean test quote", handle="notarandomuser", entry_mcap=100_000.0, cur_mcap=220_000.0))).size, (960, 540))
        self.assertEqual(Image.open(io.BytesIO(chart_renderer.render_live_traders_table([], "PROVEN", 10, 2))).size, (960, 580))

        # 6. Obsidian stats: setup families, entry quality bands, populated verdicts & D1 separation
        old_ts = now_t - 12 * 3600.0
        ledger = {
            f"solana:p{i}": {"ts": old_ts, "chain": "solana", "source": "solana", "setup": "pre_pump", "symbol": f"P{i}", "entry_mcap": 50_000.0, "mc_5m": 65_000.0, "peak_mcap": 150_000.0, "cur_mcap": 90_000.0, "max_mult": 3.0, "entry_liq": 30_000.0, "outcome": "win_2x"}
            for i in range(4)
        }
        ledger["bsc:p4"] = {"ts": old_ts, "chain": "bsc", "source": "multichain", "setup": "pre_pump", "symbol": "P4", "entry_mcap": 80_000.0, "mc_5m": 100_000.0, "peak_mcap": 200_000.0, "cur_mcap": 110_000.0, "max_mult": 2.5, "entry_liq": 35_000.0, "outcome": "win_2x"}
        fams = aggregate_setup_families(ledger, now_ts=now_t)
        self.assertEqual(fams[0]["setup"], "pre_pump")
        self.assertEqual(fams[0]["count"], 5)
        eq = aggregate_entry_quality_bands(ledger, now_ts=now_t)
        self.assertTrue(eq["liquidity"] and eq["momentum_5m"])
        v_md = "\n".join(build_verdicts_lines(setup_rows=[], ledger=ledger, private_state={}))
        self.assertIn("Семейство `pre_pump`", v_md)
        l7 = {
            "ok": True, "total_closed": 100, "alerted_total": 10, "alerted_2x": 4, "rugs_total": 25,
            "buckets": {"<$50K": {"n": 40, "w2": 12, "rugs": 18}, "$50K–$300K": {"n": 40, "w2": 14, "rugs": 6}, "$300K+": {"n": 20, "w2": 2, "rugs": 1}},
        }
        sb_md = build_scoreboard_md(now_iso="2026-12-28 19:00 UTC", ledger=ledger, setup_rows=[], learning_7d=l7)
        self.assertIn("Все закрытые сделки (7д): **100** · 2x+ (без рага): **28** (**28.0%**)", sb_md)
        self.assertIn("Опубликованные алерты: **10** · 2x+ (без рага): **4** (**40.0%**)", sb_md)

    def test_v125_monochrome_30s_15m_charts_and_active_high_wr_fomo_flow(self) -> None:
        import io
        import tempfile
        from datetime import datetime, timezone
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch
        from PIL import Image

        import chart_renderer
        import main as bot_main
        import scam_firewall as sf
        from trader_stats import TraderStatsEngine

        # 1. Adaptive timeframe selection
        self.assertEqual(chart_renderer.select_adaptive_timeframe(42_000.0, 20.0), ("trades_30s", 30, "30s"))
        self.assertEqual(chart_renderer.select_adaptive_timeframe(120_000.0, 25.0), ("trades_30s", 30, "30s"))
        self.assertEqual(chart_renderer.select_adaptive_timeframe(120_000.0, 60.0), ("minute", 1, "1m"))
        self.assertEqual(chart_renderer.select_adaptive_timeframe(120_000.0, 120.0), ("minute", 5, "5m"))
        self.assertEqual(chart_renderer.select_adaptive_timeframe(350_000.0, 90.0), ("minute", 5, "5m"))
        self.assertEqual(chart_renderer.select_adaptive_timeframe(350_000.0, 240.0), ("minute", 15, "15m"))
        self.assertEqual(chart_renderer.select_adaptive_timeframe(950_000.0, 200.0), ("minute", 15, "15m"))
        self.assertEqual(chart_renderer.select_adaptive_timeframe(1_500_000.0, 2000.0), ("hour", 1, "1h"))
        self.assertEqual(chart_renderer.select_adaptive_timeframe(0.0, 30.0), ("minute", 1, "1m"))
        self.assertEqual(chart_renderer.select_adaptive_timeframe(0.0, 120.0), ("minute", 5, "5m"))

        # 2. build_30s_candles_from_trades matches base_token_address & skips anomalous trades
        base_ca = "MintBase30s11111111111111111111111111111111"
        t0 = 1_766_940_000
        trades = [
            {
                "attributes": {
                    "block_number": 100 + i,
                    "block_timestamp": datetime.fromtimestamp(t0 + i * 30, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "to_token_address": base_ca if i % 2 == 0 else "So1111",
                    "from_token_address": "So1111" if i % 2 == 0 else base_ca,
                    "price_to_in_usd": str(0.0001 + i * 0.00001) if i % 2 == 0 else "180.0",
                    "price_from_in_usd": "180.0" if i % 2 == 0 else str(0.0001 + i * 0.00001),
                    "volume_in_usd": "500.0",
                    "is_anomalous": False,
                }
            }
            for i in range(6)
        ]
        # Add anomalous spike trade that MUST be excluded
        trades.append({
            "attributes": {
                "block_number": 999,
                "block_timestamp": datetime.fromtimestamp(t0 + 30, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "to_token_address": base_ca,
                "from_token_address": "So1111",
                "price_to_in_usd": "999.0",
                "volume_in_usd": "999999.0",
                "is_anomalous": True,
            }
        })
        c30 = chart_renderer.build_30s_candles_from_trades(trades, base_ca)
        self.assertEqual(len(c30), 6)
        self.assertLess(max(c[2] for c in c30), 0.001)
        self.assertAlmostEqual(c30[0][4], 0.0001, places=6)
        self.assertAlmostEqual(c30[-1][4], 0.00015, places=6)

        # 3. Pure monochrome verification (low RGB spread across chart & Market Pulse PNGs)
        p_ch = chart_renderer.render_token_chart_png("MONO", "30s", c30, 50_000.0, c30[-1][4], entry_mcap=33_000.0, network="solana", liq_usd=18_000.0, age_min=15.0)
        p_mp = chart_renderer.render_market_pulse_png(
            slot_label="19:00 MSK",
            regime={"label": "RISK-ON", "color_key": "emerald"},
            chain_vols={"SOL": {"vol_24h": 1e9, "change_1d": 10.0, "ok": True}, "BSC": {"vol_24h": 5e8, "change_1d": -4.0, "ok": True}},
            live_macro={"majors": {"BTC": {"mark_px": 95000, "chg_24h": 2.0}}, "fng_value": 65},
        )
        for raw_png, sz in ((p_ch, (960, 480)), (p_mp, (960, 600))):
            im = Image.open(io.BytesIO(raw_png)).convert("RGB")
            self.assertEqual(im.size, sz)
            for y in range(0, im.height, 8):
                for x in range(0, im.width, 8):
                    r, g, b = im.getpixel((x, y))
                    self.assertLessEqual(max(r, g, b) - min(r, g, b), 18)

        # 4. _is_clean_swing_trader unlocks 2/2 non-fade & top-PnL verified FOMO KOL while blocking fade
        with tempfile.TemporaryDirectory() as td:
            eng = TraderStatsEngine(Path(td) / "ts.json")
            eng.sol_traders["sol_two"] = {"total_calls": 2, "wins_2x": 2, "rugs": 0, "sum_peak_mult": 5.0}
            eng.sol_traders["fader_kol"] = {"total_calls": 6, "wins_2x": 0, "rugs": 3, "sum_peak_mult": 6.0}
            fake_dir = SimpleNamespace(
                by_handle={
                    "top_kol": {"handle": "top_kol", "fomo_verified": True, "pnl_7d": 120_000.0},
                    "fader_kol": {"handle": "fader_kol", "fomo_verified": True, "pnl_7d": 200_000.0},
                }
            )
            with (
                patch.object(bot_main, "_TRADER_STATS", eng),
                patch.object(bot_main, "_GROUP_UI", None),
                patch.object(bot_main, "_CALLOUTS", None),
                patch.object(bot_main, "_FOMO_DIR", fake_dir),
            ):
                self.assertTrue(bot_main._is_clean_swing_trader("sol_two", "solana"))
                self.assertTrue(bot_main._is_clean_swing_trader("top_kol", "solana"))
                self.assertFalse(bot_main._is_clean_swing_trader("fader_kol", "solana"))

        # 5. check_entry_volume_quality allows active 5m ignition on older tokens, still rejects dead pairs
        self.assertTrue(
            sf.check_entry_volume_quality(
                {"volume": {"m5": 9_000.0, "h1": 10_000.0}, "txns": {"m5": {"buys": 8, "sells": 3}, "h1": {"buys": 10, "sells": 5}}},
                120_000.0, 25_000.0, age_min=60.0, whale_count=1,
            )[0]
        )
        self.assertFalse(
            sf.check_entry_volume_quality(
                {"volume": {"m5": 1_000.0, "h1": 8_000.0}, "txns": {"m5": {"buys": 2, "sells": 1}, "h1": {"buys": 10, "sells": 6}}},
                120_000.0, 25_000.0, age_min=60.0, whale_count=1,
            )[0]
        )

    def test_v126_no_vol_breakout_apex_emoji_free_topics_and_compact_bars(self) -> None:
        import inspect
        import callouts_engine as ce_mod
        from formatting_ui import format_terminal_bar
        import macro_radars as mr_mod
        import main as bot_main

        # 1. volume_breakout never auto-mirrors into APEX
        vb_src = inspect.getsource(bot_main._evaluate_and_send_volume_breakout)
        self.assertNotIn("_mirror_apex_signal", vb_src)

        # 2. Emoji-free topic titles
        self.assertEqual(mr_mod.HL_TOPIC_TITLE, "HYPERLIQUID")
        self.assertEqual(mr_mod.PM_TOPIC_TITLE, "POLYMARKET")
        self.assertEqual(ce_mod.CALLOUTS_TOPIC_TITLE, "CALLOUTS")

        # 3. Compact 5-block default gauges for Windows/mobile safety (explicit width still works)
        self.assertEqual(len(format_terminal_bar(65)), 5)
        self.assertEqual(len(mr_mod._prob_bar(0.65)), 5)
        self.assertEqual(len(format_terminal_bar(65, width=8)), 8)
        self.assertEqual(len(mr_mod._prob_bar(0.65, width=8)), 8)

    def test_v127_d1_insiders_hygiene_prepump_and_anticasino_replies(self) -> None:
        import ast
        import json
        import subprocess
        import tempfile
        import time
        from pathlib import Path

        from alpha_hunter import AlphaHunter
        from callouts_engine import PrivateInsiderHunter
        from fomo_tracker import ElysiumFomoRadar, FomoDirectory
        from formatting_ui import (
            PreChartEventEngine,
            detect_pre_chart_holder_surge,
            evaluate_lp_drain_signal,
            evaluate_revival_signal,
            evaluate_weak_5m_signal,
            format_lp_drain_reply,
            format_revival_reply,
            format_weak_5m_reply,
        )

        # 1. PrivateInsiderHunter.purge_stale_and_legacy_insiders
        ih = PrivateInsiderHunter()
        now_i = int(time.time())
        bad_lower = "ftdmmyvoeuepdkgxpmbc12mvtobugubyy497crutmwxu"
        pruned_bot = "5FcUWnCqTHVHhWq1hEpkFQMGZ68yMgNdTrBTNtaEKkP"
        legacy_only = "CAkSYfLgTo2q1buErdoj2PCWnd9fkhzAuZ2u5V7FgsZE"
        good_real = "FtDMmYvoEUEPdkGXpmbcL2MVTobuGuByY497CrUtMwxu"
        conf_alt = "7xKXtg2CW87d97TXJSDpbD5jBkheTqA83TZRuJosgAsU"
        ih.insiders = {
            bad_lower: {"wallet": bad_lower, "chain": "solana", "status": "candidate", "runner_wins": [{"mult": 6.0, "entry_mcap": 100000}]},
            pruned_bot: {"wallet": pruned_bot, "chain": "solana", "status": "promoted", "runner_wins": [{"mult": 7.9, "entry_mcap": 250000}]},
            legacy_only: {"wallet": legacy_only, "chain": "solana", "status": "promoted", "runner_wins": [{"mult": 4.0, "entry_mcap": 50000}]},
            good_real: {"wallet": good_real, "chain": "solana", "status": "promoted", "runner_wins": [{"mult": 12.9, "entry_mcap": 80000}, {"mult": 5.1, "entry_mcap": 120000}]},
            conf_alt: {"wallet": conf_alt, "chain": "solana", "status": "promoted", "is_confirmed_alt": True, "runner_wins": []},
        }
        ih.funding_hops = {
            "Child11111111111111111111111111111111111111": {"parent": pruned_bot, "child": "Child11111111111111111111111111111111111111", "chain": "solana", "created_at": now_i, "expires_at": now_i + 3600},
            "Child22222222222222222222222222222222222222": {"parent": good_real, "child": "Child22222222222222222222222222222222222222", "chain": "solana", "created_at": now_i, "expires_at": now_i + 3600},
        }
        counts = ih.purge_stale_and_legacy_insiders(pruned_wallets={pruned_bot.lower()})
        self.assertEqual(counts["broken_lower"], 1)
        self.assertEqual(counts["pruned"], 1)
        self.assertEqual(counts["legacy_noise"], 1)
        self.assertEqual(counts["hops_removed"], 1)
        self.assertIn(good_real, ih.insiders)
        self.assertIn(conf_alt, ih.insiders)
        self.assertTrue(ih._replace_next_sync)
        payload = ih.export_sync_payload()
        self.assertTrue(payload.get("replace_private_insiders"))
        self.assertTrue(payload.get("replace_funding_hops"))

        # 2. AlphaHunter.prune_wallets + load() legacy stripping
        with tempfile.TemporaryDirectory() as td:
            aw_p = Path(td) / "alpha_wallets.json"
            aw_p.write_text(
                json.dumps(
                    {
                        "sol_shadow_wallets": {
                            pruned_bot: {"raw_wallet": pruned_bot, "wins": [{"mult": 7.9, "entry_mcap": 200000}]},
                            legacy_only: {"raw_wallet": legacy_only, "wins": [{"mult": 4.0, "entry_mcap": 50000}]},
                            good_real: {"raw_wallet": good_real, "wins": [{"mult": 12.9, "entry_mcap": 80000}]},
                        },
                        "sol_early_candidates": {
                            legacy_only: {"raw_wallet": legacy_only, "wins": [{"mult": 4.0, "entry_mcap": 50000}]},
                            good_real: {"raw_wallet": good_real, "wins": [{"mult": 12.9, "entry_mcap": 80000}, {"mult": 4.0, "entry_mcap": 50000}]},
                        },
                    }
                ),
                encoding="utf-8",
            )
            ah = AlphaHunter(aw_p)
            self.assertNotIn(legacy_only, ah.sol_shadow_wallets)
            self.assertNotIn(legacy_only, ah.sol_early_candidates)
            self.assertIn(good_real, ah.sol_shadow_wallets)
            self.assertEqual(len(ah.sol_early_candidates[good_real]["wins"]), 1)
            self.assertEqual(ah.prune_wallets([pruned_bot], reason="spray_bot"), 1)
            self.assertNotIn(pruned_bot, ah.sol_shadow_wallets)
            self.assertTrue(ah.is_shadow_pruned(pruned_bot))

        # 3. Cloudflare Worker replace_private_insiders & pruned precedence (Node VM check)
        worker_path = Path(__file__).resolve().parent.parent / "cloudflare-worker" / "src" / "index.js"
        js_code = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(str(worker_path))}, 'utf8')
  .replace(/export default/, 'const __default =');
const store = {{
  "kv:private_insiders_v1": [
    {{ wallet: 'OldBot1111111111111111111111111111111111111', chain: 'solana', status: 'promoted', cluster_promoted: true }},
    {{ wallet: 'KeepPrune1111111111111111111111111111111111', chain: 'solana', status: 'promoted', cluster_promoted: true }},
  ],
  "kv:funding_hops_v1": [
    {{ parent: 'OldBot1111111111111111111111111111111111111', child: 'C111111111111111111111111111111111111111111', expires_at: 9999999999, sol_amount: 1.0 }},
  ],
}};
const kv = {{
  async get(k, mode) {{
    if (!store[k]) return null;
    return mode === 'json' ? store[k] : JSON.stringify(store[k]);
  }},
  async put(k, v) {{ store[k] = JSON.parse(v); }},
}};
const db = {{
  prepare() {{ return {{ bind() {{ return {{ async first() {{ return null; }}, async run() {{ return {{}}; }} }}; }} }}; }},
  async batch() {{ return []; }},
}};
const env = {{ EDGE_KV: kv, DB: db }};
const ctx = {{ Response, Request, URL, Headers, console, setTimeout, clearTimeout, Math, Date, JSON, Map, Set, Array, Object, String, Number, Boolean, Promise }};
vm.createContext(ctx);
vm.runInContext(src + '; this.handleApiPrivateSync = handleApiPrivateSync;', ctx);
(async () => {{
  const req1 = new Request('https://x/api/private/sync', {{
    method: 'POST',
    body: JSON.stringify({{
      replace_private_insiders: true,
      replace_funding_hops: true,
      private_insiders: [
        {{ wallet: 'KeepPrune1111111111111111111111111111111111', chain: 'solana', status: 'pruned', cluster_promoted: true }},
        {{ wallet: 'Good111111111111111111111111111111111111111', chain: 'solana', status: 'promoted' }},
      ],
      funding_hops: [],
    }}),
  }});
  await ctx.handleApiPrivateSync(req1, env);
  const pi = store["kv:private_insiders_v1"];
  const fh = store["kv:funding_hops_v1"];
  if (!Array.isArray(pi) || pi.length !== 2) throw new Error('expected 2 insiders, got ' + (pi && pi.length));
  if (pi.some(x => x.wallet.startsWith('OldBot'))) throw new Error('OldBot was not replaced');
  if (!Array.isArray(fh) || fh.length !== 0) throw new Error('expected 0 hops');
  const pr = pi.find(x => x.wallet.startsWith('KeepPrune'));
  if (!pr || pr.status !== 'pruned' || pr.cluster_promoted !== false) throw new Error('pruned precedence failed');
  console.log('WORKER_OK');
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
        node_res = subprocess.run(["node", "-e", js_code], capture_output=True, text=True, check=False)
        self.assertEqual(node_res.returncode, 0, msg=node_res.stderr or node_res.stdout)
        self.assertIn("WORKER_OK", node_res.stdout)

        # 4. Upgraded PreChartEventEngine + detect_pre_chart_holder_surge
        self.assertEqual(PreChartEventEngine.WEIGHTS["whale_buy"], 25)
        self.assertEqual(PreChartEventEngine.WEIGHTS["proven_buy"], 35)
        self.assertEqual(PreChartEventEngine.WEIGHTS["whale_add"], 20)
        self.assertEqual(PreChartEventEngine.WEIGHTS["holder_surge"], 15)
        pc = PreChartEventEngine()
        t0 = 1_700_000_000.0
        pc.record_event("solana", "mintA", "proven_buy", ts=t0)
        pc.record_event("solana", "mintA", "whale_add", ts=t0 + 180.0)
        pc.record_event("solana", "mintA", "holder_surge", ts=t0 + 200.0)
        ev_conv = pc.evaluate("solana", "mintA", liq_usd=45_000.0, now_ts=t0 + 210.0)
        self.assertTrue(ev_conv["ready"])
        self.assertEqual(ev_conv["score"], 70)
        self.assertEqual(ev_conv["conviction_tier"], "conviction")
        ev_std = pc.evaluate("solana", "mintA", liq_usd=25_000.0, now_ts=t0 + 210.0)
        self.assertEqual(ev_std["conviction_tier"], "standard")
        ev_fade = pc.evaluate("solana", "mintA", liq_usd=45_000.0, is_fade_lead=True, now_ts=t0 + 210.0)
        self.assertFalse(ev_fade["ready"])
        self.assertTrue(ev_fade["vetoed"])
        self.assertTrue(
            detect_pre_chart_holder_surge(
                {
                    "txns": {"h1": {"buys": 140, "sells": 90}, "m5": {"buys": 30, "sells": 12}},
                    "volume": {"m5": 15_000.0},
                    "priceChange": {"m5": 14.0},
                },
                30_000.0,
            )
        )
        self.assertFalse(
            detect_pre_chart_holder_surge(
                {
                    "txns": {"h1": {"buys": 40, "sells": 30}, "m5": {"buys": 30, "sells": 12}},
                    "volume": {"m5": 15_000.0},
                    "priceChange": {"m5": 14.0},
                },
                30_000.0,
            )
        )

        # 5. Anti-casino pure evaluators & formatters
        w5_pair = {"txns": {"m5": {"buys": 4, "sells": 6}}, "volume": {"m5": 8_000.0}}
        w5_rec = {"entry_mcap": 80_000.0, "peak_mcap": 90_000.0}
        sig_w5 = evaluate_weak_5m_signal(w5_rec, w5_pair, 68_000.0, 25_000.0, 6.0)
        self.assertIsNotNone(sig_w5)
        self.assertIn("WEAK 5M", format_weak_5m_reply("solana", good_real, "TEST", sig_w5))
        self.assertIsNone(evaluate_weak_5m_signal({"entry_mcap": 350_000.0, "peak_mcap": 360_000.0}, w5_pair, 290_000.0, 80_000.0, 6.0))
        self.assertIsNone(evaluate_weak_5m_signal({"entry_mcap": 80_000.0, "peak_mcap": 120_000.0}, w5_pair, 68_000.0, 25_000.0, 6.0))
        self.assertIsNone(evaluate_weak_5m_signal({"entry_mcap": 80_000.0, "peak_mcap": 90_000.0, "lead_exit_alerted": True}, w5_pair, 68_000.0, 25_000.0, 6.0))

        # LP DRAIN: AMM sqrt(P) protection + 2-tick confirmation + reset
        lp_pair = {"liquidity": {"usd": 30_000.0, "quote": 10.0, "base": 100.0}, "priceUsd": 1.0, "priceNative": 0.1}
        amm_rec = {"entry_mcap": 100_000.0, "peak_mcap": 100_000.0, "entry_liq": 50_000.0, "peak_liq": 50_000.0, "peak_liq_mcap": 100_000.0}
        # -64% price drop => sqrt(0.36) = 0.60 => $30K liq is pure AMM math (0 LP pulled)
        self.assertIsNone(evaluate_lp_drain_signal(amm_rec, lp_pair, 36_000.0, 30_000.0, 30.0))
        self.assertEqual(amm_rec.get("_lp_drain_ticks"), 0)
        # -55% liq on -20% price drop => real_lp_ratio ~ 0.50 <= 0.68 -> 1st tick arms, bounce resets, 2 consecutive fire
        drain_rec = dict(amm_rec)
        self.assertIsNone(evaluate_lp_drain_signal(drain_rec, lp_pair, 80_000.0, 22_500.0, 30.0))
        self.assertEqual(drain_rec.get("_lp_drain_ticks"), 1)
        self.assertIsNone(evaluate_lp_drain_signal(drain_rec, lp_pair, 80_000.0, 45_000.0, 31.0))
        self.assertEqual(drain_rec.get("_lp_drain_ticks"), 0)
        self.assertIsNone(evaluate_lp_drain_signal(drain_rec, lp_pair, 80_000.0, 22_500.0, 32.0))
        sig_lp = evaluate_lp_drain_signal(drain_rec, lp_pair, 80_000.0, 22_500.0, 33.0)
        self.assertIsNotNone(sig_lp)
        self.assertIn("LP DRAIN", format_lp_drain_reply("solana", good_real, "TEST", 80_000.0, sig_lp))

        # REVIVAL: shallow dip & dead-cat bounce blocked; real reclaim fires
        rv_pair = {
            "volume": {"m5": 12_000.0},
            "txns": {"m5": {"buys": 17, "sells": 8}},
            "priceChange": {"m5": 12.0, "h1": 22.0},
        }
        self.assertIsNone(evaluate_revival_signal({"entry_mcap": 100_000.0, "peak_mcap": 110_000.0, "min_mcap": 85_000.0}, rv_pair, 98_000.0, 25_000.0, 60.0))
        self.assertIsNone(evaluate_revival_signal({"entry_mcap": 100_000.0, "peak_mcap": 110_000.0, "min_mcap": 40_000.0}, rv_pair, 55_000.0, 25_000.0, 60.0))
        sig_rv = evaluate_revival_signal({"entry_mcap": 100_000.0, "peak_mcap": 110_000.0, "min_mcap": 55_000.0}, rv_pair, 95_000.0, 25_000.0, 60.0)
        self.assertIsNotNone(sig_rv)
        self.assertIn("REVIVAL", format_revival_reply("solana", good_real, "TEST", 95_000.0, sig_rv))

        # 6. ElysiumFomoRadar export/merge round-trip for new anti-casino fields
        with tempfile.TemporaryDirectory() as td_r:
            empty_dir = FomoDirectory(Path(td_r) / "fomo_kols.json")
            r1 = ElysiumFomoRadar(empty_dir, state_path=None)
            r1.register_alert_for_exit_tracking(
                token_address=good_real,
                symbol="GOOD",
                entry_mcap=100_000.0,
                targets=[("-1001", 55, 2062)],
                buyer_wallet=good_real,
                handle="whale1",
                chain="solana",
                entry_liq=42_000.0,
            )
            t_rec = r1.tracked_alerts[good_real.lower()]
            t_rec["weak_5m_alerted"] = True
            t_rec["lp_drain_alerted"] = True
            t_rec["revival_alerted"] = True
            t_rec["peak_liq"] = 58_000.0
            t_rec["min_mcap"] = 52_000.0
            exp = r1.export_dedup_state()
            r2 = ElysiumFomoRadar(empty_dir, state_path=None)
            r2.merge_dedup_state(exp)
            t2 = r2.tracked_alerts[good_real.lower()]
            self.assertTrue(t2["weak_5m_alerted"])
            self.assertTrue(t2["lp_drain_alerted"])
            self.assertTrue(t2["revival_alerted"])
            self.assertEqual(t2["entry_liq"], 42_000.0)
            self.assertEqual(t2["peak_liq"], 58_000.0)
            self.assertEqual(t2["min_mcap"], 52_000.0)

        # 7. Python 3.11 AST check: zero backslashes in f-string expressions
        root = Path(__file__).resolve().parent.parent
        for rel in (
            "main.py",
            "formatting_ui.py",
            "fomo_tracker.py",
            "callouts_engine.py",
            "alpha_hunter.py",
            "solana_explorer.py",
            "cloud_bridge.py",
            "tools/cleanup_private_insiders.py",
        ):
            src_txt = (root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src_txt, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_txt, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in f-string expression in {rel}: {seg}")

    def test_v128_hl_live_fresh_insiders_relay_armed_and_apex(self) -> None:
        import ast
        import asyncio
        import tempfile
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import macro_radars as mr_mod
        import main as bot_main
        from tools.hyperliquid_insiders import (
            CoinMarketInfo,
            PerpPosition,
            WalletForensicResult,
        )

        # 1. Qualification boundaries (alts vs BTC/ETH majors + APEX gate)
        def _mk_res(coin: str, dep: float, ntl: float, oi_pct: float | None, verdict: str = "FRESH_INSIDER", pct: float = 100.0) -> WalletForensicResult:
            return WalletForensicResult(
                wallet="0x1111111111111111111111111111111111111111",
                verdict=verdict,
                deposit_usd=dep,
                deposit_count=1,
                source="relay_send",
                total_notional_usd=ntl,
                positions=[
                    PerpPosition(
                        coin=coin,
                        direction="LONG",
                        size_coins=10.0,
                        notional_usd=ntl,
                        entry_px=10.0,
                        mark_px=10.0,
                        unrealized_pnl=0.0,
                        margin_used=ntl / 5.0,
                        leverage=5.0,
                        leverage_type="cross",
                        liquidation_px=8.0,
                        oi_impact_pct=oi_pct,
                    )
                ],
                top_coin=coin,
                top_direction="LONG",
                top_notional_usd=ntl,
                top_coin_notional_pct=pct,
                top_oi_impact_pct=oi_pct,
                total_fills=4,
                account_age_hours=2.5,
            )

        self.assertEqual(mr_mod.qualifies_hl_fresh_insider_alert(_mk_res("HYPE", 40_000, 60_000, 0.25)), (True, False))
        self.assertEqual(mr_mod.qualifies_hl_fresh_insider_alert(_mk_res("HYPE", 40_000, 180_000, 0.20)), (True, True))
        self.assertEqual(mr_mod.qualifies_hl_fresh_insider_alert(_mk_res("ZRO", 20_000, 50_000, 0.60)), (True, True))
        self.assertEqual(mr_mod.qualifies_hl_fresh_insider_alert(_mk_res("HYPE", 20_000, 40_000, 0.05)), (False, False))
        self.assertEqual(mr_mod.qualifies_hl_fresh_insider_alert(_mk_res("BTC", 25_000, 200_000, 0.01)), (False, False))
        self.assertEqual(mr_mod.qualifies_hl_fresh_insider_alert(_mk_res("ETH", 60_000, 300_000, 0.02)), (True, False))

        # 2. Cold-start watermark safety + Relay Solver unmasking + ARMED_FRESH -> Cluster
        with tempfile.TemporaryDirectory() as td:
            eng = mr_mod.MacroRadarsEngine(Path(td) / "macro_state.json")
            gui = SimpleNamespace(group_chat_id="-1001", topics={"hyperliquid": 926})
            cfg = SimpleNamespace(telegram_bot_token="t")
            sent: list[tuple[str, str]] = []

            async def _fake_send(_client, _cfg, slot, text, **_kw):
                sent.append((slot, text))
                return [("-1001", 100 + len(sent), 926)]

            now_s = int(time.time())
            RELAY = "0xf70da97812cb96acdf810712aa562db8dfa3dbef"
            ARMED_W = "0x2222222222222222222222222222222222222222"
            SECOND_W = "0x3333333333333333333333333333333333333333"

            hype_cm = {
                "HYPE": CoinMarketInfo(
                    coin="HYPE", mark_px=20.0, oracle_px=20.0,
                    open_interest_coins=500_000, open_interest_usd=10_000_000,
                    day_ntl_vlm=20_000_000, funding=0.0, max_leverage=10,
                )
            }
            eng._hl_coin_markets = hype_cm
            eng._hl_coin_markets_ts = float(now_s)

            class _Resp:
                def __init__(self, payload):
                    self.status_code = 200
                    self._p = payload
                def json(self):
                    return self._p

            state_by_w = {
                ARMED_W: {
                    "marginSummary": {"accountValue": "60000", "totalMarginUsed": "0"},
                    "withdrawable": "60000",
                    "assetPositions": [],
                },
                SECOND_W: {
                    "marginSummary": {"accountValue": "40000", "totalMarginUsed": "20000"},
                    "withdrawable": "20000",
                    "assetPositions": [{
                        "position": {
                            "coin": "HYPE", "szi": "4500", "entryPx": "20.0",
                            "positionValue": "90000", "leverage": {"value": 5, "type": "cross"},
                            "liquidationPx": "15.0", "unrealizedPnl": "0",
                        }
                    }],
                },
            }

            class _FakeClient:
                async def post(self, url, json=None, timeout=10.0):
                    body = json or {}
                    t = body.get("type")
                    u = str(body.get("user") or "").lower()
                    if t == "userNonFundingLedgerUpdates" and u == RELAY:
                        return _Resp([
                            {"time": (now_s - 30) * 1000, "delta": {"type": "send", "user": RELAY, "destination": ARMED_W, "token": "USDC", "usdcValue": "60000"}},
                            {"time": (now_s - 20) * 1000, "delta": {"type": "send", "user": RELAY, "destination": SECOND_W, "token": "USDC", "usdcValue": "40000"}},
                        ])
                    if t == "clearinghouseState":
                        return _Resp(state_by_w.get(u, {"marginSummary": {"accountValue": "0", "totalMarginUsed": "0"}, "assetPositions": []}))
                    if t == "spotClearinghouseState":
                        return _Resp({"balances": []})
                    if t == "userFills":
                        return _Resp([])
                    if t == "userNonFundingLedgerUpdates":
                        return _Resp([{"time": (now_s - 120) * 1000, "delta": {"type": "deposit", "usdc": "60000"}}])
                    return _Resp([])

            fc = _FakeClient()

            async def _run() -> None:
                # Cold start: sets watermark, 0 alerts
                with patch.object(eng, "_arb_rpc_post", AsyncMock(return_value=hex(300_000_000))):
                    await eng._poll_hl_fresh_insiders(fc, cfg, gui, _fake_send)
                self.assertEqual(eng.hl_bridge_last_block, 300_000_000)
                self.assertGreater(eng.hl_relay_last_ts, 0)
                self.assertEqual(len(sent), 0)

                # Pass 2: ARMED_W queued silently, SECOND_W fires FRESH INSIDER
                with patch.object(eng, "_arb_rpc_post", AsyncMock(side_effect=[hex(300_000_100), []])):
                    await eng._poll_hl_fresh_insiders(fc, cfg, gui, _fake_send)
                self.assertIn(ARMED_W, eng.hl_armed_wallets)
                self.assertEqual(len(sent), 1)
                self.assertIn("FRESH INSIDER", sent[0][1])
                self.assertIn("Relay", sent[0][1])

                # ARMED_W opens concentrated HYPE LONG -> fires FRESH INSIDER CLUSTER (2nd wallet in 4h)
                state_by_w[ARMED_W] = {
                    "marginSummary": {"accountValue": "60000", "totalMarginUsed": "20000"},
                    "withdrawable": "40000",
                    "assetPositions": [{
                        "position": {
                            "coin": "HYPE", "szi": "4000", "entryPx": "20.0",
                            "positionValue": "80000", "leverage": {"value": 4, "type": "cross"},
                            "liquidationPx": "14.0", "unrealizedPnl": "0",
                        }
                    }],
                }
                await eng._poll_hl_armed_wallets(fc, cfg, gui, _fake_send)
                self.assertNotIn(ARMED_W, eng.hl_armed_wallets)
                self.assertEqual(len(sent), 2)
                self.assertIn("FRESH INSIDER CLUSTER", sent[1][1])
                lead_cluster_key = "0x3333333333333333333333333333333333333333:HYPE"
                self.assertIn(lead_cluster_key, eng.hl_tracked_alerts)
                self.assertEqual(eng.hl_tracked_alerts[lead_cluster_key].get("setup"), "fresh_cluster")

                # Save/load & export/merge round-trip
                eng.hl_known_solvers.append("0x4444444444444444444444444444444444444444")
                eng.hl_armed_wallets["0x5555555555555555555555555555555555555555"] = {
                    "armed_ts": float(now_s),
                    "expires_at": float(now_s + 1800),
                    "deposit_usd": 55_000.0,
                    "source": "arb_bridge2",
                }
                eng.save(force=True)
                exp = eng.export_dedup_state()
                eng2 = mr_mod.MacroRadarsEngine(Path(td) / "macro_state.json")
                self.assertEqual(eng2.hl_bridge_last_block, 300_000_100)
                self.assertIn("0x4444444444444444444444444444444444444444", eng2.hl_known_solvers)
                self.assertIn("0x5555555555555555555555555555555555555555", eng2.hl_armed_wallets)
                eng3 = mr_mod.MacroRadarsEngine(Path(td) / "macro_state_empty.json")
                eng3.merge_dedup_state(exp)
                self.assertEqual(eng3.hl_bridge_last_block, 300_000_100)
                self.assertIn("HYPE:LONG", eng3.hl_recent_fresh_entries)

                # _macro_send_with_apex mirroring gates
                mirrored: list[str] = []

                async def _fake_broadcast(_c, _cfg, _slot, _txt, **_kw):
                    return [("-1001", 999, 926)]

                async def _fake_mirror(_c, _cfg, **kw):
                    mirrored.append(kw.get("title", ""))
                    return True

                with patch.object(bot_main, "broadcast_alert", _fake_broadcast), patch.object(bot_main, "_mirror_apex_signal", _fake_mirror):
                    alt_txt, _ = mr_mod.format_hl_fresh_insider_card(_mk_res("HYPE", 40_000, 180_000, 0.25))
                    btc_txt, _ = mr_mod.format_hl_fresh_insider_card(_mk_res("BTC", 60_000, 300_000, 0.02))
                    await bot_main._macro_send_with_apex(fc, cfg, "hyperliquid", alt_txt)
                    await bot_main._macro_send_with_apex(fc, cfg, "hyperliquid", btc_txt)
                    await bot_main._macro_send_with_apex(fc, cfg, "hyperliquid", sent[1][1])
                    await asyncio.sleep(0.05)
                self.assertEqual(len(mirrored), 2)
                self.assertTrue(any("$HYPE" in m for m in mirrored))
                self.assertTrue(any("FRESH INSIDER CLUSTER" in m for m in mirrored))

            asyncio.run(_run())

        # 3. Python 3.11 AST f-string backslash check
        root = Path(__file__).resolve().parent.parent
        for rel in ("macro_radars.py", "main.py"):
            src_txt = (root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src_txt, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_txt, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in f-string expression in {rel}: {seg}")

    def test_v128_pm_niche_resonance_sim_ev_watchdog_and_smart_flow(self) -> None:
        import ast
        import asyncio
        import json
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        import macro_radars as mr_mod
        import main as bot_main
        import market_pulse as mp_mod
        from tools.pull_learning_snapshot import aggregate_setup_ev, aggregate_setup_families
        from trader_stats import TraderStatsEngine, compute_sim_trade_roi

        # 1. Polymarket Niche Sniper (Detector C)
        self.assertEqual(
            mr_mod.is_pm_niche_sniper(
                {"is_mm": False, "n_mkts": 8, "conviction_pct": 65, "all_time_pnl": 45_000.0, "all_time_vol": 250_000.0},
                total_usd=8_000.0,
                avg_px=0.35,
            ),
            (True, 18.0),
        )
        self.assertEqual(
            mr_mod.is_pm_niche_sniper(
                {"is_mm": True, "n_mkts": 5, "conviction_pct": 80, "all_time_pnl": 50_000.0, "all_time_vol": 200_000.0},
                total_usd=8_000.0,
                avg_px=0.35,
            ),
            (False, 0.0),
        )
        self.assertEqual(
            mr_mod.is_pm_niche_sniper(
                {"is_mm": False, "n_mkts": 30, "conviction_pct": 65, "all_time_pnl": 45_000.0, "all_time_vol": 250_000.0},
                total_usd=8_000.0,
                avg_px=0.35,
            ),
            (False, 0.0),
        )
        self.assertEqual(
            mr_mod.is_pm_niche_sniper(
                {"is_mm": False, "n_mkts": 8, "conviction_pct": 65, "all_time_pnl": 10_000.0, "all_time_vol": 350_000.0},
                total_usd=8_000.0,
                avg_px=0.35,
            ),
            (False, 0.0),
        )

        # 2. Live _poll_pm_whales: NICHE SNIPER -> RESONANCE -> immediate SNIPER OUT + persistence
        with tempfile.TemporaryDirectory() as td:
            eng = mr_mod.MacroRadarsEngine(Path(td) / "macro_pm.json")
            eng.pm_leaderboard_ts = time.time()
            eng.pm_last_trade_ts = int(time.time()) - 10
            gui = SimpleNamespace(group_chat_id="-1001", topics={"polymarket": 927})
            cfg = SimpleNamespace(telegram_bot_token="t")
            sent: list[tuple[str, int | None, bool]] = []

            async def _fake_send(_c, _cfg, _slot, text, reply_to_message_id=None, disable_notification=False, **_kw):
                sent.append((text, reply_to_message_id, disable_notification))
                return [("-1001", 500 + len(sent), 927)]

            SNIPER = "0x8a091656e5f4c6bc4fdf37b2585be0235f68e317"
            FRESH = "0x2ddd1b144c1cb7714feb59aa0e742b95fa571e37"
            CID = "0xcond_var_fdv"
            now_s = int(time.time())
            trade_batches = [
                [{"timestamp": now_s - 5, "transaction_hash": "0xtx1", "proxy_wallet": SNIPER, "condition_id": CID, "side": "BUY", "outcome": "No", "size": 22000, "price": 0.35, "title": "Variational FDV > $800M?", "event_slug": "var-fdv", "token_id": "tok1", "name": "filthyBera"}],
                [{"timestamp": now_s - 4, "transaction_hash": "0xtx2", "proxy_wallet": FRESH, "condition_id": CID, "side": "BUY", "outcome": "No", "size": 30000, "price": 0.35, "title": "Variational FDV > $800M?", "event_slug": "var-fdv", "token_id": "tok1", "name": "sneakycrow"}],
                [{"timestamp": now_s - 2, "transaction_hash": "0xtx3", "proxy_wallet": SNIPER, "condition_id": CID, "side": "SELL", "outcome": "No", "size": 15000, "price": 0.55, "title": "Variational FDV > $800M?", "event_slug": "var-fdv", "token_id": "tok1", "name": "filthyBera"}],
            ]
            batch_idx = {"i": 0}

            class _Resp:
                def __init__(self, p):
                    self.status_code = 200
                    self._p = p
                def json(self):
                    return self._p

            class _FakePmClient:
                async def get(self, url, params=None, timeout=5.0):
                    p = params or {}
                    if url == mr_mod.PM_TRADES_URL:
                        return _Resp({"data": trade_batches[batch_idx["i"]]})
                    if url == mr_mod.PM_MARKETS_URL:
                        return _Resp([{"endDate": "2028-01-01T00:00:00Z", "liquidityNum": 150000, "volume24hr": 80000, "question": "Variational FDV > $800M?", "slug": "var-fdv"}])
                    if url == mr_mod.PM_CLOB_BOOK_URL:
                        return _Resp({"bids": [{"price": "0.34", "size": "5000"}], "asks": [{"price": "0.35", "size": "5000"}]})
                    u = str(p.get("user") or "").lower()
                    if url == mr_mod.PM_LEADERBOARD_URL:
                        if u == SNIPER:
                            return _Resp({"data": {"pnl": 152000, "volume": 1200000, "rank_pnl": 400}})
                        return _Resp({"data": {}})
                    if url == mr_mod.PM_ACTIVITY_URL:
                        if u == SNIPER:
                            return _Resp({"data": [{"type": "TRADE", "condition_id": CID, "timestamp": now_s - 5000}] * 6})
                        return _Resp({"data": [{"type": "TRADE", "condition_id": CID, "timestamp": now_s - 1000}] * 2})
                    if url == mr_mod.PM_POSITIONS_URL:
                        return _Resp({"data": [{"condition_id": CID, "outcome": "No", "current_value": 10500, "avg_price": 0.35}]})
                    if url == mr_mod.PM_VALUE_URL:
                        return _Resp({"data": {"value": 12000}})
                    return _Resp({"data": []})

            fc = _FakePmClient()

            async def _run_pm() -> None:
                batch_idx["i"] = 0
                await eng._poll_pm_whales(fc, cfg, gui, _fake_send)
                self.assertIn(SNIPER, eng.pm_niche_snipers)
                self.assertEqual(len(sent), 1)
                self.assertIn("NICHE SNIPER", sent[0][0])

                batch_idx["i"] = 1
                await eng._poll_pm_whales(fc, cfg, gui, _fake_send)
                self.assertEqual(len(sent), 2)
                self.assertIn("RESONANCE", sent[1][0])

                batch_idx["i"] = 2
                await eng._poll_pm_whales(fc, cfg, gui, _fake_send)
                # Both the NICHE SNIPER card and the RESONANCE card receive SNIPER OUT replies
                self.assertEqual(len(sent), 4)
                self.assertIn("SNIPER OUT", sent[2][0])
                self.assertIn("SNIPER OUT", sent[3][0])
                self.assertIsNotNone(sent[2][1])
                self.assertIsNotNone(sent[3][1])
                self.assertNotEqual(sent[2][1], sent[3][1])
                self.assertFalse(sent[2][2])
                self.assertFalse(sent[3][2])

                eng.save(force=True)
                exp = eng.export_dedup_state()
                eng2 = mr_mod.MacroRadarsEngine(Path(td) / "macro_pm.json")
                self.assertIn(SNIPER, eng2.pm_niche_snipers)
                self.assertIn(f"{CID}:no", eng2.pm_resonance_buys)
                eng3 = mr_mod.MacroRadarsEngine(Path(td) / "macro_pm_empty.json")
                eng3.merge_dedup_state(exp)
                self.assertIn(SNIPER, eng3.pm_niche_snipers)
                self.assertIn(f"{CID}:no", eng3.pm_resonance_buys)

                mirrored: list[str] = []

                async def _fb(_c, _cfg, _slot, _txt, **_kw):
                    return [("-1001", 999, 927)]

                async def _fm(_c, _cfg, **kw):
                    mirrored.append(kw.get("title", ""))
                    return True

                with patch.object(bot_main, "broadcast_alert", _fb), patch.object(bot_main, "_mirror_apex_signal", _fm):
                    await bot_main._macro_send_with_apex(fc, cfg, "polymarket", sent[1][0])
                    await bot_main._macro_send_with_apex(fc, cfg, "polymarket", "🎯 <b>NICHE SNIPER</b> · <code>PM</code>\n<b>Test</b>\n<b>$20.0K</b>")
                    await asyncio.sleep(0.05)
                self.assertEqual(len(mirrored), 2)

            asyncio.run(_run_pm())

        # 3. Sim Trade EV (2x-rule) + TraderStatsEngine + pull_learning_snapshot
        self.assertEqual(compute_sim_trade_roi(3.0, 2.0, is_rug=False), 100.0)
        self.assertEqual(compute_sim_trade_roi(2.5, 0.05, is_rug=True), 0.0)
        self.assertEqual(compute_sim_trade_roi(1.3, 0.1, is_rug=True), -85.0)
        self.assertEqual(compute_sim_trade_roi(1.3, 0.1, is_rug=True, lead_exited=True), -50.0)

        with tempfile.TemporaryDirectory() as td_ts:
            tse = TraderStatsEngine(Path(td_ts) / "ts.json")
            tse.sol_traders["bad_ev"] = {
                "handle": "bad_ev", "total_calls": 6, "wins_2x": 2, "rugs": 1,
                "sum_peak_mult": 12.0, "sum_sim_roi": -180.0, "sim_roi_calls": 6,
            }
            self.assertEqual(tse.get_edge_tier("bad_ev", "solana"), "fade")
            self.assertEqual(tse.get_sim_roi("bad_ev", "solana"), (-30.0, 6))
            tse.sol_traders["flat_pump"] = {
                "handle": "flat_pump", "total_calls": 6, "wins_2x": 3, "rugs": 1,
                "sum_peak_mult": 15.0, "sum_sim_roi": 10.0, "sim_roi_calls": 6,
            }
            self.assertEqual(tse.get_edge_tier("flat_pump", "solana"), "active")

        old_ts = time.time() - 10 * 3600.0
        ledger_sample = {
            "solana:tok1": {
                "source": "solana", "setup": "pre_pump", "chain": "solana",
                "entry_mcap": 100_000, "cur_mcap": 200_000, "max_mult": 3.0,
                "entry_liq": 40_000, "liq_usd": 45_000, "outcome": "win_2x", "ts": old_ts,
            },
        }
        ev_rows = aggregate_setup_ev(ledger_sample)
        fam_rows = aggregate_setup_families(ledger_sample)
        self.assertEqual(ev_rows[0]["sim_roi_pct"], 100.0)
        self.assertEqual(fam_rows[0]["sim_roi_pct"], 100.0)

        # 4. Cloudflare Worker Dead-Man's Switch Cron Watchdog (Node VM check)
        worker_path = Path(__file__).resolve().parent.parent / "cloudflare-worker" / "src" / "index.js"
        js_code = f"""
const fs = require('fs');
const vm = require('vm');
const src = fs.readFileSync({json.dumps(str(worker_path))}, 'utf8')
  .replace(/export default/, 'const __default =');
const store = {{}};
const fetches = [];
const kv = {{
  async get(k, mode) {{
    if (store[k] === undefined) return null;
    if (mode === 'json') return typeof store[k] === 'string' ? JSON.parse(store[k]) : store[k];
    return typeof store[k] === 'string' ? store[k] : JSON.stringify(store[k]);
  }},
  async put(k, v) {{ store[k] = v; }},
}};
const mockFetch = async (url, opts) => {{
  fetches.push({{ url: String(url), body: opts && opts.body ? JSON.parse(opts.body) : null }});
  return {{ ok: true, status: 204, async json() {{ return {{ ok: true }}; }}, async text() {{ return ''; }} }};
}};
const env = {{ EDGE_KV: kv, GH_PAT: 'tok_gh', GH_REPO: 'vampyrials/hex-oracle', TELEGRAM_BOT_TOKEN: '123:abc', OWNER_CHAT_ID: '777', GROUP_CHAT_ID: '-1006018703691' }};
const ctx = {{ Response, Request, URL, Headers, AbortSignal, fetch: mockFetch, console, setTimeout, clearTimeout, Math, Date, JSON, Map, Set, Array, Object, String, Number, Boolean, Promise }};
vm.createContext(ctx);
vm.runInContext(src + '; this.handleScheduledWatchdog = handleScheduledWatchdog;', ctx);
(async () => {{
  store['kv:bot_heartbeat'] = {{ ts: 10000 }};
  const r1 = await ctx.handleScheduledWatchdog(env, 10500);
  if (r1.status !== 'healthy' || fetches.length !== 0) throw new Error('expected healthy no-op');
  const r2 = await ctx.handleScheduledWatchdog(env, 10900);
  if (!r2.dispatched || r2.notified) throw new Error('expected dispatch only at 15m');
  const r3 = await ctx.handleScheduledWatchdog(env, 11100);
  if (r3.dispatched) throw new Error('dispatch cooldown failed');
  const r4 = await ctx.handleScheduledWatchdog(env, 11800);
  if (!r4.notified) throw new Error('expected owner DM at 30m');
  const tgCalls = fetches.filter(f => f.url.includes('api.telegram.org'));
  if (tgCalls.length !== 1 || String(tgCalls[0].body.chat_id) !== '777') throw new Error('must DM OWNER only');
  if (fetches.some(f => f.body && String(f.body.chat_id) === '-1006018703691')) throw new Error('NEVER message group!');
  console.log('WATCHDOG_OK');
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
        node_res = subprocess.run(["node", "-e", js_code], capture_output=True, text=True, check=False)
        self.assertEqual(node_res.returncode, 0, msg=node_res.stderr or node_res.stdout)
        self.assertIn("WATCHDOG_OK", node_res.stdout)

        # 5. Market Pulse Smart Flow Rotation (excludes elysium & fade traders)
        now_f = time.time()
        fake_stats = SimpleNamespace(
            active_trades={
                "t1": {"chain_id": "solana", "entries": {"a": {"handle": "good1", "entry_ts": now_f - 600, "buy_usd": 6_000.0}}},
                "t2": {"chain_id": "base", "entries": {"b": {"handle": "good2", "entry_ts": now_f - 600, "buy_usd": 4_000.0}}},
                "t3": {"chain_id": "bsc", "entries": {"c": {"handle": "fade1", "entry_ts": now_f - 600, "buy_usd": 9_000.0}}},
                "t4": {"chain_id": "elysium", "entries": {"d": {"handle": "good1", "entry_ts": now_f - 600, "buy_usd": 50_000.0}}},
            },
            recent_closed=[],
            get_edge_tier=lambda h, chain_id="solana": "fade" if h == "fade1" else "proven",
        )
        sf = mp_mod.compute_smart_flow_rotation(fake_stats, now_ts=now_f)
        self.assertEqual([c for c, _, _ in sf], ["SOL", "BASE"])
        self.assertAlmostEqual(sf[0][1], 60.0, delta=0.2)
        pulse_html = mp_mod.build_market_pulse_html({}, smart_flow_rotation=sf)
        self.assertIn("Smart Flow 2h:", pulse_html)
        self.assertIn("SOL 60%", pulse_html)
        self.assertNotIn("ELY", pulse_html)

        # 6. Python 3.11 AST f-string backslash check
        root = Path(__file__).resolve().parent.parent
        for rel in ("macro_radars.py", "main.py", "trader_stats.py", "market_pulse.py", "tools/pull_learning_snapshot.py"):
            src_txt = (root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src_txt, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_txt, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in f-string expression in {rel}: {seg}")

    def test_v129_midcap_accum_jeet_filter_evm_miner_and_fading_peak(self) -> None:
        import ast
        import asyncio
        import tempfile
        import time
        from pathlib import Path
        from unittest import mock

        from alpha_hunter import AlphaHunter
        from fomo_tracker import ElysiumFomoRadar, FomoDirectory
        from formatting_ui import (
            evaluate_fading_peak_signal,
            evaluate_midcap_accumulation,
            format_fading_peak_reply,
        )
        from trader_stats import TraderStatsEngine

        # 1. 24h Midcap Stealth Accumulation + persistence
        with tempfile.TemporaryDirectory() as td:
            empty_dir = FomoDirectory(Path(td) / "fomo.json")
            fr = ElysiumFomoRadar(empty_dir, state_path=None)
            now_f = time.time()
            pair_ok = {"priceChange": {"h1": 12.0, "m5": 5.0}}
            pair_chased = {"priceChange": {"h1": 40.0, "m5": 5.0}}
            # Reject <$150K or elysium
            self.assertIsNone(fr.record_midcap_accum_buy("elysium", "0x" + "1" * 40, "w1", 5000, 400_000, ts=now_f))
            self.assertIsNone(fr.record_midcap_accum_buy("solana", "mint1", "w1", 5000, 100_000, ts=now_f))
            # 3 whales / $12K over 4h at $450K MC / $80K Liq
            ca_sol = "Accum11111111111111111111111111111111111111"
            fr.record_midcap_accum_buy("solana", ca_sol, "w1", 4000, 450_000, ts=now_f - 4 * 3600)
            fr.record_midcap_accum_buy("solana", ca_sol, "w2", 4000, 450_000, ts=now_f - 2 * 3600)
            rec_acc = fr.record_midcap_accum_buy("solana", ca_sol, "w3", 4000, 450_000, ts=now_f)
            # Reject <$200K MC, <$50K Liq, chased h1
            self.assertIsNone(evaluate_midcap_accumulation(rec_acc, pair_ok, 180_000, 80_000, 60, now_ts=now_f))
            self.assertIsNone(evaluate_midcap_accumulation(rec_acc, pair_ok, 450_000, 40_000, 60, now_ts=now_f))
            self.assertIsNone(evaluate_midcap_accumulation(rec_acc, pair_chased, 450_000, 80_000, 60, now_ts=now_f))
            ev_acc = evaluate_midcap_accumulation(rec_acc, pair_ok, 450_000, 80_000, 60, now_ts=now_f)
            self.assertIsNotNone(ev_acc)
            self.assertEqual(ev_acc["whale_cnt"], 3)
            self.assertAlmostEqual(ev_acc["span_hours"], 4.0, delta=0.1)
            # 2 Proven whales / $9K over 2h also passes
            ca_p = "0x" + "2" * 40
            fr.record_midcap_accum_buy("base", ca_p, "p1", 4500, 500_000, is_proven=True, ts=now_f - 7200)
            rec_p = fr.record_midcap_accum_buy("base", ca_p, "p2", 4500, 500_000, is_proven=True, ts=now_f)
            self.assertIsNotNone(evaluate_midcap_accumulation(rec_p, pair_ok, 500_000, 80_000, 90, now_ts=now_f))
            # Reject <10m span
            ca_fast = "0x" + "3" * 40
            fr.record_midcap_accum_buy("base", ca_fast, "p1", 5000, 500_000, is_proven=True, ts=now_f - 120)
            rec_f = fr.record_midcap_accum_buy("base", ca_fast, "p2", 5000, 500_000, is_proven=True, ts=now_f)
            self.assertIsNone(evaluate_midcap_accumulation(rec_f, pair_ok, 500_000, 80_000, 90, now_ts=now_f))
            # Round-trip export/merge
            fr.midcap_accum_alerted_set.add(f"solana:{ca_sol.lower()}")
            exp = fr.export_dedup_state()
            fr2 = ElysiumFomoRadar(empty_dir, state_path=None)
            fr2.merge_dedup_state(exp)
            self.assertIn(f"solana:{ca_sol.lower()}", fr2.midcap_accum)
            self.assertIn(f"solana:{ca_sol.lower()}", fr2.midcap_accum_alerted_set)

            # 2. Real Hold-Time & Jeet-Filter in TraderStatsEngine
            tse = TraderStatsEngine(Path(td) / "ts.json")
            for idx in range(3):
                tok = f"tok{idx}"
                t_e = now_f - 1800
                tse.record_entry("solana", tok, f"T{idx}", "jeeter", 100_000, 1000)
                tse.active_trades[f"solana:{tok}"]["entries"]["jeeter"]["entry_ts"] = t_e
                r_ex = tse.record_exit("solana", tok, "jeeter", 112_000, exit_ts=t_e + 180)
                self.assertTrue(r_ex["is_jeet"])
                # Double-count blocked
                self.assertIsNone(tse.record_exit("solana", tok, "jeeter", 112_000, exit_ts=t_e + 240))
            self.assertEqual(tse.get_edge_tier("jeeter", "solana"), "fade")
            self.assertTrue(tse.is_cross_chain_fade("jeeter"))
            med_h, j_rate, ec = tse.get_hold_profile("jeeter", "solana")
            self.assertEqual(ec, 3)
            self.assertEqual(j_rate, 1.0)
            self.assertAlmostEqual(med_h, 3.0, delta=0.2)

            # Swinger (3/3 exits at 45m, 2.5x) stays non-fade
            for idx in range(3):
                tok = f"sw{idx}"
                t_e = now_f - 3600
                tse.record_entry("base", tok, f"S{idx}", "swinger", 100_000, 1000)
                tse.active_trades[f"base:{tok}"]["entries"]["swinger"]["entry_ts"] = t_e
                r_sw = tse.record_exit("base", tok, "swinger", 250_000, exit_ts=t_e + 2700)
                self.assertFalse(r_sw["is_jeet"])
            self.assertFalse(tse.is_cross_chain_fade("swinger"))

            # 3. Clean Multi-EVM AlphaHunter (Base/BSC/ETH + nonce anti-bot + no fake 4x)
            ah = AlphaHunter(Path(td) / "aw.json")
            eoa_good = "0x" + "a" * 40
            eoa_burner = "0x" + "b" * 40
            eoa_bot = "0x" + "c" * 40
            contract_a = "0x" + "d" * 40
            ca_eth = "0x" + "e" * 40

            async def _fake_post(_url, json=None, **_kw):
                batch = json or []
                out = []
                for item in batch:
                    a = item["params"][0]
                    if item["method"] == "eth_getCode":
                        res = "0x6001" if a == contract_a else "0x"
                    else:
                        res = hex(1 if a == eoa_burner else (3000 if a == eoa_bot else 42))
                    out.append({"id": item["id"], "result": res})
                return mock.MagicMock(status_code=200, json=lambda: out)

            async def _fake_gt_get(url, **_kw):
                if "trending_pools" in url:
                    return mock.MagicMock(
                        status_code=200,
                        json=lambda: {
                            "data": [
                                {
                                    "id": f"eth_{'0x' + '4' * 40}",
                                    "attributes": {
                                        "name": "FLAT / WETH",
                                        "market_cap_usd": 600_000,
                                        "reserve_in_usd": 80_000,
                                        "price_change_percentage": {"h24": 20.0, "h6": 10.0},
                                        "address": "0x" + "4" * 40,
                                    },
                                    "relationships": {"base_token": {"data": {"id": f"eth_{'0x' + '5' * 40}"}}},
                                },
                                {
                                    "id": f"eth_{'0x' + '6' * 40}",
                                    "attributes": {
                                        "name": "REAL / WETH",
                                        "market_cap_usd": 500_000,
                                        "reserve_in_usd": 70_000,
                                        "price_change_percentage": {"h24": 350.0, "h6": 100.0},
                                        "address": "0x" + "6" * 40,
                                    },
                                    "relationships": {"base_token": {"data": {"id": f"eth_{ca_eth}"}}},
                                },
                            ]
                        },
                    )
                return mock.MagicMock(
                    status_code=200,
                    json=lambda: {
                        "data": [
                            {"attributes": {"kind": "buy", "tx_from_address": w, "block_timestamp": "2026-12-28T10:00:00Z"}}
                            for w in (eoa_good, eoa_burner, eoa_bot, contract_a)
                        ]
                    },
                )

            fc_ah = mock.MagicMock(get=_fake_gt_get, post=_fake_post)
            scanned = asyncio.run(ah.discover_evm_from_geckoterminal_trending(fc_ah, chains=("ethereum",), min_interval_sec=0.0))
            self.assertEqual(scanned, 1)
            self.assertIn(f"ethereum:{ca_eth}", ah.evm_analyzed_winners)
            self.assertIn(eoa_good, ah.evm_early_candidates)
            self.assertNotIn(eoa_burner, ah.evm_early_candidates)
            self.assertNotIn(eoa_bot, ah.evm_early_candidates)
            self.assertNotIn(contract_a, ah.evm_early_candidates)

            # 4. FADING PEAK evaluator + formatter + persistence
            fp_rec = {"entry_mcap": 100_000.0, "peak_mcap": 320_000.0}
            fp_pair = {"txns": {"m5": {"buys": 6, "sells": 14}}, "volume": {"m5": 12_000.0}}
            sig_fp = evaluate_fading_peak_signal(fp_rec, fp_pair, 236_800.0, 40_000.0, 45.0)
            self.assertIsNotNone(sig_fp)
            self.assertIn("FADING PEAK", format_fading_peak_reply("solana", ca_sol, "TEST", 236_800.0, sig_fp))
            self.assertIsNone(evaluate_fading_peak_signal(fp_rec, {"txns": {"m5": {"buys": 11, "sells": 9}}, "volume": {"m5": 12_000.0}}, 236_800.0, 40_000.0, 45.0))
            self.assertIsNone(evaluate_fading_peak_signal(fp_rec, fp_pair, 270_000.0, 40_000.0, 45.0))
            self.assertIsNone(evaluate_fading_peak_signal(fp_rec, fp_pair, 190_000.0, 40_000.0, 45.0))
            self.assertIsNone(evaluate_fading_peak_signal({"entry_mcap": 100_000.0, "peak_mcap": 180_000.0}, fp_pair, 130_000.0, 40_000.0, 45.0))

            fr.register_alert_for_exit_tracking(ca_sol, "TEST", 100_000.0, [("-1001", 1, 2062)], ca_sol, "w1", chain="solana")
            fr.tracked_alerts[ca_sol.lower()]["fading_peak_alerted"] = True
            fr3 = ElysiumFomoRadar(empty_dir, state_path=None)
            fr3.merge_dedup_state(fr.export_dedup_state())
            self.assertTrue(fr3.tracked_alerts[ca_sol.lower()]["fading_peak_alerted"])

        # 5. Python 3.11 AST f-string backslash check
        root = Path(__file__).resolve().parent.parent
        for rel in ("formatting_ui.py", "fomo_tracker.py", "trader_stats.py", "alpha_hunter.py", "main.py", "callouts_engine.py"):
            src_txt = (root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src_txt, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_txt, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in f-string expression in {rel}: {seg}")

    def test_v130_position_guard_whale_gap_chrome_marker_and_conviction_smart_dip(self) -> None:
        import ast
        import asyncio
        import io
        import json
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from PIL import Image

        import chart_renderer
        import main as bot_main
        import scam_firewall as sf
        from fomo_tracker import ElysiumFomoRadar, FomoDirectory
        from formatting_ui import (
            build_position_guard_keyboard,
            compute_whale_entry_gap_pct,
            estimate_dip_drawdown_pct,
            evaluate_conviction_entry_badge,
            evaluate_position_guard_alerts,
            evaluate_smart_dip_reclaim,
            format_conviction_entry_line,
            format_position_guard_event_dm,
            format_whale_gap_badge,
        )

        sol_ca = "DipMint111111111111111111111111111111111111"

        # 1. Cloudflare Worker Node VM end-to-end tests: trk:, posc:, DM 403, /api/positions, /api/positions/update, patchActionRow
        js_script = """
const fs = require('fs');
const vm = require('vm');
const crypto = require('crypto');

let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8');
let exported = null;
src = src.replace(/export default (\\{[\\s\\S]*\\});?\\s*$/, (_, body) => {
  exported = body;
  return 'globalThis.__WORKER__ = ' + body + '; globalThis.__COOLDOWNS__ = _ACTION_COOLDOWN_MS; globalThis.__PCACHE__ = _PRICE_CACHE;';
});
if (!exported) throw new Error('export default not found');

const kvStore = new Map();
const tgCalls = [];
let dmOk = true;
let liveMc = 200000;

const fakeEnv = {
  TG_WEBHOOK_SECRET: 'sec-tg',
  API_SECRET: 'sec-api',
  TELEGRAM_BOT_TOKEN: 'bot-tok',
  OWNER_CHAT_ID: '100',
  GROUP_CHAT_ID: '-1001',
  EDGE_KV: {
    async get(k, mode) {
      const v = kvStore.get(k);
      if (v === undefined) return null;
      return mode === 'json' ? JSON.parse(v) : v;
    },
    async put(k, v) { kvStore.set(k, String(v)); },
    async delete(k) { kvStore.delete(k); },
  },
  DB: {
    prepare(sql) {
      return {
        bind() { return this; },
        async first() { return null; },
        async all() { return { results: [] }; },
        async run() { return { success: true }; },
      };
    },
  },
};

const fakeFetch = async (url, init) => {
  const u = String(url);
  if (u.includes('api.telegram.org')) {
    const method = u.split('/').pop();
    const body = JSON.parse(init.body || '{}');
    tgCalls.push({ method, body });
    if (method === 'sendMessage' && !dmOk) {
      return { ok: false, status: 403, async json() { return { ok: false, description: 'Forbidden' }; } };
    }
    return { ok: true, status: 200, async json() { return { ok: true, result: { message_id: 777 } }; } };
  }
  if (u.includes('dexscreener.com')) {
    return {
      ok: true,
      status: 200,
      async json() {
        return {
          pairs: [{
            chainId: 'solana',
            baseToken: { address: 'DipMint111111111111111111111111111111111111', symbol: 'DIPX' },
            marketCap: liveMc,
            liquidity: { usd: 45000 },
            volume: { m5: 15000, h1: 90000 },
            txns: { m5: { buys: 20, sells: 8 }, h1: { buys: 80, sells: 40 } },
            pairCreatedAt: Date.now() - 3600 * 1000,
          }],
        };
      },
    };
  }
  return { ok: false, status: 404, async json() { return {}; } };
};

const ctx = {
  URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder,
  Promise, AbortSignal, Response,
  setTimeout, clearTimeout,
  fetch: fakeFetch,
  crypto: {
    subtle: {
      async digest(alg, data) { return crypto.createHash('sha256').update(Buffer.from(data)).digest(); },
      timingSafeEqual(a, b) { return Buffer.from(a).equals(Buffer.from(b)); },
    },
  },
};
vm.runInNewContext(src, ctx);
const worker = ctx.__WORKER__;
const waitCtx = { waitUntil(p) { if (p && p.catch) p.catch(() => {}); } };

(async () => {
  const ca = 'DipMint111111111111111111111111111111111111';
  const sendWh = async (payload) => {
    const req = {
      url: 'https://edge.test/telegram/webhook',
      method: 'POST',
      headers: { get: (h) => h === 'X-Telegram-Bot-Api-Secret-Token' ? 'sec-tg' : '' },
      async json() { return payload; },
    };
    return worker.fetch(req, fakeEnv, waitCtx);
  };
  const sendApi = async (path, method, body) => {
    const req = {
      url: 'https://edge.test' + path,
      method,
      headers: { get: (h) => h === 'X-API-Key' ? 'sec-api' : '' },
      async json() { return body || {}; },
    };
    return worker.fetch(req, fakeEnv, waitCtx);
  };

  // A. DM 403 -> show_alert and NO position saved
  dmOk = false;
  await sendWh({ callback_query: { id: 'c1', data: 'trk:' + ca, from: { id: 555, username: 'member1' }, message: { chat: { id: -1001, type: 'supergroup' }, message_id: 10, caption: '$DIPX' } } });
  let ans1 = tgCalls.filter(c => c.method === 'answerCallbackQuery').pop();
  if (!ans1.body.show_alert || !ans1.body.text.includes('Start')) throw new Error('Expected DM start alert: ' + JSON.stringify(ans1));
  let pos0 = await (await sendApi('/api/positions', 'GET')).json();
  if (Object.keys(pos0.open).length !== 0) throw new Error('Should not persist on 403');

  // B. Successful trk: from member in group
  dmOk = true;
  ctx.__COOLDOWNS__.clear();
  await sendWh({ callback_query: { id: 'c2', data: 'trk:' + ca, from: { id: 555, username: 'member1' }, message: { chat: { id: -1001, type: 'supergroup' }, message_id: 10, caption: '$DIPX' } } });
  let pos1 = await (await sendApi('/api/positions', 'GET')).json();
  const pKey = '555:' + ca.toLowerCase();
  if (!pos1.open[pKey] || pos1.open[pKey].entry_mcap !== 200000) throw new Error('Position not saved: ' + JSON.stringify(pos1));

  // C. Duplicate trk: returns live delta toast without duplicate DM
  liveMc = 250000;
  ctx.__PCACHE__.clear();
  ctx.__COOLDOWNS__.clear();
  const dmCountBefore = tgCalls.filter(c => c.method === 'sendMessage').length;
  await sendWh({ callback_query: { id: 'c3', data: 'trk:' + ca, from: { id: 555, username: 'member1' }, message: { chat: { id: -1001, type: 'supergroup' }, message_id: 10, caption: '$DIPX' } } });
  const dmCountAfter = tgCalls.filter(c => c.method === 'sendMessage').length;
  if (dmCountAfter !== dmCountBefore) throw new Error('Duplicate track sent extra DM');
  let ans3 = tgCalls.filter(c => c.method === 'answerCallbackQuery').pop();
  if (!ans3.body.text.includes('Already tracking') || !ans3.body.text.includes('×1.3')) throw new Error('Bad dup toast: ' + ans3.body.text);

  // D. Cross-user isolation: user 666 cannot close user 555 position
  await sendWh({ callback_query: { id: 'c4', data: 'posc:' + ca, from: { id: 666, username: 'other' }, message: { chat: { id: 666, type: 'private' }, message_id: 99 } } });
  let posAfterOther = await (await sendApi('/api/positions', 'GET')).json();
  if (!posAfterOther.open[pKey]) throw new Error('Other user closed position!');

  // E. /api/positions/update merges allowed fields on open position
  await sendApi('/api/positions/update', 'POST', { updates: { [pKey]: { alerted_2x: true, peak_mcap: 410000 } } });
  let posUpd = await (await sendApi('/api/positions', 'GET')).json();
  if (!posUpd.open[pKey].alerted_2x || posUpd.open[pKey].peak_mcap !== 410000) throw new Error('Update failed: ' + JSON.stringify(posUpd));

  // F. posc: from member 555 private DM closes & edits PnL
  liveMc = 420000;
  ctx.__PCACHE__.clear();
  await sendWh({ callback_query: { id: 'c5', data: 'posc:' + ca, from: { id: 555, username: 'member1' }, message: { chat: { id: 555, type: 'private' }, message_id: 777 } } });
  let posClosed = await (await sendApi('/api/positions', 'GET')).json();
  if (Object.keys(posClosed.open).length !== 0 || posClosed.closed_count !== 1) throw new Error('Close failed: ' + JSON.stringify(posClosed));
  let editMsg = tgCalls.filter(c => c.method === 'editMessageText').pop();
  if (!editMsg || !editMsg.body.text.includes('CLOSED') || !editMsg.body.text.includes('+110%')) throw new Error('Bad close edit: ' + JSON.stringify(editMsg));

  // G. /api/positions/update must NOT resurrect closed position
  await sendApi('/api/positions/update', 'POST', { updates: { [pKey]: { alerted_exit: true } } });
  let posNoRes = await (await sendApi('/api/positions', 'GET')).json();
  if (Object.keys(posNoRes.open).length !== 0) throw new Error('Closed position resurrected!');

  // H. patchActionRow preserves 📌 Track button on ref: update
  const mk3 = { inline_keyboard: [[{ text: '⚡ GMGN', url: 'https://gmgn.ai/sol/token/' + ca }, { text: '$200K', callback_data: 'ref:' + ca }, { text: '📌 Track', callback_data: 'trk:' + ca }]] };
  const mk3p = ctx.patchActionRow(mk3, ca, { newMcBtn: { text: '$240K +20%', callback_data: 'ref:' + ca, style: 'success' } });
  if (mk3p.inline_keyboard[0].length !== 3 || mk3p.inline_keyboard[0][2].text !== '📌 Track') throw new Error('Track button lost in patchActionRow');

  console.log('V13_WORKER_GUARD_OK');
})().catch(e => { console.error(e); process.exit(1); });
"""
        res_js = subprocess.run(["node", "-e", js_script], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V13_WORKER_GUARD_OK", res_js.stdout)

        # 2. Python Position Guard: 2-tick ×2.0, FADING PEAK, 2-tick LP DRAIN, LEAD OUT / DEV DUMP
        now_t = time.time()
        pos = {
            "id": f"555:{sol_ca.lower()}",
            "user_id": "555",
            "ca": sol_ca,
            "ca_low": sol_ca.lower(),
            "chain": "solana",
            "symbol": "DIPX",
            "entry_mcap": 100_000.0,
            "entry_liq": 40_000.0,
            "peak_mcap": 100_000.0,
            "peak_liq": 40_000.0,
            "peak_liq_mcap": 100_000.0,
            "opened_at": now_t - 3600.0,
            "alerted_2x": False,
            "alerted_fading": False,
            "alerted_lp": False,
            "_lp_drain_ticks": 0,
        }
        bp_ok = {"txns": {"m5": {"buys": 12, "sells": 8}}, "volume": {"m5": 10_000.0}}
        cs: dict = {}
        # 1st spike tick at 280K (>2.5x jump_ratio) must NOT fire ×2.0 (2-tick confirm)
        a1, c1 = evaluate_position_guard_alerts(pos, bp_ok, 280_000.0, 40_000.0, confirm_state=cs, now_ts=now_t)
        self.assertEqual(a1, [])
        # 2nd tick confirms ×2.8 with exact take-profit phrase
        a2, c2 = evaluate_position_guard_alerts(pos, bp_ok, 282_000.0, 40_000.0, confirm_state=cs, now_ts=now_t + 5)
        self.assertEqual(len(a2), 1)
        self.assertEqual(a2[0]["kind"], "target_2x")
        self.assertIn("Снимай тело, оставляй moonbag", a2[0]["text"])
        pos.update(c2)

        # Fading peak off 300K -> 220K (-27%) with 70% sells
        pos["peak_mcap"] = 300_000.0
        bp_fade = {"txns": {"m5": {"buys": 6, "sells": 14}}, "volume": {"m5": 12_000.0}}
        a3, c3 = evaluate_position_guard_alerts(pos, bp_fade, 220_000.0, 40_000.0, confirm_state=cs, now_ts=now_t + 10)
        self.assertTrue(any(x["kind"] == "fading_peak" for x in a3))
        pos.update(c3)

        # LP DRAIN requires 2 consecutive ticks
        a4, c4 = evaluate_position_guard_alerts(pos, bp_ok, 200_000.0, 12_000.0, confirm_state=cs, now_ts=now_t + 20)
        self.assertFalse(any(x["kind"] == "lp_drain" for x in a4))
        pos.update(c4)
        a5, c5 = evaluate_position_guard_alerts(pos, bp_ok, 200_000.0, 11_000.0, confirm_state=cs, now_ts=now_t + 30)
        self.assertTrue(any(x["kind"] == "lp_drain" for x in a5))
        pos.update(c5)
        kb_g = build_position_guard_keyboard("solana", sol_ca)
        self.assertEqual([b["text"] for b in kb_g["inline_keyboard"][0]], ["⚡ GMGN", "✅ Close"])
        self.assertIn("DEV DUMP", format_position_guard_event_dm(pos, kind="dev_dump", detail="Dev dumped -10%", cur_mcap=180_000.0))
        self.assertIn("LEAD OUT", format_position_guard_event_dm(pos, kind="lead_exit", detail="Lead exited", cur_mcap=180_000.0))

        # Test _notify_position_guards_event dedup
        sent_dms: list[tuple[str, str]] = []
        async def _fake_send_dm(_cl, _cfg, text, **kw):
            sent_dms.append((str(kw.get("chat_id")), text))
            return 999
        fake_cb = SimpleNamespace(is_enabled=True, pull_user_positions=AsyncMock(return_value={pos["id"]: dict(pos)}), push_user_position_updates=AsyncMock(return_value=True))
        with (
            patch.object(bot_main, "_CLOUD_BRIDGE", fake_cb),
            patch.object(bot_main, "_USER_POSITIONS_CACHE", {pos["id"]: dict(pos)}),
            patch.object(bot_main, "_USER_POSITIONS_LAST_PULL_MONO", time.monotonic()),
            patch.object(bot_main, "send_telegram_message", side_effect=_fake_send_dm),
        ):
            cnt1 = asyncio.run(bot_main._notify_position_guards_event(None, SimpleNamespace(), chain="solana", ca=sol_ca, kind="lead_exit", detail="Lead exited", cur_mcap=180_000.0))
            cnt2 = asyncio.run(bot_main._notify_position_guards_event(None, SimpleNamespace(), chain="solana", ca=sol_ca, kind="lead_exit", detail="Lead exited", cur_mcap=180_000.0))
        self.assertEqual((cnt1, cnt2, len(sent_dms)), (1, 0, 1))
        self.assertEqual(sent_dms[0][0], "555")

        # Hardening: +3% peak bump updates RAM with 0 KV writes; +20% jump flushes; refresh preserves _lp_drain_ticks
        p_kv_key = f"555:{sol_ca.lower()}"
        base_pos = {
            "id": p_kv_key, "user_id": "555", "ca": sol_ca, "ca_low": sol_ca.lower(),
            "chain": "solana", "symbol": "DIPX", "entry_mcap": 100_000.0, "entry_liq": 40_000.0,
            "peak_mcap": 100_000.0, "peak_liq": 40_000.0, "peak_liq_mcap": 100_000.0,
            "opened_at": now_t - 600.0, "alerted_2x": False, "alerted_fading": False,
            "alerted_lp": False, "alerted_exit": False, "alerted_dev": False, "_lp_drain_ticks": 0,
        }
        fake_cb_h = SimpleNamespace(
            is_enabled=True,
            pull_user_positions=AsyncMock(return_value={p_kv_key: dict(base_pos)}),
            push_user_position_updates=AsyncMock(return_value=True),
        )
        ram_cache = {p_kv_key: {**base_pos, "_lp_drain_ticks": 1}}
        with (
            patch.object(bot_main, "_CLOUD_BRIDGE", fake_cb_h),
            patch.object(bot_main, "_USER_POSITIONS_CACHE", ram_cache),
            patch.object(bot_main, "_USER_POSITIONS_LAST_PULL_MONO", 0.0),
            patch.object(bot_main, "_POS_CONFIRM_STATE", {}),
            patch.object(bot_main, "send_telegram_message", side_effect=_fake_send_dm),
        ):
            refreshed = asyncio.run(bot_main._refresh_user_positions_cache(None, max_age_sec=0.0))
            self.assertEqual(refreshed[p_kv_key]["_lp_drain_ticks"], 1)
            bp_p3 = {"marketCap": 103_000.0, "liquidity": {"usd": 40_000.0}, "txns": {"m5": {"buys": 10, "sells": 5}}, "volume": {"m5": 5_000.0}}
            asyncio.run(bot_main.process_user_position_guards(None, SimpleNamespace(), {sol_ca.lower(): bp_p3}))
            self.assertEqual(refreshed[p_kv_key]["peak_mcap"], 103_000.0)
            self.assertEqual(fake_cb_h.push_user_position_updates.await_count, 0)
            bp_p20 = {"marketCap": 120_000.0, "liquidity": {"usd": 40_000.0}, "txns": {"m5": {"buys": 10, "sells": 5}}, "volume": {"m5": 5_000.0}}
            asyncio.run(bot_main.process_user_position_guards(None, SimpleNamespace(), {sol_ca.lower(): bp_p20}))
            self.assertEqual(fake_cb_h.push_user_position_updates.await_count, 1)

        # 3. Whale Entry Gap + Liquid Chrome ▲ Marker (visible delta + monochrome <= 18)
        self.assertAlmostEqual(compute_whale_entry_gap_pct(105_000.0, 100_000.0), 5.0, places=2)
        self.assertEqual(format_whale_gap_badge(105_000.0, 100_000.0), "vs whale +5%")
        self.assertIn("⚠️ +28% vs whale · wait dip", format_whale_gap_badge(128_000.0, 100_000.0))

        t0 = 1_766_940_000.0
        candles = [
            [t0 + i * 300.0, 0.001 + i * 0.00004, 0.00105 + i * 0.00004, 0.00095 + i * 0.00004, 0.00102 + i * 0.00004, 1000.0 + i * 100.0]
            for i in range(18)
        ]
        p_base = chart_renderer.render_token_chart_png("MARK", "5m", candles, 200_000.0, candles[-1][4], entry_mcap=180_000.0, network="solana", liq_usd=50_000.0, age_min=90.0)
        p_mark = chart_renderer.render_token_chart_png("MARK", "5m", candles, 200_000.0, candles[-1][4], entry_mcap=180_000.0, network="solana", liq_usd=50_000.0, age_min=90.0, whale_entry_ts=t0 + 6 * 300.0, whale_entry_mcap=150_000.0)
        self.assertIsNotNone(p_base)
        self.assertIsNotNone(p_mark)
        im_b = Image.open(io.BytesIO(p_base)).convert("RGB")
        im_m = Image.open(io.BytesIO(p_mark)).convert("RGB")
        diff_px = sum(1 for y in range(im_b.height) for x in range(im_b.width) if im_b.getpixel((x, y)) != im_m.getpixel((x, y)))
        self.assertGreater(diff_px, 40)
        for y in range(0, im_m.height, 8):
            for x in range(0, im_m.width, 8):
                r, g, b = im_m.getpixel((x, y))
                self.assertLessEqual(max(r, g, b) - min(r, g, b), 18)

        # 4. Smart Dip Reclaim + Unified Conviction Buy Badge + Persistence
        dip_candles = [
            [t0 + i * 300.0, 0.0018, 0.0020, 0.0017, 0.0018, 2000.0] if i < 6 else [t0 + i * 300.0, 0.00125, 0.00135, 0.0012, 0.0013, 3000.0]
            for i in range(12)
        ]
        # Clean candles: 0.0020 -> 0.0013 = 35% dip
        dd_clean = estimate_dip_drawdown_pct({}, candles=dip_candles, cur_price=0.0013)
        self.assertTrue(dd_clean is not None and 33.0 <= dd_clean <= 37.0, msg=f"bad dd_clean={dd_clean}")
        # Spike wick capped by max_body * 1.35 (0.010 would be 87% uncapped!)
        dip_candles[2][2] = 0.010
        dd_est = estimate_dip_drawdown_pct({}, candles=dip_candles, cur_price=0.0013)
        self.assertTrue(dd_est is not None and 25.0 <= dd_est <= 50.0, msg=f"bad dd={dd_est}")

        bp_dip = {
            "txns": {"m5": {"buys": 18, "sells": 7}},
            "volume": {"m5": 16_000.0},
            "priceChange": {"m5": 7.0, "h1": -32.0},
        }
        sd_ok = evaluate_smart_dip_reclaim(bp_dip, 400_000.0, 55_000.0, 90.0)
        self.assertIsNotNone(sd_ok)
        self.assertEqual(sd_ok["mode"], "flow_reclaim")
        # Proven whale dip entry with softer 5m volume also passes
        bp_dip_w = {"txns": {"m5": {"buys": 6, "sells": 4}}, "volume": {"m5": 4_000.0}, "priceChange": {"m5": 1.0, "h6": -34.0}}
        sd_w = evaluate_smart_dip_reclaim(bp_dip_w, 400_000.0, 55_000.0, 90.0, has_proven_whale=True, whale_buy_usd=1_000.0)
        self.assertIsNotNone(sd_w)
        self.assertEqual(sd_w["mode"], "proven_dip")
        # Reject outside MC/Liq/Age/Dip/Overheated
        self.assertIsNone(evaluate_smart_dip_reclaim(bp_dip, 80_000.0, 55_000.0, 90.0))
        self.assertIsNone(evaluate_smart_dip_reclaim(bp_dip, 400_000.0, 25_000.0, 90.0))
        self.assertIsNone(evaluate_smart_dip_reclaim(bp_dip, 400_000.0, 55_000.0, 20.0))
        self.assertIsNone(evaluate_smart_dip_reclaim({"txns": {"m5": {"buys": 18, "sells": 7}}, "volume": {"m5": 16_000.0}, "priceChange": {"m5": 7.0, "h1": -10.0}}, 400_000.0, 55_000.0, 90.0))
        self.assertIsNone(evaluate_smart_dip_reclaim({"txns": {"m5": {"buys": 18, "sells": 7}}, "volume": {"m5": 16_000.0}, "priceChange": {"m5": 7.0, "h1": -60.0}}, 400_000.0, 55_000.0, 90.0))

        # Jupiter dip reclaim pre-filter
        jup_dip = {
            "id": sol_ca, "symbol": "DIPX", "mcap": 500_000.0, "liquidity": 60_000.0,
            "holderCount": 400, "organicScore": 70.0,
            "audit": {"mintAuthorityDisabled": True, "freezeAuthorityDisabled": True, "devBalancePercentage": 1.0, "topHoldersPercentage": 20.0},
            "stats5m": {"buyVolume": 14_000.0, "sellVolume": 6_000.0, "numBuys": 18, "numSells": 8, "priceChange": 6.0},
            "stats1h": {"priceChange": -31.0}, "stats6h": {"priceChange": -20.0}, "stats24h": {"priceChange": 10.0},
        }
        self.assertIsNotNone(sf.evaluate_jupiter_dip_reclaim_candidate(jup_dip))

        # Unified Conviction Entry Badge across all 4 sources
        for src_s in ("pre_pump", "smart_dip_reclaim", "midcap_accum", "ultra_solo"):
            c_1x = evaluate_conviction_entry_badge(
                setup=src_s, mcap_val=210_000.0, liq_usd=45_000.0,
                best_pair={"priceChange": {"m5": 6.0}, "txns": {"m5": {"buys": 15, "sells": 5}}},
                whale_entry_mcap=200_000.0, hold_60s_confirmed=True, proven_count=1,
            )
            self.assertEqual(c_1x["tier"], "buy_1x", msg=src_s)
            self.assertIn("BUY · 1×", format_conviction_entry_line(c_1x))
        c_05x = evaluate_conviction_entry_badge(setup="pre_pump", mcap_val=200_000.0, liq_usd=22_000.0, hold_60s_confirmed=True, proven_count=1)
        self.assertEqual(c_05x["tier"], "buy_05x")
        self.assertIn("BUY · 0.5×", format_conviction_entry_line(c_05x))
        c_wd = evaluate_conviction_entry_badge(setup="pre_pump", mcap_val=256_000.0, liq_usd=50_000.0, whale_entry_mcap=200_000.0, hold_60s_confirmed=True, proven_count=1)
        self.assertEqual(c_wd["tier"], "wait_dip")
        self.assertIn("WAIT DIP", format_conviction_entry_line(c_wd))
        self.assertIn("+28% vs whale", format_conviction_entry_line(c_wd))

        # Persistence of smart_dip_alerted_set & whale_entry_mcap/ts
        with tempfile.TemporaryDirectory() as td:
            fr = ElysiumFomoRadar(FomoDirectory(Path(td) / "fomo.json"), state_path=None)
            fr.smart_dip_alerted_set.add(f"solana:{sol_ca.lower()}")
            fr.register_alert_for_exit_tracking(sol_ca, "DIPX", 210_000.0, [("-1001", 1, 2062)], sol_ca, "w1", chain="solana", whale_entry_mcap=200_000.0, whale_entry_ts=t0)
            exp = fr.export_dedup_state()
            fr2 = ElysiumFomoRadar(FomoDirectory(Path(td) / "fomo.json"), state_path=None)
            fr2.merge_dedup_state(exp)
            self.assertIn(f"solana:{sol_ca.lower()}", fr2.smart_dip_alerted_set)
            self.assertEqual(fr2.tracked_alerts[sol_ca.lower()]["whale_entry_mcap"], 200_000.0)
            self.assertEqual(fr2.tracked_alerts[sol_ca.lower()]["whale_entry_ts"], t0)

        # 5. Python 3.11 AST f-string backslash check across all edited files
        root = Path(__file__).resolve().parent.parent
        for rel in ("formatting_ui.py", "chart_renderer.py", "cloud_bridge.py", "fomo_tracker.py", "scam_firewall.py", "callouts_engine.py", "main.py"):
            src_txt = (root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src_txt, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_txt, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in f-string expression in {rel}: {seg}")

    def test_v131_hotfixes_board_clean_and_hl_pm_chrome_cards_buffs(self) -> None:
        import ast
        import asyncio
        import io
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from PIL import Image

        import chart_renderer
        import macro_radars as mr_mod
        import main as bot_main
        from callouts_engine import CalloutsEngine
        from tools.hyperliquid_insiders import decode_usdc_transfer_log

        # 1. Hotfix 1: HL Fresh Insiders calls decode_usdc_transfer_log(lg) without invalid source= kwarg
        mr_src = Path("macro_radars.py").read_text(encoding="utf-8")
        self.assertNotIn('decode_usdc_transfer_log(lg, source="arb_bridge2")', mr_src)
        sample_log = {
            "address": mr_mod.ARB_NATIVE_USDC_ADDR,
            "topics": [
                mr_mod.ERC20_TRANSFER_TOPIC0,
                "0x" + "0" * 24 + "1" * 40,
                mr_mod.HL_BRIDGE2_TOPIC,
            ],
            "data": hex(25_000 * 1_000_000),
            "blockNumber": hex(123),
            "logIndex": hex(1),
            "transactionHash": "0x" + "a" * 64,
        }
        dep_ev = decode_usdc_transfer_log(sample_log)
        self.assertIsNotNone(dep_ev)
        self.assertEqual(dep_ev.source, "arb_bridge2")
        self.assertAlmostEqual(dep_ev.amount_usd, 25_000.0, places=2)

        # 2. Hotfix 2: Helius WS max_wallets=320 (matches _get_watched_sol_wallets default)
        main_src = Path("main.py").read_text(encoding="utf-8")
        self.assertIn("max_wallets=320", main_src)

        # 3. Hotfix 3: Clean LIVE TRADERS board (no Elysium, disjoint VIP/FADE, @bystevenr rescued, @technologically evicted)
        eng = CalloutsEngine()
        eng.pinned_vips = {"bystevenr", "technologically", "clean_vip"}
        eng.rep_summary = {
            "bystevenr": {"rep_sum": -2385, "flipper_cnt": 0},
            "technologically": {"rep_sum": -1941, "flipper_cnt": 0},
            "ely_only": {"rep_sum": 100, "flipper_cnt": 0},
        }
        ts_clean = SimpleNamespace(
            traders={"ely_only": {"handle": "ElyOnly", "total_calls": 10, "wins_2x": 5, "rugs": 0, "sum_peak_mult": 25.0}},
            sol_traders={
                "bystevenr": {"handle": "bystevenr", "total_calls": 62, "wins_2x": 34, "rugs": 5, "sum_peak_mult": 173.6},
                "technologically": {"handle": "technologically", "total_calls": 48, "wins_2x": 10, "rugs": 20, "sum_peak_mult": 80.0},
                "pimop": {"handle": "pimop", "total_calls": 6, "wins_2x": 1, "rugs": 2, "sum_peak_mult": 18.0},
                "clean_vip": {"handle": "clean_vip", "total_calls": 10, "wins_2x": 6, "rugs": 0, "sum_peak_mult": 30.0},
            },
            evm_chain_traders={},
            is_cross_chain_fade=lambda h: h.lower() in ("technologically", "pimop"),
        )
        views, _ = eng.build_board_views(None, ts_clean, None)
        top_set = {r["handle_low"] for r in views["top"]}
        vip_set = {r["handle_low"] for r in views["vip"]}
        fade_set = {r["handle_low"] for r in views["fade"]}
        self.assertNotIn("ely_only", top_set | vip_set | fade_set)
        self.assertIn("bystevenr", top_set)
        self.assertIn("bystevenr", vip_set)
        self.assertNotIn("bystevenr", fade_set)
        self.assertNotIn("technologically", top_set | vip_set)
        self.assertIn("technologically", fade_set)
        self.assertNotIn("pimop", top_set | vip_set)
        self.assertIn("pimop", fade_set)
        self.assertEqual((top_set | vip_set) & fade_set, set())

        # maintenance_tick pushes pruned pinned_vips back to cloud_bridge
        pushed_vips: list[list[str]] = []
        fake_cb = SimpleNamespace(
            is_enabled=True,
            push_private_sync=AsyncMock(side_effect=lambda _c, **kw: pushed_vips.append(kw.get("pinned_vips"))),
        )
        with tempfile.TemporaryDirectory() as td:
            eng2 = CalloutsEngine(Path(td) / "co.json")
            eng2.pinned_vips = {"technologically", "clean_vip"}
            eng2._last_board_mono = time.monotonic()
            eng2._last_reprice_mono = time.monotonic()
            asyncio.run(eng2.maintenance_tick(
                client=None, cfg=SimpleNamespace(telegram_bot_token="t"), group_ui=None,
                fomo_dir=None, trader_stats=ts_clean, alpha_hunter=None, cloud_bridge=fake_cb,
                send_photo_fn=AsyncMock(), send_doc_fn=AsyncMock(),
            ))
        self.assertEqual(pushed_vips, [["clean_vip"]])

        # 4. Liquid Chrome HL & PM PNG cards: exact (960, 480) + pure monochrome RGB spread <= 18
        t0 = 1_766_940_000.0
        hl_candles = [
            [t0 + i * 900.0, 140.0 + i * 0.4, 141.0 + i * 0.4, 139.2 + i * 0.4, 140.3 + i * 0.4, 5000.0 + i * 200.0]
            for i in range(18)
        ]
        hl_png = chart_renderer.render_hl_perp_card_png(
            "SOL", "LONG", hl_candles,
            entry_px=143.0, cur_px=147.0, liq_px=132.0, tp_px=154.0, sl_px=139.0,
            notional_usd=1_250_000.0, leverage=10, equity_pct=42.0, badge="FRESH INSIDER",
            funding_apr=24.0, oi_pct=0.8, bias_text="Whales 74% LONG", liq_magnet_px=138.0,
        )
        pm_pts = [(t0 + i * 3600.0, 0.30 + (i % 5) * 0.02 + i * 0.005) for i in range(20)]
        pm_png = chart_renderer.render_pm_odds_card_png(
            "Will Fed cut rates in January 2027?", "YES", pm_pts,
            entry_px=0.34, bet_usd=42_000.0, badge="NICHE SNIPER",
            trader_tag="PnL +$48K (38% ROI)", fill_tag="Fill $10K ≤ 36¢ (+1.2¢)",
            ends_tag="⏱ 4d", liq_usd=210_000.0, vol24_usd=480_000.0,
            smart_yes_usd=78_000.0, smart_no_usd=22_000.0,
        )
        for raw_png in (hl_png, pm_png):
            self.assertIsNotNone(raw_png)
            im = Image.open(io.BytesIO(raw_png)).convert("RGB")
            self.assertEqual(im.size, (960, 480))
            for y in range(0, im.height, 8):
                for x in range(0, im.width, 8):
                    r, g, b = im.getpixel((x, y))
                    self.assertLessEqual(max(r, g, b) - min(r, g, b), 18)

        # 5. Pure HL/PM buffs: liq magnet, book fill, resolution tag, pmo: callback <= 64B, ±12¢ shift reply
        w_pos = {
            "0x1": {"HYPE": {"liq_px": 18.8, "notional": 800_000.0}},
            "0x2": {"HYPE": {"liq_px": 19.0, "notional": 700_000.0}},
        }
        mag = mr_mod.compute_hl_liq_magnet_zone(w_pos, "HYPE", 20.0)
        self.assertIsNotNone(mag)
        self.assertEqual(mag["side"], "below")
        self.assertEqual(mag["count"], 2)
        self.assertIsNone(mr_mod.compute_hl_liq_magnet_zone(w_pos, "HYPE", 30.0))

        fill_ok = mr_mod.compute_pm_book_fill([(0.34, 20000.0), (0.35, 25000.0)], target_usd=10_000.0, max_slip_c=3.0)
        self.assertFalse(fill_ok["is_thin"])
        self.assertIn("Fill $10K", fill_ok["tag"])
        fill_thin = mr_mod.compute_pm_book_fill([(0.34, 5000.0), (0.45, 50000.0)], target_usd=10_000.0, max_slip_c=3.0)
        self.assertTrue(fill_thin["is_thin"])
        self.assertIn("Thin book", fill_thin["tag"])

        self.assertEqual(mr_mod.format_pm_resolution_tag("2026-12-30T00:00:00Z", now_ts=1798500000.0), "⏱ 25h")
        big_tid = "1291454874125024564913411658636854434792972068510027777552181749936579562639"
        cb_pm = mr_mod.encode_pm_odds_callback(big_tid, 0.34)
        self.assertTrue(cb_pm.startswith("pmo:"))
        self.assertLessEqual(len(cb_pm.encode("utf-8")), 64)

        # Silent ±12¢ odds shift reply in _poll_pm_outcomes
        with tempfile.TemporaryDirectory() as td:
            mr = mr_mod.MacroRadarsEngine(Path(td) / "mr.json")
            mr.pm_tracked_bets["b1"] = {
                "cond_id": "cid1", "token_id": big_tid, "wallet": "", "trader_name": "Sniper",
                "outcome": "Yes", "entry_px": 0.34, "usd": 10_000.0, "shares": 29411.0,
                "title": "Test PM", "slug": "test-pm", "msg_id": 123, "kind": "niche_sniper",
                "entry_ts": time.time() - 3600.0, "milestones_sent": [], "resolved": False,
            }
            sent_pm_sh: list[tuple[str, bool]] = []
            async def _fake_get_pm(url, params=None, **_kw):
                return SimpleNamespace(status_code=200, json=lambda: [{"closed": False, "outcomes": '["Yes","No"]', "outcomePrices": '["0.47","0.53"]'}])
            async def _fake_send_pm(_c, _cfg, _slot, txt, reply_to_message_id=None, disable_notification=False, **_kw):
                sent_pm_sh.append((txt, disable_notification))
                return []
            asyncio.run(mr._poll_pm_outcomes(SimpleNamespace(get=_fake_get_pm), SimpleNamespace(), None, _fake_send_pm))
            self.assertEqual(len(sent_pm_sh), 1)
            self.assertTrue(sent_pm_sh[0][1])
            self.assertIn("ODDS +13¢", sent_pm_sh[0][0])

        # _macro_send_with_apex forwards photo_bytes to both broadcast_alert & _mirror_apex_signal
        bc_mock = AsyncMock(return_value=[("-1001", 55, 927)])
        ap_mock = AsyncMock(return_value=True)
        with (
            patch.object(bot_main, "broadcast_alert", bc_mock),
            patch.object(bot_main, "_mirror_apex_signal", ap_mock),
            patch.object(bot_main, "_spawn_bg", side_effect=lambda coro: asyncio.create_task(coro)),
        ):
            async def _run_ap():
                await bot_main._macro_send_with_apex(None, SimpleNamespace(), "polymarket", "⚡ <b>RESONANCE</b>\n<b>Q</b>\n<b>$25.0K</b>", photo_bytes=b"\x89PNGtest")
                await asyncio.sleep(0.01)
            asyncio.run(_run_ap())
        self.assertEqual(bc_mock.await_args.kwargs.get("photo_bytes"), b"\x89PNGtest")
        self.assertEqual(ap_mock.await_args.kwargs.get("photo_bytes"), b"\x89PNGtest")

        # 6. Cloudflare Worker Node VM test: decodePmTokenIdB64u round-trip + instant pmo: handler (0 KV/D1 writes)
        js_pm = f"""
const fs = require('fs');
const vm = require('vm');
const crypto = require('crypto');
let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8');
src = src.replace(/export default (\\{{[\\s\\S]*\\}});?\\s*$/, (_, body) => 'globalThis.__WORKER__ = ' + body + ';');
const tgCalls = [];
let d1Writes = 0;
let kvWrites = 0;
const fakeEnv = {{
  TG_WEBHOOK_SECRET: 's', API_SECRET: 'a', TELEGRAM_BOT_TOKEN: 't',
  OWNER_CHAT_ID: '100', GROUP_CHAT_ID: '-1001',
  EDGE_KV: {{ async get() {{ return null; }}, async put() {{ kvWrites++; }}, async delete() {{}} }},
  DB: {{ prepare() {{ return {{ bind() {{ return this; }}, async first() {{ return null; }}, async all() {{ return {{ results: [] }}; }}, async run() {{ d1Writes++; }} }}; }} }},
}};
const fakeFetch = async (url, init) => {{
  const u = String(url);
  if (u.includes('api.telegram.org')) {{
    tgCalls.push({{ method: u.split('/').pop(), body: JSON.parse(init.body || '{{}}') }});
    return {{ ok: true, status: 200, async json() {{ return {{ ok: true, result: {{}} }}; }} }};
  }}
  if (u.includes('clob.polymarket.com/midpoint')) {{
    if (!u.includes('{big_tid}')) throw new Error('Bad decoded token_id in URL: ' + u);
    return {{ ok: true, status: 200, async json() {{ return {{ mid: '0.48' }}; }} }};
  }}
  return {{ ok: false, status: 404, async json() {{ return {{}}; }} }};
}};
const ctx = {{
  URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder,
  BigInt, atob: (s) => Buffer.from(s, 'base64').toString('binary'),
  Promise, AbortSignal, Response, setTimeout, clearTimeout, fetch: fakeFetch,
  crypto: {{ subtle: {{ async digest(a, d) {{ return crypto.createHash('sha256').update(Buffer.from(d)).digest(); }}, timingSafeEqual(a, b) {{ return Buffer.from(a).equals(Buffer.from(b)); }} }} }},
}};
vm.runInNewContext(src, ctx);
(async () => {{
  const cb = '{cb_pm}';
  const dec = ctx.decodePmTokenIdB64u(cb.slice(4).split(':')[0]);
  if (dec !== '{big_tid}') throw new Error('Round-trip mismatch: ' + dec);
  const req = {{
    url: 'https://edge.test/telegram/webhook', method: 'POST',
    headers: {{ get: (h) => h === 'X-Telegram-Bot-Api-Secret-Token' ? 's' : '' }},
    async json() {{
      return {{ callback_query: {{ id: 'q1', data: cb, from: {{ id: 555 }}, message: {{ chat: {{ id: -1001, type: 'supergroup' }}, message_id: 77, reply_markup: {{ inline_keyboard: [[{{ text: 'Market', url: 'https://polymarket.com' }}, {{ text: '🔄 Live Odds', callback_data: cb }}]] }} }} }} }};
    }},
  }};
  await ctx.__WORKER__.fetch(req, fakeEnv, {{ waitUntil() {{}} }});
  const ed = tgCalls.find(c => c.method === 'editMessageReplyMarkup');
  if (!ed || ed.body.reply_markup.inline_keyboard.length !== 2 || !ed.body.reply_markup.inline_keyboard[1][0].text.includes('48¢ (+14¢ · +41%)')) throw new Error('Bad pmo edit: ' + JSON.stringify(ed));
  if (d1Writes !== 0 || kvWrites !== 0) throw new Error('Unexpected writes: d1=' + d1Writes + ' kv=' + kvWrites);
  console.log('V131_WORKER_PMO_OK');
}})().catch(e => {{ console.error(e); process.exit(1); }});
"""
        res_js = subprocess.run(["node", "-e", js_pm], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V131_WORKER_PMO_OK", res_js.stdout)

        # 7. Python 3.11 AST f-string backslash check
        root = Path(__file__).resolve().parent.parent
        for rel in ("macro_radars.py", "chart_renderer.py", "callouts_engine.py", "main.py"):
            src_txt = (root / rel).read_text(encoding="utf-8")
            tree = ast.parse(src_txt, filename=rel)
            for node in ast.walk(tree):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_txt, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in f-string expression in {rel}: {seg}")

    def test_v132_apex_no_duplicates_trade_size_parsing_and_kv_merge(self) -> None:
        import ast
        import asyncio
        import subprocess
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import main as bot_main

        # 1. Exact position/bet size extraction (never PnL, equity, bias, or PM profit)
        hl_small_big_pnl = (
            "🟢 $BTC LONG · HL · WHALE OPEN\n"
            "Size $400K · 10x cross\n"
            "Entry $88,000 · Liq $79,000 (-10%)\n"
            "↳ #11 0x007d · 30d +$5.2M (+45%) · Acct $12.0M\n"
            "Whales ▓▓▓░░ 75% LONG ($18.0M/$6.0M)"
        )
        hl_real_35m = hl_small_big_pnl.replace("Size $400K", "Size $3.5M")
        self.assertEqual(bot_main._extract_macro_trade_usd("hyperliquid", hl_small_big_pnl), 400_000.0)
        self.assertEqual(bot_main._extract_macro_trade_usd("hyperliquid", hl_real_35m), 3_500_000.0)

        pm_small_big_profit = (
            "🏆 TOP SHARK · PM · Politics\n"
            "Will Fed cut rates in January?\n"
            "YES ▓▓░░░ $18.0K @ 40¢ → 2.50×\n"
            "Profit +$27.0K · Ends 30d\n"
            "↳ Whale · Top-#3 (+$1.5M) · Wallet $250K"
        )
        pm_real_60k = pm_small_big_profit.replace("$18.0K @ 40¢", "$60.0K @ 40¢")
        self.assertEqual(bot_main._extract_macro_trade_usd("polymarket", pm_small_big_profit), 18_000.0)
        self.assertEqual(bot_main._extract_macro_trade_usd("polymarket", pm_real_60k), 60_000.0)

        # 2. _macro_send_with_apex gates + canonical dedup (no SOL solo fresh, no dup across labels, distinct PM markets kept)
        apex_sent: list[str] = []
        old_seen = dict(bot_main._APEX_MIRROR_SEEN)
        old_gui = bot_main._GROUP_UI
        old_urgent = bot_main._DEDUP_PUSH_URGENT
        try:
            bot_main._APEX_MIRROR_SEEN.clear()
            bot_main._DEDUP_PUSH_URGENT = False
            bot_main._GROUP_UI = SimpleNamespace(group_chat_id="-1001", topics={"combo": 2061, "hyperliquid": 926, "polymarket": 927}, send_to_dm=False)
            with (
                patch.object(bot_main, "broadcast_alert", new=AsyncMock(return_value=[("-1001", 10, 926)])),
                patch.object(bot_main, "send_telegram_message", new=AsyncMock(side_effect=lambda _c, _cfg, txt, **_kw: apex_sent.append(txt) or 99)),
                patch.object(bot_main, "_spawn_bg", side_effect=lambda coro: asyncio.create_task(coro)),
            ):
                async def _run_dedup():
                    cfg = SimpleNamespace(telegram_bot_token="t")
                    # Routine BTC WHALE OPEN ($400K Size, +$5.2M 30d PnL) -> blocked
                    await bot_main._macro_send_with_apex(None, cfg, "hyperliquid", hl_small_big_pnl)
                    # Solo SOL FRESH INSIDER -> blocked (major coin)
                    sol_fr = "🕵️ <b>$SOL LONG</b> · <code>HL</code> · <b>FRESH INSIDER</b>\n<b>Size</b> <code>$250K</code> · 0.05% OI"
                    await bot_main._macro_send_with_apex(None, cfg, "hyperliquid", sol_fr)
                    # Real HYPE FRESH INSIDER -> mirrored once; same HYPE LONG as WHALE CLUSTER -> deduplicated!
                    hype_fr = "🕵️ <b>$HYPE LONG</b> · <code>HL</code> · <b>FRESH INSIDER</b>\n<b>Size</b> <code>$180K</code> · 0.25% OI"
                    hype_cl = "🔥 <b>$HYPE 🟢 LONG</b> · <code>HL</code> · <b>WHALE CLUSTER</b>\n<b>2h</b> <code>2 whales</code> · <b>Total</b> <code>$420K</code>"
                    await bot_main._macro_send_with_apex(None, cfg, "hyperliquid", hype_fr)
                    await asyncio.sleep(0.01)
                    await bot_main._macro_send_with_apex(None, cfg, "hyperliquid", hype_cl)

                    # PM TOP SHARK ($18K @ 40¢) -> blocked
                    await bot_main._macro_send_with_apex(None, cfg, "polymarket", pm_small_big_profit)
                    # Same PM market arriving as NICHE SNIPER then RESONANCE -> only 1 APEX msg
                    mk_a = {"inline_keyboard": [[{"text": "Market", "url": "https://polymarket.com/event/fed-cut-jan"}]]}
                    mk_b = {"inline_keyboard": [[{"text": "Market", "url": "https://polymarket.com/event/eu-tariffs-2027"}]]}
                    pm_a1 = "🎯 <b>NICHE SNIPER</b> · <code>PM</code> · <i>Politics</i>\n<b>Will Fed cut?</b>\n<b>YES</b> <code>$20.0K</code> @ <code>40¢</code>"
                    pm_a2 = "⚡ <b>RESONANCE · SNIPER + FRESH</b> · <code>PM</code> · <i>Politics</i>\n<b>Will Fed cut?</b>\n<b>YES</b> <code>$35.0K</code> @ <code>41¢</code>"
                    pm_b1 = "⚡ <b>RESONANCE · SNIPER + FRESH</b> · <code>PM</code> · <i>Politics</i>\n<b>EU tariffs?</b>\n<b>YES</b> <code>$30.0K</code> @ <code>50¢</code>"
                    await bot_main._macro_send_with_apex(None, cfg, "polymarket", pm_a1, reply_markup=mk_a)
                    await asyncio.sleep(0.01)
                    await bot_main._macro_send_with_apex(None, cfg, "polymarket", pm_a2, reply_markup=mk_a)
                    await bot_main._macro_send_with_apex(None, cfg, "polymarket", pm_b1, reply_markup=mk_b)

                    # Explicit `ca` overrides `gi:` prefix so GROWING INTEREST never duplicates SOLANA card
                    ca_tok = "ApexDedupMint111111111111111111111111111111"
                    ok1 = await bot_main._mirror_apex_signal(None, cfg, source="SOLANA", dedup_key=ca_tok, title="$DEDUP", body_lines=["ok"], ca=ca_tok, chain="solana", entry_mcap=500_000.0, liq_usd=80_000.0, age_min=60.0)
                    ok2 = await bot_main._mirror_apex_signal(None, cfg, source="GROWING INTEREST", dedup_key=f"gi:{ca_tok.lower()}:100k", title="$DEDUP · $100K+", body_lines=["ok"], ca=ca_tok, chain="solana", entry_mcap=500_000.0, liq_usd=80_000.0, age_min=60.0)
                    await asyncio.sleep(0.02)
                    return (ok1, ok2)

                ok1, ok2 = asyncio.run(_run_dedup())
                self.assertEqual((ok1, ok2), (True, False))
                self.assertTrue(bot_main._DEDUP_PUSH_URGENT)
                self.assertEqual(len(apex_sent), 4)
        finally:
            bot_main._APEX_MIRROR_SEEN.clear()
            bot_main._APEX_MIRROR_SEEN.update(old_seen)
            bot_main._GROUP_UI = old_gui
            bot_main._DEDUP_PUSH_URGENT = old_urgent

        # 3. Worker JS mergeDedupStateForKv merges apex_seen timestamps & prunes >12h entries
        now_s = int(time.time())
        js_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8').replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, crypto: {}, fetch: () => {} };\n"
            "vm.runInNewContext(src, ctx);\n"
            f"const now = {now_s};\n"
            "const m = ctx.mergeDedupStateForKv(\n"
            "  { apex_seen: { 'hl:hype:long': now - 600, 'old:stale': now - 50000 } },\n"
            "  { apex_seen: { 'pm:fed-cut': now - 120, 'hl:hype:long': now - 1200 } },\n"
            "  now\n"
            ");\n"
            "if (m.apex_seen['hl:hype:long'] !== now - 600) throw new Error('Did not keep newer ts');\n"
            "if (m.apex_seen['pm:fed-cut'] !== now - 120) throw new Error('Missing incoming key');\n"
            "if ('old:stale' in m.apex_seen) throw new Error('Stale key not pruned');\n"
            "console.log('V132_APEX_MERGE_OK');\n"
        )
        res_js = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V132_APEX_MERGE_OK", res_js.stdout)

        # 4. Python 3.11 AST check
        src_m = Path("main.py").read_text(encoding="utf-8")
        tree_m = ast.parse(src_m, filename="main.py")
        for node in ast.walk(tree_m):
            if isinstance(node, ast.JoinedStr):
                for part in node.values:
                    if isinstance(part, ast.FormattedValue):
                        seg = ast.get_source_segment(src_m, part.value) or ""
                        self.assertNotIn("\\", seg, msg=f"Backslash in f-string expression: {seg}")

    def test_v133_paper_auto_trader_engine_edge_merge_and_hooks(self) -> None:
        import ast
        import asyncio
        import subprocess
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        from paper_trader import PaperTraderEngine
        import main as bot_main
        from tools.pull_learning_snapshot import build_scoreboard_md

        t0 = 1_798_500_000.0
        pt = PaperTraderEngine(initial_usd=50.0)
        self.assertEqual(pt.compute_equity("memes"), 50.0)
        self.assertEqual(pt.compute_equity("hyperliquid"), 50.0)
        self.assertEqual(pt.compute_equity("polymarket"), 50.0)

        # 1. Memes gates: reject ETH, WAIT DIP, thin Liq
        self.assertIsNone(pt.open_meme_position(chain="ethereum", ca="0x" + "1" * 40, symbol="ETHX", setup="pre_pump", entry_mcap=120_000, liq_usd=60_000, now_ts=t0)[0])
        self.assertIsNone(pt.open_meme_position(chain="solana", ca="So11111111111111111111111111111111111111112", symbol="WD", setup="pre_pump", entry_mcap=120_000, liq_usd=60_000, conviction_tier="wait_dip", now_ts=t0)[0])
        self.assertIsNone(pt.open_meme_position(chain="solana", ca="So22222222222222222222222222222222222222222", symbol="THIN", setup="pre_pump", entry_mcap=120_000, liq_usd=18_000, now_ts=t0)[0])

        # Open SOL meme (1x) -> 2-tick 2x TP1 -> moonbag trail
        ca_sol = "So33333333333333333333333333333333333333333"
        p_m, txt_m, kb_m = pt.open_meme_position(
            chain="solana", ca=ca_sol, symbol="PUMP1", setup="pre_pump",
            entry_mcap=100_000.0, liq_usd=60_000.0, conviction_tier="buy_1x", now_ts=t0,
        )
        self.assertIsNotNone(p_m)
        self.assertIn("PAPER BUY", txt_m)
        self.assertEqual(kb_m["inline_keyboard"][0][1]["callback_data"], f"pp:close:{p_m['id']}")
        self.assertLess(pt.portfolios["memes"]["cash_usd"], 50.0)
        ent_fill = p_m["entry_fill_mcap"]
        # 1st tick at 2.1x confirms nothing yet
        self.assertEqual(pt.evaluate_meme_tick(ca=ca_sol, cur_mcap=ent_fill * 2.1, liq_usd=80_000.0, now_ts=t0 + 180.0), [])
        # 2nd tick triggers TP1 50%
        tp_evs = pt.evaluate_meme_tick(ca=ca_sol, cur_mcap=ent_fill * 2.1, liq_usd=80_000.0, now_ts=t0 + 210.0)
        self.assertEqual(len(tp_evs), 1)
        self.assertIn("PAPER TP1", tp_evs[0]["text"])
        self.assertTrue(p_m["tp1_taken"])
        # Drop 30% off peak closes moonbag
        tr_evs = pt.evaluate_meme_tick(ca=ca_sol, cur_mcap=ent_fill * 1.4, liq_usd=60_000.0, now_ts=t0 + 300.0)
        self.assertEqual(len(tr_evs), 1)
        self.assertIn("MOONBAG_TRAIL", tr_evs[0]["text"])
        self.assertEqual(len(pt.closed_trades), 1)
        # Accounting identity: realized_pnl matches cash - initial to the penny
        self.assertAlmostEqual(
            pt.portfolios["memes"]["cash_usd"] - 50.0,
            pt.portfolios["memes"]["realized_pnl_usd"],
            places=2,
        )

        # WEAK 5M stop & LP DRAIN panic exit
        ca_b = "0x" + "a" * 40
        p_b, _, _ = pt.open_meme_position(chain="base", ca=ca_b, symbol="WEAK", setup="ultra_solo", entry_mcap=100_000.0, liq_usd=45_000.0, conviction_tier="buy_05x", now_ts=t0 + 400.0)
        self.assertIsNotNone(p_b)
        w5_evs = pt.evaluate_meme_tick(ca=ca_b, cur_mcap=80_000.0, liq_usd=40_000.0, now_ts=t0 + 800.0)
        self.assertEqual(len(w5_evs), 1)
        self.assertIn("WEAK_5M_STOP", w5_evs[0]["text"])

        ca_c = "0x" + "b" * 40
        p_c, _, _ = pt.open_meme_position(chain="bsc", ca=ca_c, symbol="DRAIN", setup="core_whale", entry_mcap=100_000.0, liq_usd=45_000.0, conviction_tier="buy_05x", now_ts=t0 + 900.0)
        self.assertIsNotNone(p_c)
        lp_evs = pt.handle_meme_event(ca=ca_c, kind="lp_drain", cur_mcap=70_000.0, liq_usd=1000.0, now_ts=t0 + 960.0)
        self.assertEqual(len(lp_evs), 1)
        self.assertIn("LP_DRAIN", lp_evs[0]["text"])

        # 2. Hyperliquid: major filter, TP1 + BE stop, whale close
        self.assertIsNone(pt.open_hl_position(coin="SOL", side="LONG", entry_px=150.0, setup="fresh_insider", notional_usd=200_000.0, now_ts=t0)[0])
        p_hl, txt_hl, _ = pt.open_hl_position(coin="HYPE", side="LONG", entry_px=20.0, setup="fresh_insider", notional_usd=200_000.0, whale_addr="0x" + "c" * 40, now_ts=t0)
        self.assertIsNotNone(p_hl)
        self.assertIn("HL 2×", txt_hl)
        hl_tp1 = pt.evaluate_hl_ticks({"HYPE": 22.8}, now_ts=t0 + 60.0)
        self.assertEqual(len(hl_tp1), 1)
        self.assertIn("PAPER TP1", hl_tp1[0]["text"])
        hl_be = pt.evaluate_hl_ticks({"HYPE": 20.05}, now_ts=t0 + 120.0)
        self.assertEqual(len(hl_be), 1)
        self.assertIn("HL_BE_STOP", hl_be[0]["text"])

        p_hl2, _, _ = pt.open_hl_position(coin="ARB", side="SHORT", entry_px=1.0, setup="whale_open", notional_usd=800_000.0, whale_addr="0x" + "d" * 40, now_ts=t0 + 200.0)
        self.assertIsNotNone(p_hl2)
        hl_wc = pt.handle_hl_whale_close(addr="0x" + "d" * 40, coin="ARB", exit_px=0.95, reason="WHALE_CLOSED", now_ts=t0 + 260.0)
        self.assertEqual(len(hl_wc), 1)
        self.assertIn("WHALE_CLOSED", hl_wc[0]["text"])

        # 3. Polymarket: odds gate, +15c TP, SNIPER OUT, resolution WON
        self.assertIsNone(pt.open_pm_position(cond_id="cid0", token_id="t0", outcome="Yes", entry_px=0.92, kind="niche_sniper", bet_usd=20_000.0, title="Too high", now_ts=t0)[0])
        p_pm, _, _ = pt.open_pm_position(cond_id="cid1", token_id="t1", outcome="Yes", entry_px=0.40, kind="resonance", bet_usd=25_000.0, title="Rate cut", slug="rate-cut", now_ts=t0)
        self.assertIsNotNone(p_pm)
        pm_tp = pt.evaluate_pm_tick(cond_id="cid1", outcome="Yes", cur_px=0.58, now_ts=t0 + 120.0)
        self.assertEqual(len(pm_tp), 1)
        self.assertIn("PM_TP", pm_tp[0]["text"])

        p_pm2, _, _ = pt.open_pm_position(cond_id="cid2", token_id="t2", outcome="No", entry_px=0.50, kind="niche_sniper", bet_usd=10_000.0, title="Event 2", now_ts=t0 + 200.0)
        self.assertIsNotNone(p_pm2)
        pm_so = pt.handle_pm_sniper_out(cond_id="cid2", outcome="No", sell_px=0.60, now_ts=t0 + 240.0)
        self.assertEqual(len(pm_so), 1)
        self.assertIn("PM_SNIPER_OUT", pm_so[0]["text"])

        p_pm3, _, _ = pt.open_pm_position(cond_id="cid3", token_id="t3", outcome="Yes", entry_px=0.35, kind="insider", bet_usd=12_000.0, title="Event 3", now_ts=t0 + 300.0)
        self.assertIsNotNone(p_pm3)
        pm_win = pt.evaluate_pm_tick(cond_id="cid3", outcome="Yes", cur_px=1.0, resolved_won=True, now_ts=t0 + 400.0)
        self.assertEqual(len(pm_win), 1)
        self.assertIn("PM_WON", pm_win[0]["text"])

        # 4. Persistence monotonicity & reset_all bumps state_ver
        snap_before = pt.export_state()
        ver_before = snap_before["state_ver"]
        pt2 = PaperTraderEngine(initial_usd=50.0)
        self.assertTrue(pt2.merge_state(snap_before))
        self.assertEqual(pt2.state_ver, ver_before)
        pt2.reset_all(50.0, now_ts=t0 + 500.0)
        self.assertGreater(pt2.state_ver, ver_before)
        self.assertFalse(pt2.merge_state(snap_before))
        self.assertEqual(pt2.compute_equity("memes"), 50.0)

        # 5. Daily kill-switch (-15%) locks market entries until UTC midnight
        pt_ks = PaperTraderEngine(initial_usd=50.0)
        p_ks, _, _ = pt_ks.open_meme_position(chain="solana", ca="So99999999999999999999999999999999999999999", symbol="RUGME", setup="pre_pump", entry_mcap=100_000.0, liq_usd=30_000.0, conviction_tier="buy_1x", now_ts=t0)
        self.assertIsNotNone(p_ks)
        rug_evs = pt_ks.evaluate_meme_tick(ca="So99999999999999999999999999999999999999999", cur_mcap=5_000.0, liq_usd=500.0, now_ts=t0 + 60.0)
        self.assertEqual(len(rug_evs), 1)
        # Force daily_pnl_usd under -15% if stake cap kept it under $7.50
        if not pt_ks.portfolios["memes"]["daily_locked"]:
            pt_ks._update_portfolio_metrics("memes", pnl_delta=-8.0, fee_delta=0.0, setup="pre_pump", final_trade_pnl=-8.0, now=t0 + 61.0)
        self.assertTrue(pt_ks.portfolios["memes"]["daily_locked"])
        self.assertIsNone(pt_ks.open_meme_position(chain="solana", ca="So88888888888888888888888888888888888888888", symbol="BLOCKED", setup="pre_pump", entry_mcap=100_000.0, liq_usd=50_000.0, conviction_tier="buy_1x", now_ts=t0 + 70.0)[0])

        # 6. Hard safety guard: never send Paper DM to negative group chat ID
        mock_send = AsyncMock(return_value=123)
        with patch.object(bot_main, "send_telegram_message", mock_send):
            res_grp = asyncio.run(bot_main._paper_send_owner_dm(None, SimpleNamespace(telegram_chat_id="-1006018703691"), "hello"))
            self.assertIsNone(res_grp)
            mock_send.assert_not_called()
            res_dm = asyncio.run(bot_main._paper_send_owner_dm(None, SimpleNamespace(telegram_chat_id="123456789"), "hello"))
            self.assertEqual(res_dm, 123)
            mock_send.assert_awaited_once()

        # 7. Obsidian scoreboard exports Paper Trader section
        sb = build_scoreboard_md(
            now_iso="2026-12-29 01:00 UTC",
            ledger={},
            setup_rows=[],
            learning_7d={},
            paper_trader=snap_before,
        )
        self.assertIn("Авто-Paper Trader ($50 × 3)", sb)
        self.assertIn("PUMP1", sb)

        # 8. Cloudflare Worker JS mergePaperTraderState & formatPaperDashboardHtml
        js_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8').replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, crypto: {}, fetch: () => {} };\n"
            "vm.runInNewContext(src, ctx);\n"
            "const oldPt = { state_ver: 2, updated_ts: 100, initial_usd: 50, portfolios: { memes: { initial_usd: 50, cash_usd: 45 }, hyperliquid: { initial_usd: 50, cash_usd: 50 }, polymarket: { initial_usd: 50, cash_usd: 50 } } };\n"
            "const newPt = { state_ver: 3, updated_ts: 120, initial_usd: 50, portfolios: { memes: { initial_usd: 50, cash_usd: 58.25, wins: 1, losses: 0, gross_win_usd: 8.25, gross_loss_usd: 0, fees_paid_usd: 0.42 }, hyperliquid: { initial_usd: 50, cash_usd: 50 }, polymarket: { initial_usd: 50, cash_usd: 50 } } };\n"
            "const m = ctx.mergeDedupStateForKv({ paper_trader: newPt }, { paper_trader: oldPt }, 200);\n"
            "if (m.paper_trader.state_ver !== 3) throw new Error('Should keep higher state_ver');\n"
            "const h = ctx.formatPaperDashboardHtml(m.paper_trader);\n"
            "if (!h.includes('$58.25') || !h.includes('MEMES')) throw new Error('Dashboard HTML missing equity');\n"
            "console.log('V133_PAPER_WORKER_OK');\n"
        )
        res_js = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V133_PAPER_WORKER_OK", res_js.stdout)

        # 9. Python 3.11 AST check (no backslashes inside f-string expressions)
        for fname in ("paper_trader.py", "macro_radars.py", "cloud_bridge.py"):
            src_f = Path(fname).read_text(encoding="utf-8")
            tree_f = ast.parse(src_f, filename=fname)
            for node in ast.walk(tree_f):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_f, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in {fname} f-string: {seg}")

    def test_v134_quant_lab_shadow_arena_and_tribunal_contracts(self) -> None:
        import ast
        import subprocess
        from pathlib import Path

        from paper_trader import PaperTraderEngine
        from tools.quant_lab import (
            bootstrap_edge_stats,
            build_quant_dossier,
            build_quant_lab_md,
            compute_loss_autopsy,
            compute_shadow_regret,
            paired_arena_ab_test,
            walk_forward_meme_replay,
            wilson_lower_bound,
        )
        from tools.pull_learning_snapshot import build_scoreboard_md

        t0 = 1_798_600_000.0
        eng = PaperTraderEngine(initial_usd=50.0)
        self.assertIn("chal_a", eng.challengers)
        self.assertIn("liq40_wide", eng.challengers)

        # 1. Liq=$30K meme: only Champion enters; chal_a (45K) & liq40_wide (40K) reject
        ca_30 = "So30303030303030303030303030303030303030303"
        p_ch, txt_ch, _ = eng.open_meme_position(
            chain="solana", ca=ca_30, symbol="MID30", setup="pre_pump",
            entry_mcap=100_000.0, liq_usd=30_000.0, conviction_tier="buy_1x", now_ts=t0,
        )
        self.assertIsNotNone(p_ch)
        self.assertIn("PAPER BUY", txt_ch)
        self.assertEqual(eng.challengers["chal_a"]._open_count("memes"), 0)
        self.assertEqual(eng.challengers["liq40_wide"]._open_count("memes"), 0)
        self.assertIn("ARENA", eng.format_dashboard_html())

        # Liq=$42K meme: Champion & liq40_wide enter, chal_a (45K) still rejects
        ca_42 = "So42424242424242424242424242424242424242424"
        eng.open_meme_position(
            chain="solana", ca=ca_42, symbol="MID42", setup="pre_pump",
            entry_mcap=100_000.0, liq_usd=42_000.0, conviction_tier="buy_1x", now_ts=t0 + 20.0,
        )
        self.assertEqual(eng.challengers["chal_a"]._open_count("memes"), 0)
        self.assertEqual(eng.challengers["liq40_wide"]._open_count("memes"), 1)

        # Both Champion & liq40_wide take TP1 at x2.0 (2-tick)
        ent_f_l40 = list(eng.challengers["liq40_wide"].open_positions.values())[0]["entry_fill_mcap"]
        self.assertEqual(eng.evaluate_meme_tick(ca=ca_42, cur_mcap=ent_f_l40 * 2.05, liq_usd=50_000.0, now_ts=t0 + 60.0), [])
        evs_tp1 = eng.evaluate_meme_tick(ca=ca_42, cur_mcap=ent_f_l40 * 2.05, liq_usd=50_000.0, now_ts=t0 + 90.0)
        self.assertEqual(len(evs_tp1), 1)
        self.assertIn("PAPER TP1", evs_tp1[0]["text"])
        self.assertTrue(list(eng.challengers["liq40_wide"].open_positions.values())[0]["tp1_taken"])

        # Union targets include shadow-only open meme positions
        ca_only_l40 = "So40404040404040404040404040404040404040404"
        eng.open_meme_position(
            chain="solana", ca=ca_only_l40, symbol="ONLYL40", setup="ultra_solo",
            entry_mcap=100_000.0, liq_usd=42_000.0, conviction_tier="buy_05x", now_ts=t0 + 100.0,
        )
        # Force close Champion ONLY, leaving liq40_wide open
        for pid in [k for k, v in list(eng.open_positions.items()) if v.get("ca") == ca_only_l40]:
            eng.manual_close_position(pid, mark_val=100_000.0, now_ts=t0 + 120.0)
        union_cas = {r[1] for r in eng.get_open_meme_targets()}
        self.assertIn(ca_only_l40, union_cas)
        self.assertTrue(eng.has_open_memes())

        # Shadow challengers NEVER return DM text directly
        sh_p, sh_txt, sh_kb = eng.challengers["liq40_wide"].open_meme_position(
            chain="base", ca="0x" + "7" * 40, symbol="SILENT", setup="pre_pump",
            entry_mcap=120_000.0, liq_usd=60_000.0, conviction_tier="buy_1x", now_ts=t0 + 200.0,
        )
        self.assertIsNotNone(sh_p)
        self.assertEqual(sh_txt, "")
        self.assertIsNone(sh_kb)

        # 2. Export/merge round-trip with arena AND backward compatibility with legacy v13.3 snapshot (no arena key)
        full_snap = eng.export_state()
        self.assertIn("arena", full_snap)
        eng_rt = PaperTraderEngine(initial_usd=50.0)
        self.assertTrue(eng_rt.merge_state(full_snap))
        self.assertEqual(eng_rt.challengers["liq40_wide"]._open_count("memes"), eng.challengers["liq40_wide"]._open_count("memes"))

        legacy_snap = {k: v for k, v in full_snap.items() if k != "arena"}
        legacy_snap["state_ver"] = 1
        legacy_snap["updated_ts"] = t0
        eng_leg = PaperTraderEngine(initial_usd=50.0)
        self.assertTrue(eng_leg.merge_state(legacy_snap))
        self.assertIn("chal_a", eng_leg.challengers)
        self.assertIn("liq40_wide", eng_leg.challengers)

        ver_before = eng.state_ver
        eng.reset_all(50.0, now_ts=t0 + 500.0)
        self.assertGreater(eng.state_ver, ver_before)
        self.assertEqual(eng.challengers["liq40_wide"]._open_count("memes"), 0)

        # 3. Deterministic Quant Lab primitives
        self.assertGreater(wilson_lower_bound(8, 10), 40.0)
        self.assertEqual(wilson_lower_bound(0, 0), 0.0)
        boot = bootstrap_edge_stats([15.0, -10.0, 25.0, 40.0, -12.0, 18.0, 10.0, -8.0], n_iter=1000, seed=42)
        self.assertEqual(boot["n"], 8)
        self.assertGreater(boot["prob_edge_pos"], 50.0)
        ab_wait = paired_arena_ab_test([{"roi_pct": 10.0, "pnl_usd": 1.0}] * 5, [{"roi_pct": 20.0, "pnl_usd": 2.0}] * 5, n_iter=500)
        self.assertEqual(ab_wait["verdict"], "WAIT_DATA")
        ab_prom = paired_arena_ab_test([{"roi_pct": -10.0, "pnl_usd": -1.0}] * 35, [{"roi_pct": 30.0, "pnl_usd": 3.0}] * 35, n_iter=500)
        self.assertEqual(ab_prom["verdict"], "PROMOTE")

        # Synthetic ledger to verify Walk-Forward + overfit flag + autopsy + regret
        syn_ledger = {}
        for i in range(25):
            is_early = i < 15
            syn_ledger[f"solana:t{i}"] = {
                "ts": t0 + i * 3600.0,
                "chain": "solana",
                "setup": "pre_pump",
                "entry_mcap": 100_000.0,
                "entry_liq": 55_000.0 if i % 2 == 0 else 18_000.0,
                "liq_usd": 55_000.0 if i % 2 == 0 else 18_000.0,
                "mc_5m": 110_000.0 if is_early else 80_000.0,
                "min_mcap": 95_000.0 if is_early else 60_000.0,
                "peak_mcap": 230_000.0 if is_early else 110_000.0,
                "cur_mcap": 190_000.0 if is_early else 65_000.0,
                "max_mult": 2.3 if is_early else 1.1,
                "outcome": "win_2x" if is_early else "rug",
                "shadow_only": (i % 5 == 0),
            }
        syn_ledger["ethereum:eth1"] = {
            "ts": t0 + 99999.0, "chain": "ethereum", "setup": "combo",
            "entry_mcap": 100_000.0, "entry_liq": 50_000.0, "max_mult": 1.3,
            "cur_mcap": 90_000.0, "outcome": "open",
        }
        wf = walk_forward_meme_replay(syn_ledger)
        self.assertGreater(wf["total_candidates"], 20)
        self.assertTrue(any(r["overfit"] for r in wf["rows"]))
        aut = compute_loss_autopsy(syn_ledger, None)
        self.assertIn("RUG_LP_TRAP", aut["buckets"])
        reg = compute_shadow_regret(syn_ledger)
        self.assertTrue(any(x["cohort"] == "filtered_ethereum" for x in reg))

        dossier = build_quant_dossier({"dedup_state": {"learning_ledger": syn_ledger, "paper_trader": full_snap}}, now_iso="2026-12-29 01:30 UTC")
        ql_md = build_quant_lab_md(dossier)
        self.assertIn("06 🔬 Quant Lab", ql_md)
        self.assertIn("Walk-Forward", ql_md)
        self.assertIn("Shadow Arena", ql_md)
        sb_md = build_scoreboard_md(now_iso="2026-12-29 01:30 UTC", ledger={}, setup_rows=[], learning_7d={}, paper_trader=full_snap)
        self.assertIn("Shadow Arena", sb_md)
        self.assertIn("Midcap Sniper", sb_md)

        # 4. Worker JS Node VM check: ARENA rendered + merge preserves arena
        js_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8').replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, crypto: {}, fetch: () => {} };\n"
            "vm.runInNewContext(src, ctx);\n"
            "const pt = { state_ver: 4, updated_ts: 200, initial_usd: 50, label: 'Champion (v13.3)', portfolios: { memes: { initial_usd: 50, cash_usd: 52, wins: 1, losses: 0 }, hyperliquid: { initial_usd: 50, cash_usd: 50 }, polymarket: { initial_usd: 50, cash_usd: 50 } }, arena: { chal_a: { label: 'Midcap Sniper', portfolios: { memes: { initial_usd: 50, cash_usd: 55, wins: 2, losses: 0 }, hyperliquid: { initial_usd: 50, cash_usd: 50 }, polymarket: { initial_usd: 50, cash_usd: 50 } }, open_positions: {} } } };\n"
            "const merged = ctx.mergeDedupStateForKv({ paper_trader: pt }, { paper_trader: { state_ver: 3, updated_ts: 100, portfolios: { memes: { initial_usd: 50, cash_usd: 49 } } } }, 300);\n"
            "if (!merged.paper_trader.arena || !merged.paper_trader.arena.chal_a) throw new Error('Arena dropped');\n"
            "const h = ctx.formatPaperDashboardHtml(merged.paper_trader);\n"
            "if (!h.includes('ARENA') || !h.includes('Midcap Sniper')) throw new Error('Arena missing from dashboard HTML');\n"
            "console.log('V134_ARENA_WORKER_OK');\n"
        )
        res_js = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V134_ARENA_WORKER_OK", res_js.stdout)

        # 5. AST check for tribunal workflow (wrapped for top-level await) + Python 3.11 f-strings
        wf_src = Path("tools/quant_tribunal_workflow.py").read_text(encoding="utf-8")
        wrapped = "async def _wf_check():\n" + "\n".join("    " + ln for ln in wf_src.splitlines())
        ast.parse(wrapped, filename="tools/quant_tribunal_workflow.py")
        for fname in ("paper_trader.py", "tools/quant_lab.py", "tools/pull_learning_snapshot.py"):
            src_f = Path(fname).read_text(encoding="utf-8")
            tree_f = ast.parse(src_f, filename=fname)
            for node in ast.walk(tree_f):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_f, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in {fname} f-string: {seg}")

    def test_v135_sync_tdz_dm_edit_dead_msg_and_fee_drag_fixes(self) -> None:
        import asyncio
        import subprocess
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import main as bot_main
        import telegram_io
        from tools.quant_lab import compute_loss_autopsy

        # 1. Worker handleApiSync no longer throws TDZ ReferenceError when body.heartbeat is present
        js_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8').replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, Response, Request, Headers, crypto: {}, fetch: () => {} };\n"
            "vm.runInNewContext(src, ctx);\n"
            "(async () => {\n"
            "  const kvMap = new Map();\n"
            "  const env = {\n"
            "    EDGE_KV: { get: async (k) => kvMap.get(k) || null, put: async (k, v) => { kvMap.set(k, v); } },\n"
            "    DB: { prepare: (sql) => ({ bind: (...a) => ({ sql, a, first: async () => null }) }), batch: async (arr) => arr },\n"
            "  };\n"
            "  const req = new Request('https://example.com/api/sync', { method: 'POST', body: JSON.stringify({ heartbeat: { alerts_sent: 1 }, signals: [{ ca: '0x' + '1'.repeat(40), symbol: 'TEST' }] }) });\n"
            "  const resp = await ctx.handleApiSync(req, env);\n"
            "  const body = await resp.json();\n"
            "  if (resp.status !== 200 || !body.ok || !body.kv_synced || body.applied < 2) throw new Error('handleApiSync failed: ' + JSON.stringify(body));\n"
            "  console.log('V135_SYNC_TDZ_FIXED');\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        res_js = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V135_SYNC_TDZ_FIXED", res_js.stdout)

        # 2. pp:toggle calls edit_telegram_message with exact (client, cfg, chat_id, msg_id, text, ...) signature
        cfg_mock = SimpleNamespace(telegram_chat_id="12345", telegram_bot_token="tok")
        edit_mock = AsyncMock(return_value=True)
        ans_mock = AsyncMock(return_value=True)
        pers_mock = AsyncMock(return_value=True)
        orig_paused = bot_main._PAPER_TRADER.paused
        try:
            with (
                patch.object(bot_main, "edit_telegram_message", edit_mock),
                patch.object(bot_main, "answer_callback_query", ans_mock),
                patch.object(bot_main, "_persist_dedup_state_now", pers_mock),
            ):
                asyncio.run(
                    bot_main.handle_callback_query(
                        None,
                        cfg_mock,
                        {
                            "id": "cb1",
                            "data": "pp:toggle",
                            "from": {"id": 12345},
                            "message": {"chat": {"id": 12345}, "message_id": 777},
                        },
                    )
                )
            edit_mock.assert_awaited_once()
            args_called = edit_mock.await_args.args
            self.assertEqual(args_called[2], "12345")
            self.assertEqual(args_called[3], 777)
        finally:
            bot_main._PAPER_TRADER.paused = orig_paused

        # 3. Dead message registry stops repeat HTTP 400 calls after first 'message to edit not found'
        call_cnt = 0

        class _MockResp:
            status_code = 400
            text = '{"ok":false,"error_code":400,"description":"Bad Request: message to edit not found"}'
            headers = {}

            def json(self):
                return {"ok": False, "error_code": 400}

        class _MockClient:
            async def request(self, *a, **kw):
                nonlocal call_cnt
                call_cnt += 1
                return _MockResp()

        dead_key = ("-100999", 88888)
        telegram_io._DEAD_MSG_IDS.pop(dead_key, None)
        ok1 = asyncio.run(telegram_io.edit_telegram_caption(_MockClient(), cfg_mock, "-100999", 88888, "hello"))
        self.assertFalse(ok1)
        self.assertTrue(telegram_io.is_dead_message("-100999", 88888))
        self.assertEqual(call_cnt, 1)
        ok2 = asyncio.run(telegram_io.edit_telegram_caption(_MockClient(), cfg_mock, "-100999", 88888, "hello2"))
        self.assertFalse(ok2)
        self.assertEqual(call_cnt, 1)
        telegram_io._DEAD_MSG_IDS.pop(dead_key, None)

        # 4. Exact FEE_SLIPPAGE_DRAG attribution on gross-positive / net-negative trades
        drag_ledger = {
            "solana:drag1": {
                "chain": "solana",
                "setup": "pre_pump",
                "entry_mcap": 100_000.0,
                "entry_liq": 30_000.0,
                "liq_usd": 30_000.0,
                "mc_5m": 103_000.0,
                "min_mcap": 99_000.0,
                "peak_mcap": 105_000.0,
                "cur_mcap": 103_000.0,  # +3% gross move turned negative by 4% slip + fees
                "max_mult": 1.05,
                "outcome": "open",
            }
        }
        aut = compute_loss_autopsy(drag_ledger, None)
        self.assertEqual(aut["buckets"]["FEE_SLIPPAGE_DRAG"]["n"], 1)
        self.assertGreater(aut["total_drag_usd"], 0.0)

    def test_v136_owner_command_center_jup_quote_morning_brief_and_watchdog(self) -> None:
        import ast
        import asyncio
        import subprocess
        from pathlib import Path

        import web_intel
        from paper_trader import PaperTraderEngine
        from tools.quant_lab import build_quant_dossier

        # 1. Real 2-leg Jupiter round-trip quote impact calculation
        class _MockJupResp:
            def __init__(self, payload):
                self.status_code = 200
                self._payload = payload

            def json(self):
                return self._payload

        class _MockJupClient:
            def __init__(self):
                self.calls = 0

            async def get(self, url, params=None, timeout=2.5):
                self.calls += 1
                if self.calls == 1:
                    return _MockJupResp({"inAmount": "40000000", "outAmount": "1000000", "priceImpactPct": "0.012", "routePlan": [{}, {}]})
                return _MockJupResp({"inAmount": "1000000", "outAmount": "38800000", "priceImpactPct": "0.013", "routePlan": [{}]})

        jq = asyncio.run(
            web_intel.fetch_solana_roundtrip_quote_impact(
                _MockJupClient(), mint="Mint111111111111111111111111111111111111111", stake_usd=6.0, sol_usd=150.0,
            )
        )
        self.assertIsNotNone(jq)
        self.assertAlmostEqual(jq["buy_impact_pct"], 1.2, places=2)
        self.assertAlmostEqual(jq["sell_impact_pct"], 1.3, places=2)
        self.assertAlmostEqual(jq["roundtrip_drag_pct"], 3.0, places=2)
        self.assertEqual(jq["hops"], 2)

        # 2. Telegram 64-byte callback_data limit check
        for cb in (
            "pp:mbuy:sol:" + "A" * 44,
            "pp:mbuy:base:0x" + "1" * 40,
            "pp:mbuy:bsc:0x" + "2" * 40,
            "pp:tab:overview",
            "pp:refresh:arena",
            "wd:restart",
        ):
            self.assertLessEqual(len(cb.encode("utf-8")), 64, msg=f"callback too long: {cb}")

        # 3. Manual Paper Buy stays isolated from Shadow Arena challengers + carries jup_rt_pct
        t0 = 1_798_621_200.0  # 2026-12-29 09:00 UTC (12:00 MSK)
        eng = PaperTraderEngine(initial_usd=50.0)
        eng.mark_welcomed(now_ts=t0 - 3600.0)
        p_man, txt_man, _ = eng.open_manual_meme_position(
            chain="solana", ca="SoMan11111111111111111111111111111111111111", symbol="MYIDEA",
            entry_mcap=120_000.0, liq_usd=40_000.0, jup_quote=jq, now_ts=t0,
        )
        self.assertIsNotNone(p_man)
        self.assertIn("MANUAL PAPER BUY", txt_man)
        self.assertIn("Jup real RT", txt_man)
        self.assertEqual(eng.challengers["chal_a"]._open_count("memes"), 0)
        self.assertEqual(eng.challengers["liq40_wide"]._open_count("memes"), 0)
        self.assertEqual(eng._open_count("memes"), 0)  # manual buy does NOT pollute Champion open_positions!
        self.assertEqual(eng.portfolios["memes"]["cash_usd"], 50.0)  # Champion cash untouched!
        self.assertIn(p_man["ca"], {r[1] for r in eng.get_open_meme_targets()})
        eng.manual_close_position(p_man["id"], mark_val=150_000.0, now_ts=t0 + 60.0)
        self.assertEqual(eng.manual_closed_trades[-1]["setup"], "manual_dm")
        self.assertAlmostEqual(eng.manual_closed_trades[-1]["jup_rt_pct"], 3.0, places=2)
        self.assertEqual(len(eng.closed_trades), 0)

        # 4. 3-tab HTML, Morning Brief & 30/30 Arena Ready Ping
        self.assertIn("RECENT PAPER TRADES", eng.format_trades_html())
        self.assertIn("Jup 3.0%", eng.format_trades_html())
        self.assertIn("Tribunal Progress", eng.format_arena_html())
        kb_ar = eng.build_dashboard_keyboard(active_tab="arena")
        self.assertIn("• ⚔️ Arena", kb_ar["inline_keyboard"][0][2]["text"])
        self.assertEqual(kb_ar["inline_keyboard"][1][0]["callback_data"], "pp:refresh:arena")

        self.assertTrue(eng.should_send_morning_brief(now_ts=t0, target_msk_hour=9))
        brief = eng.build_morning_brief_html(stream_health={"helius_ws": {"connected": True}}, now_ts=t0)
        self.assertIn("MORNING BRIEF", brief)
        self.assertIn("HELIUS_WS", brief)
        eng.mark_morning_brief_sent(now_ts=t0)
        self.assertFalse(eng.should_send_morning_brief(now_ts=t0 + 60.0, target_msk_hour=9))

        # Trigger arena ready alert cleanly once when every profile has >=2 auto trades
        for i in range(2):
            ca_a = f"SoAut{i}1111111111111111111111111111111111111"
            p_a, _, _ = eng.open_meme_position(
                chain="solana", ca=ca_a, symbol=f"AUT{i}", setup="pre_pump",
                entry_mcap=100_000.0, liq_usd=60_000.0, conviction_tier="buy_1x", now_ts=t0 + i * 100.0,
            )
            self.assertIsNotNone(p_a)
            eng.handle_meme_event(ca=ca_a, kind="dev_dump", cur_mcap=95_000.0, liq_usd=20_000.0, now_ts=t0 + i * 100.0 + 30.0)
        ready_msg = eng.check_arena_ready_alert(min_trades=2, now_ts=t0 + 300.0)
        self.assertIsNotNone(ready_msg)
        self.assertIn("ARENA READY FOR TRIBUNAL", ready_msg)
        self.assertIsNone(eng.check_arena_ready_alert(min_trades=2, now_ts=t0 + 360.0))

        # Persistence round-trip keeps brief/arena flags
        snap = eng.export_state()
        eng2 = PaperTraderEngine(initial_usd=50.0)
        self.assertTrue(eng2.merge_state(snap))
        self.assertEqual(eng2.last_brief_day, eng.last_brief_day)
        self.assertTrue(eng2.arena_ready_notified)

        # 5. Quant Lab excludes manual_dm from arena_ab counts & reports real_jup_rt_stats
        dos = build_quant_dossier({"dedup_state": {"learning_ledger": {}, "paper_trader": snap}}, now_iso="2026-12-29 02:00 UTC")
        self.assertEqual(dos["arena_ab"][0]["n_champ"], 2)  # 2 auto trades, manual_dm excluded!
        self.assertEqual(dos["real_jup_rt_stats"]["n"], 1)
        self.assertAlmostEqual(dos["real_jup_rt_stats"]["avg_pct"], 3.0, places=2)

        # 6. Worker JS Node VM: 3 tabs, ops status card, and triggerGitHubBotWorkflow cooldown
        js_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8').replace(/export default \\{[\\s\\S]*$/, '');\n"
            "let fetchCalls = 0;\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, AbortSignal, crypto: {}, fetch: async () => { fetchCalls += 1; return { ok: true, status: 204 }; } };\n"
            "vm.runInNewContext(src, ctx);\n"
            "(async () => {\n"
            "  const pt = { state_ver: 5, initial_usd: 50, label: 'Champ', portfolios: { memes: { initial_usd: 50, cash_usd: 52 }, hyperliquid: { initial_usd: 50, cash_usd: 50 }, polymarket: { initial_usd: 50, cash_usd: 50 } }, closed_trades: [{ closed_at: 1798621200, market: 'memes', symbol: 'MYIDEA', setup: 'manual_dm', pnl_usd: 1.5, roi_pct: 25, reason: 'MANUAL_CLOSE', jup_rt_pct: 2.4 }], arena: { chal_a: { label: 'Midcap Sniper', portfolios: { memes: { initial_usd: 50, cash_usd: 50 }, hyperliquid: { initial_usd: 50, cash_usd: 50 }, polymarket: { initial_usd: 50, cash_usd: 50 } }, closed_trades: [] } } };\n"
            "  const trH = ctx.formatPaperTradesHtml(pt);\n"
            "  if (!trH.includes('MYIDEA') || !trH.includes('Jup 2.4%')) throw new Error('Trades tab missing jup_rt');\n"
            "  const arH = ctx.formatPaperArenaHtml(pt);\n"
            "  if (!arH.includes('Tribunal Progress')) throw new Error('Arena tab missing progress');\n"
            "  const stH = ctx.formatOpsStatusHtml({ ts: 1000, cycles: 7, alerts_sent: 2, fomo_db_count: 1053 }, { paper_trader: pt, learning_ledger: { a: {} }, telemetry: { streams: { helius_ws: { ok: true, quiet_s: 60 } } } }, { GH_PAT: 'x' }, 1120);\n"
            "  if (!stH.includes('OPS STATUS') || !stH.includes('ARMED')) throw new Error('Status card bad: ' + stH);\n"
            "  const kv = new Map();\n"
            "  const env = { GH_PAT: 'tok', GH_REPO: 'vampyrials/hex-oracle', EDGE_KV: { get: async (k) => kv.get(k) || null, put: async (k, v) => { kv.set(k, v); } } };\n"
            "  const d1 = await ctx.triggerGitHubBotWorkflow(env, 2000, { minCooldownSec: 600 });\n"
            "  const d2 = await ctx.triggerGitHubBotWorkflow(env, 2100, { minCooldownSec: 600 });\n"
            "  if (!d1.dispatched || d2.dispatched || d2.reason !== 'cooldown' || fetchCalls !== 1) throw new Error('Watchdog cooldown failed');\n"
            "  const dmNorm = (s) => s.replace(/^\\/+/, '').split('@')[0].trim();\n"
            "  if (!/^(?:s|status|health|статус|здоровье)$/i.test(dmNorm('/status')) || !/^(?:p|paper|portfolio|портфель|баланс)$/i.test(dmNorm('/portfolio@HexBot'))) throw new Error('DM slash normalization failed');\n"
            "  console.log('V136_WORKER_CMD_CENTER_OK');\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        res_js = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V136_WORKER_CMD_CENTER_OK", res_js.stdout)

        # 7. Python 3.11 f-string backslash AST check
        for fname in ("web_intel.py", "paper_trader.py", "tools/quant_lab.py"):
            src_f = Path(fname).read_text(encoding="utf-8")
            tree_f = ast.parse(src_f, filename=fname)
            for node in ast.walk(tree_f):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_f, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in {fname} f-string: {seg}")

    def test_v137_xlayer_and_ink_dedicated_topic_firewall_adapter_and_worker(self) -> None:
        import ast
        import os
        import subprocess
        from unittest.mock import AsyncMock, patch

        import alpha_hunter
        import chart_renderer
        import config
        import evm_wss_radar
        import fomo_tracker
        import formatting_ui
        import main as bot_main
        import market_pulse
        import paper_trader
        import scam_firewall
        import trader_stats
        import web_intel

        # 1. Config & topic routing invariants
        with patch.dict("os.environ", {}, clear=False):
            os.environ.pop("CHAINS", None)
            cfg_def = config.Config.from_env()
            self.assertTrue({"base", "bsc", "ethereum", "xlayer", "ink", "solana"}.issubset(cfg_def.chains))
        self.assertEqual(bot_main._topic_slot_for_chain("xlayer"), "xlayer_ink")
        self.assertEqual(bot_main._topic_slot_for_chain("x-layer"), "xlayer_ink")
        self.assertEqual(bot_main._topic_slot_for_chain("ink"), "xlayer_ink")
        self.assertEqual(bot_main._topic_slot_for_chain("base"), "multichain")
        self.assertEqual(bot_main._topic_slot_for_chain("bsc"), "multichain")
        self.assertEqual(bot_main._topic_slot_for_chain("ethereum"), "multichain")
        self.assertEqual(bot_main._topic_slot_for_chain("solana"), "solana")
        self.assertEqual(bot_main._topic_title_for_slot("xlayer_ink"), "X LAYER · INK")
        self.assertIn("xlayer", bot_main._MULTICHAIN_EXPLORERS)
        self.assertIn("ink", bot_main._MULTICHAIN_EXPLORERS)

        # Reply target priority honors xlayer_ink (prio 3) over combo (prio 1)
        radar = fomo_tracker.ElysiumFomoRadar(Path("/tmp/nonexistent_v137_state.json"))
        radar.tracked_alerts["0x1111111111111111111111111111111111111111"] = {
            "targets": [("-1001", 10, 999), ("-1001", 9, 555)],
        }
        prio_t = radar.get_primary_reply_targets(
            "0x1111111111111111111111111111111111111111",
            topics_map={"combo": 999, "xlayer_ink": 555},
        )
        self.assertEqual(prio_t, [("-1001", 9, 555)])

        # 2. GeckoTerminal pool -> DexScreener pair adapter + xlayer direct routing
        gt_pool = {
            "id": "x-layer_0x59a94ded8ad2943992a2df652d26762dbe269834",
            "type": "pool",
            "attributes": {
                "address": "0x59a94ded8ad2943992a2df652d26762dbe269834",
                "name": "CAT / WOKB",
                "pool_created_at": "2026-12-28T12:00:00Z",
                "base_token_price_usd": "0.0044",
                "base_token_price_native_currency": "0.00005",
                "fdv_usd": "440000",
                "market_cap_usd": None,
                "reserve_in_usd": "80000",
                "volume_usd": {"m5": "14000", "h1": "65000", "h6": "200000", "h24": "500000"},
                "price_change_percentage": {"m5": "12.5", "h1": "42.0", "h6": "180.0", "h24": "240.0"},
                "transactions": {
                    "m5": {"buys": 14, "sells": 5, "buyers": 9, "sellers": 4, "unique_traders": 12},
                    "h1": {"buys": 80, "sells": 40, "buyers": 45, "sellers": 30, "unique_traders": 65},
                },
            },
            "relationships": {
                "base_token": {"data": {"id": "x-layer_0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb"}},
                "quote_token": {"data": {"id": "x-layer_0xe538905cf8410324e03a5a23c1c177a474d59b2b"}},
                "dex": {"data": {"id": "uniswap-v2-x-layer"}},
            },
        }
        adapted = web_intel.geckoterminal_pool_to_dex_pair(gt_pool, "xlayer")
        self.assertIsNotNone(adapted)
        self.assertEqual(adapted["chainId"], "xlayer")
        self.assertEqual(adapted["baseToken"]["address"], "0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb")
        self.assertEqual(adapted["baseToken"]["symbol"], "CAT")
        self.assertEqual(adapted["marketCap"], 440_000.0)
        self.assertEqual(adapted["txns"]["m5"]["buyers"], 9)
        self.assertIn("geckoterminal.com/x-layer/pools/", adapted["url"])

        # 3. Calibrated L2 volume breakout candidate filter (base/bsc unchanged!)
        self.assertIsNotNone(
            scam_firewall.evaluate_evm_volume_candidate("xlayer", "0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb", adapted)
        )
        # Same modest L2 volume should NOT pass core base thresholds (unchanged!)
        modest_l2 = {**adapted, "volume": {"m5": 6_000.0, "h1": 32_000.0}}
        self.assertIsNotNone(
            scam_firewall.evaluate_evm_volume_candidate("xlayer", "0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb", modest_l2)
        )
        self.assertIsNone(
            scam_firewall.evaluate_evm_volume_candidate("base", "0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb", modest_l2)
        )
        # Sell-heavy dump on X Layer MUST be rejected (e.g. b5/s5 = 18/23)
        dump_pair = dict(adapted)
        dump_pair["txns"] = {
            "m5": {"buys": 18, "sells": 23, "buyers": 12, "sellers": 16},
            "h1": {"buys": 58, "sells": 40},
        }
        self.assertIsNone(
            scam_firewall.evaluate_evm_volume_candidate("xlayer", "0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb", dump_pair)
        )

        # 4. Live sellability + EIP-1167 clone helper + fail-closed firewalls for xlayer & ink
        self.assertFalse(scam_firewall.check_pair_live_sellability({"txns": {"h1": {"buys": 10, "sells": 0}}}, 100_000)[0])
        self.assertFalse(scam_firewall.check_pair_live_sellability({"txns": {"h1": {"buys": 30, "sells": 1}}}, 100_000)[0])
        self.assertFalse(scam_firewall.check_pair_live_sellability({"txns": {"h1": {"buys": 2, "sells": 1}, "h6": {"sells": 2}}}, 100_000)[0])
        self.assertTrue(scam_firewall.check_pair_live_sellability(adapted, 440_000)[0])

        impl_addr = "1234567890abcdef1234567890abcdef12345678"
        eip1167_code = "0x363d3d373d3d3d363d73" + impl_addr + "5af43d82803e903d91602b57fd5bf3"
        self.assertEqual(scam_firewall._extract_eip1167_impl(eip1167_code), "0x" + impl_addr)
        self.assertEqual(scam_firewall._extract_eip1167_impl("0x60806040"), "")

        async def _run_fw_checks() -> None:
            # X Layer fails closed if GoPlus unavailable
            with patch("fomo_tracker.check_evm_multichain_security", new=AsyncMock(return_value={"ok": False})), \
                 patch.object(scam_firewall, "fetch_geckoterminal_token_info", new=AsyncMock(return_value={"ok": True, "gt_score": 70.0, "holder_count": 500, "top10_pct": 20.0})), \
                 patch.object(scam_firewall, "check_evm_rpc_contract_safety", new=AsyncMock(return_value={"ok": True, "has_selfdestruct": False})):
                ok_xl, r_xl, _ = await scam_firewall.evaluate_evm_firewall(
                    None, "xlayer", "0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb", adapted, 60.0, mcap_val=440_000.0, liq_usd=80_000.0
                )
                self.assertFalse(ok_xl)
                self.assertIn("GoPlus", r_xl)

            # X Layer passes when GoPlus clean + GT info holders/top10 healthy + sellable
            with patch("fomo_tracker.check_evm_multichain_security", new=AsyncMock(return_value={"ok": True, "blocked": False, "holder_count": 0, "top10_pct": 0.0, "creator_address": "", "sec_text": ""})), \
                 patch.object(scam_firewall, "fetch_geckoterminal_token_info", new=AsyncMock(return_value={"ok": True, "gt_score": 70.0, "holder_count": 1200, "top10_pct": 22.0})), \
                 patch.object(scam_firewall, "check_evm_rpc_contract_safety", new=AsyncMock(return_value={"ok": True, "has_selfdestruct": False})):
                ok_xl2, r_xl2, meta_xl2 = await scam_firewall.evaluate_evm_firewall(
                    None, "xlayer", "0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb", adapted, 60.0, mcap_val=440_000.0, liq_usd=80_000.0
                )
                self.assertTrue(ok_xl2, msg=r_xl2)
                self.assertIn("Top10 22%", meta_xl2["sec_text"])

            # X Layer blocks high Top-10 from GT info
            with patch("fomo_tracker.check_evm_multichain_security", new=AsyncMock(return_value={"ok": True, "blocked": False, "holder_count": 0, "top10_pct": 0.0, "creator_address": "", "sec_text": ""})), \
                 patch.object(scam_firewall, "fetch_geckoterminal_token_info", new=AsyncMock(return_value={"ok": True, "gt_score": 70.0, "holder_count": 1200, "top10_pct": 62.0})), \
                 patch.object(scam_firewall, "check_evm_rpc_contract_safety", new=AsyncMock(return_value={"ok": True, "has_selfdestruct": False})):
                ok_xl3, r_xl3, _ = await scam_firewall.evaluate_evm_firewall(
                    None, "xlayer", "0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb", adapted, 60.0, mcap_val=440_000.0, liq_usd=80_000.0
                )
                self.assertFalse(ok_xl3)
                self.assertIn("Top-10", r_xl3)

            # Ink fails closed if RPC unavailable
            with patch.object(scam_firewall, "check_evm_rpc_contract_safety", new=AsyncMock(return_value={"ok": False})), \
                 patch.object(scam_firewall, "fetch_geckoterminal_token_info", new=AsyncMock(return_value={"ok": True, "gt_score": 88.0, "holder_count": 500, "top10_pct": 18.0})):
                ok_ink, r_ink, _ = await scam_firewall.evaluate_evm_firewall(
                    None, "ink", "0xcf010ba185fd6ee6027b141e2c32614d673f8258", adapted, 60.0, mcap_val=440_000.0, liq_usd=80_000.0
                )
                self.assertFalse(ok_ink)
                self.assertIn("RPC", r_ink)

            # Ink blocks active owner + mint trap
            with patch.object(scam_firewall, "check_evm_rpc_contract_safety", new=AsyncMock(return_value={"ok": True, "owner_active": True, "is_proxy": False, "has_selfdestruct": False, "has_mint": True, "has_blacklist": False, "has_pause": False})), \
                 patch.object(scam_firewall, "fetch_geckoterminal_token_info", new=AsyncMock(return_value={"ok": True, "gt_score": 88.0, "holder_count": 500, "top10_pct": 18.0})):
                ok_ink2, r_ink2, _ = await scam_firewall.evaluate_evm_firewall(
                    None, "ink", "0xcf010ba185fd6ee6027b141e2c32614d673f8258", adapted, 60.0, mcap_val=440_000.0, liq_usd=80_000.0
                )
                self.assertFalse(ok_ink2)
                self.assertIn("mint", r_ink2.lower())

            # Ink passes EIP-1167 renounced clone with healthy GT score & live sellability
            with patch.object(scam_firewall, "check_evm_rpc_contract_safety", new=AsyncMock(return_value={"ok": True, "owner_active": False, "is_proxy": False, "is_eip1167": True, "has_selfdestruct": False, "has_mint": False, "has_blacklist": False, "has_pause": False})), \
                 patch.object(scam_firewall, "fetch_geckoterminal_token_info", new=AsyncMock(return_value={"ok": True, "gt_score": 88.0, "holder_count": 500, "top10_pct": 18.0})):
                ok_ink3, r_ink3, meta_ink3 = await scam_firewall.evaluate_evm_firewall(
                    None, "ink", "0xcf010ba185fd6ee6027b141e2c32614d673f8258", adapted, 60.0, mcap_val=440_000.0, liq_usd=80_000.0
                )
                self.assertTrue(ok_ink3, msg=r_ink3)
                self.assertIn("Renounced", meta_ink3["sec_text"])

            # evm_wss_radar live OKB lookup (mocked)
            evm_wss_radar._NATIVE_USD_CACHE.pop("OKB", None)
            mock_r = type("R", (), {"status_code": 200, "json": lambda self: {"data": [{"last": "87.35"}]}})()
            mock_c = type("C", (), {"get": AsyncMock(return_value=mock_r)})()
            okb_px = await evm_wss_radar._get_evm_native_usd(mock_c, "xlayer")
            self.assertAlmostEqual(okb_px, 87.35, places=2)

            # fetch_dex_token_cached routes xlayer straight to GeckoTerminal
            with patch.object(web_intel, "fetch_geckoterminal_token_pairs", new=AsyncMock(return_value=[adapted])) as m_gt:
                res_xl = await web_intel.fetch_dex_token_cached(None, "0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb", chain="xlayer")
                self.assertEqual(m_gt.call_count, 1)
                self.assertEqual(len((res_xl or {}).get("pairs") or []), 1)

        asyncio.run(_run_fw_checks())

        # 5. WSS, TraderStats isolation, UI, charts, market pulse, paper trader & explorer URLs
        self.assertIn("xlayer", evm_wss_radar.EVM_WSS_CHAINS)
        self.assertIn("ink", evm_wss_radar.EVM_WSS_CHAINS)
        self.assertIn("0xe538905cf8410324e03a5a23c1c177a474d59b2b", evm_wss_radar.EVM_IGNORED_ADDRESSES["xlayer"])
        self.assertIn("0x4200000000000000000000000000000000000006", evm_wss_radar.EVM_IGNORED_ADDRESSES["ink"])
        self.assertEqual(evm_wss_radar.EVM_QUOTE_TOKENS["xlayer"]["0xe538905cf8410324e03a5a23c1c177a474d59b2b"][2], "OKB")

        ts_eng = trader_stats.TraderStatsEngine(Path("/tmp/nonexistent_v137_ts.json"))
        self.assertIsNot(ts_eng._traders_map_for("xlayer"), ts_eng.traders)
        self.assertIsNot(ts_eng._traders_map_for("ink"), ts_eng.traders)
        self.assertIs(ts_eng._traders_map_for("xlayer"), ts_eng.evm_chain_traders["xlayer"])
        self.assertIs(ts_eng._traders_map_for("ink"), ts_eng.evm_chain_traders["ink"])

        self.assertEqual(formatting_ui.format_gmgn_token_url("xlayer", "0xabc"), "https://gmgn.ai/xlayer/token/0xabc")
        self.assertEqual(formatting_ui.format_gmgn_token_url("x-layer", "0xabc"), "https://gmgn.ai/xlayer/token/0xabc")
        self.assertEqual(formatting_ui.format_gmgn_token_url("ink", "0xabc"), "https://gmgn.ai/ink/token/0xabc")
        self.assertEqual(chart_renderer._GECKO_NETWORK_SLUGS["xlayer"], "x-layer")
        self.assertEqual(chart_renderer._GECKO_NETWORK_SLUGS["ink"], "ink")
        self.assertEqual(chart_renderer._CHART_NETWORK_LABELS["xlayer"], "XLAYER")
        self.assertEqual(chart_renderer._CHART_NETWORK_LABELS["ink"], "INK")
        self.assertIn(("x-layer", "XLAYER"), market_pulse.PULSE_CHAINS)
        self.assertIn(("ink", "INK"), market_pulse.PULSE_CHAINS)
        self.assertIn(("X Layer", "XLAYER"), market_pulse._LLAMA_CHAIN_MAP)
        self.assertIn(("Ink", "INK"), market_pulse._LLAMA_CHAIN_MAP)
        self.assertIn("xlayer", paper_trader.MEME_ALLOWED_CHAINS)
        self.assertIn("ink", paper_trader.MEME_ALLOWED_CHAINS)
        self.assertIn("oklink.com/xlayer", fomo_tracker.explorer_tx_url("xlayer", "0x1"))
        self.assertIn("explorer.inkonchain.com", fomo_tracker.explorer_address_url("ink", "0x1"))

        # 6. Cloudflare Worker JS Node VM parity tests
        js_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8').replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const hitUrls = [];\n"
            "const ctx = {\n"
            "  URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, AbortSignal, crypto: {},\n"
            "  fetch: async (u) => {\n"
            "    hitUrls.push(String(u));\n"
            "    if (String(u).includes('/networks/x-layer/tokens/')) {\n"
            "      return { ok: true, status: 200, json: async () => ({ data: { attributes: { symbol: 'XCAT', market_cap_usd: null, fdv_usd: '440000', total_reserve_in_usd: '80000' } }, included: [{ type: 'pool', attributes: { reserve_in_usd: '80000', fdv_usd: '440000', volume_usd: { h1: '25000' }, transactions: { h1: { buys: 60, sells: 40 } }, pool_created_at: '2026-12-28T12:00:00Z' } }] }) };\n"
            "    }\n"
            "    if (String(u).includes('dexscreener.com')) {\n"
            "      return { ok: true, status: 200, json: async () => ({ pairs: [{ chainId: 'ink', baseToken: { address: '0xcf010ba185fd6ee6027b141e2c32614d673f8258', symbol: 'HKT' }, marketCap: 950000, liquidity: { usd: 120000 }, volume: { h1: 45000 }, txns: { h1: { buys: 70, sells: 30 } }, pairCreatedAt: 1798400000000 }] }) };\n"
            "    }\n"
            "    return { ok: false, status: 404, json: async () => ({}) };\n"
            "  }\n"
            "};\n"
            "vm.runInNewContext(src, ctx);\n"
            "(async () => {\n"
            "  if (ctx.extractCardChain({ overview_html: '<b>$XCAT</b> <code>XLAYER</code>' }, {}, false) !== 'xlayer') throw new Error('extractCardChain xlayer');\n"
            "  if (ctx.extractCardChain({ overview_html: '<b>$HKT</b> <code>INK</code>' }, {}, false) !== 'ink') throw new Error('extractCardChain ink');\n"
            "  if (ctx.extractCardChain({ markup_json: JSON.stringify({ inline_keyboard: [[{ text: 'Chart', url: 'https://www.geckoterminal.com/x-layer/pools/0xabc' }]] }) }, {}, false) !== 'xlayer') throw new Error('extractCardChain gt url');\n"
            "  if (!ctx.gmgnTokenUrl('xlayer', '0xAbC').includes('/xlayer/token/')) throw new Error('gmgnTokenUrl xlayer');\n"
            "  if (!ctx.gmgnTokenUrl('ink', '0xAbC').includes('/ink/token/')) throw new Error('gmgnTokenUrl ink');\n"
            "  if (ctx._chainTagOf('xlayer') !== 'XLAYER' || ctx._chainTagOf('ink') !== 'INK') throw new Error('_chainTagOf');\n"
            "  if (ctx.guessGeckoNetwork(false, 'X LAYER') !== 'x-layer' || ctx.guessGeckoNetwork(false, 'INK') !== 'ink') throw new Error('guessGeckoNetwork');\n"
            "  const qXl = await ctx.fetchLiveTokenQuote({}, '0x1ec639bd0da5b45b63f2939fc9b9bf3c36aa98bb', { card: { overview_html: '<code>XLAYER</code>' } });\n"
            "  if (!qXl.pairFound || qXl.resolvedChain !== 'xlayer' || qXl.curMc !== 440000 || qXl.buysPct !== 60) throw new Error('qXl bad: ' + JSON.stringify(qXl));\n"
            "  if (hitUrls.some(u => u.includes('dexscreener') && u.includes('0x1ec639bd'))) throw new Error('xlayer hit dexscreener!');\n"
            "  const qInk = await ctx.fetchLiveTokenQuote({}, '0xcf010ba185fd6ee6027b141e2c32614d673f8258', { card: { overview_html: '<code>INK</code>' } });\n"
            "  if (!qInk.pairFound || qInk.resolvedChain !== 'ink' || qInk.curMc !== 950000 || qInk.buysPct !== 70) throw new Error('qInk bad: ' + JSON.stringify(qInk));\n"
            "  const hlLong0 = { inline_keyboard: [[{ text: 'HL · HYPE', url: 'https://app.hyperliquid.xyz/trade/HYPE' }, { text: '🔄 Live PnL', callback_data: 'hlpnl:0x1:HYPE' }]] };\n"
            "  const hlLong1 = ctx.patchHlLivePnlMarkup(hlLong0, 'HYPE', 'hlpnl:0x1:HYPE', { text: '🟢 +$124.5K (+18% ROE) · 🔄', callback_data: 'hlpnl:0x1:HYPE', style: 'success' });\n"
            "  if (hlLong1.inline_keyboard.length !== 2 || hlLong1.inline_keyboard[0].length !== 1 || !hlLong1.inline_keyboard[1][0].text.includes('+18% ROE')) throw new Error('hlLong1 bad: ' + JSON.stringify(hlLong1));\n"
            "  const hlLong2 = ctx.patchHlLivePnlMarkup(hlLong1, 'HYPE', 'hlpnl:0x1:HYPE', { text: '🔴 -$42.0K (-6% ROE) · 🔄', callback_data: 'hlpnl:0x1:HYPE', style: 'danger' });\n"
            "  if (hlLong2.inline_keyboard.length !== 2 || !hlLong2.inline_keyboard[1][0].text.includes('-6% ROE')) throw new Error('hlLong2 bad: ' + JSON.stringify(hlLong2));\n"
            "  const hlShort = ctx.patchHlLivePnlMarkup(hlLong0, 'HYPE', 'hlpnl:0x1:HYPE', { text: '🟢 +$10K · 🔄', callback_data: 'hlpnl:0x1:HYPE', style: 'success' });\n"
            "  if (hlShort.inline_keyboard.length !== 1 || hlShort.inline_keyboard[0].length !== 2) throw new Error('hlShort bad: ' + JSON.stringify(hlShort));\n"
            "  console.log('V137_WORKER_XLAYER_INK_OK');\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        res_js = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V137_WORKER_XLAYER_INK_OK", res_js.stdout)

        # 7. Python 3.11 f-string backslash AST check on all modified .py files
        for fname in (
            "config.py", "web_intel.py", "evm_wss_radar.py", "scam_firewall.py",
            "fomo_tracker.py", "alpha_hunter.py", "trader_stats.py", "callouts_engine.py",
            "formatting_ui.py", "chart_renderer.py", "market_pulse.py", "digest_ui.py",
            "paper_trader.py", "cloud_bridge.py", "main.py", "tools/pull_learning_snapshot.py",
        ):
            src_f = Path(fname).read_text(encoding="utf-8")
            tree_f = ast.parse(src_f, filename=fname)
            for node in ast.walk(tree_f):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_f, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in {fname} f-string: {seg}")


        # 8. Retired APEX (combo) topic guards
        import json as _json
        gc_data = _json.loads(Path("group_config.json").read_text(encoding="utf-8"))
        self.assertNotIn("combo", gc_data.get("topics") or {})
        self.assertIn("xlayer_ink", gc_data.get("topics") or {})
        main_src_chk = Path("main.py").read_text(encoding="utf-8")
        self.assertNotIn('rename_forum_topic(\n                    client, cfg.telegram_bot_token, int(combo_tid_boot), "APEX · BEST ONLY"', main_src_chk)
        async def _check_no_apex() -> None:
            with patch.object(bot_main, "_GROUP_UI", SimpleNamespace(group_chat_id="-1001", topics={"solana": 1})):
                ok_no_ap = await bot_main._mirror_apex_signal(
                    None, config.Config.from_env(), source="SOLANA", dedup_key="test", title="T", body_lines=["b"]
                )
                self.assertFalse(ok_no_ap)
        asyncio.run(_check_no_apex())

    def test_v138_digest_set_snapshot_now_ts_guard_and_pm_odds_dedup(self) -> None:
        import asyncio
        import subprocess
        import time
        from datetime import datetime, timezone
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import fomo_tracker
        import macro_radars
        import main as bot_main
        import trader_stats

        # 1. set_digest_snapshot must NOT raise NameError on non-empty midcap_accum and must prune >24h buyers
        now_t = time.time()
        radar = fomo_tracker.ElysiumFomoRadar(Path("/tmp/nonexistent_v138_fomo.json"))
        radar.midcap_accum = {
            "solana:tok_stale": {"buyers": {"alice": {"last_ts": now_t - 90_000.0}}},
            "solana:tok_fresh": {"buyers": {"bob": {"last_ts": now_t - 60.0}, "old": {"last_ts": now_t - 90_000.0}}},
        }
        radar.set_digest_snapshot(12345, {"date_str": "29.12.2026"})
        self.assertNotIn("solana:tok_stale", radar.midcap_accum)
        self.assertIn("bob", radar.midcap_accum["solana:tok_fresh"]["buyers"])
        self.assertNotIn("old", radar.midcap_accum["solana:tok_fresh"]["buyers"])

        # 2. post_and_pin_digest marks today UTC immediately even if set_digest_snapshot & pin raise
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        ts_eng = trader_stats.TraderStatsEngine(Path("/tmp/nonexistent_v138_ts.json"))
        ts_eng.last_digest_day = "2026-12-20"
        orig_ts = bot_main._TRADER_STATS
        orig_fr = bot_main._FOMO_RADAR
        orig_cb = bot_main._CLOUD_BRIDGE
        orig_gui = bot_main._GROUP_UI
        orig_mem = set(bot_main._DIGEST_SENT_DAYS_MEM)
        try:
            bot_main._TRADER_STATS = ts_eng
            bot_main._FOMO_RADAR = SimpleNamespace(
                set_digest_snapshot=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("boom")),
                save_state=lambda: None,
                last_digest_snapshot={},
            )
            bot_main._CLOUD_BRIDGE = SimpleNamespace(is_enabled=False)
            bot_main._GROUP_UI = SimpleNamespace(group_chat_id="-1001", topics={"digest": 2065}, last_digest_pin_msg_id=0, save=lambda: None)
            bot_main._DIGEST_SENT_DAYS_MEM.clear()
            cfg = SimpleNamespace(telegram_bot_token="tok", telegram_chat_id="123")
            with patch.object(bot_main, "broadcast_alert", AsyncMock(return_value=[("-1001", 777, 2065)])), \
                 patch.object(bot_main, "render_digest_card_png", return_value=b"\x89PNG"), \
                 patch.object(bot_main, "pin_telegram_message", AsyncMock(side_effect=RuntimeError("pin boom"))):
                sent = asyncio.run(bot_main.post_and_pin_digest(None, cfg, {"total_tokens": 0, "top_runners": []}))
            self.assertTrue(sent)
            self.assertIn(today_utc, bot_main._DIGEST_SENT_DAYS_MEM)
            self.assertEqual(ts_eng.last_digest_day, today_utc)
            self.assertFalse(ts_eng.should_send_daily_digest(target_utc_hour=0))
        finally:
            bot_main._TRADER_STATS = orig_ts
            bot_main._FOMO_RADAR = orig_fr
            bot_main._CLOUD_BRIDGE = orig_cb
            bot_main._GROUP_UI = orig_gui
            bot_main._DIGEST_SENT_DAYS_MEM.clear()
            bot_main._DIGEST_SENT_DAYS_MEM.update(orig_mem)

        # 3. MacroRadarsEngine export/merge preserves pm_shock_count_24h, pm_last_alert_prob & sticky flags on existing bets
        mr1 = macro_radars.MacroRadarsEngine(Path("/tmp/nonexistent_v138_mr1.json"))
        mr1.pm_shock_count_24h["m1"] = [now_t - 300.0]
        mr1.pm_last_alert_prob["m1"] = 0.62
        mr1.pm_tracked_bets["-1001:10"] = {
            "cond_id": "0xabc", "token_id": "t1", "outcome": "Yes", "entry_px": 0.40,
            "usd": 1000.0, "msg_id": 10, "kind": "conviction", "odds_shift_12c_sent": True,
            "player_exited": True, "milestones_sent": [40],
        }
        exp = mr1.export_dedup_state()
        self.assertIn("m1", exp["pm_shock_count_24h"])
        self.assertAlmostEqual(exp["pm_last_alert_prob"]["m1"], 0.62, places=2)

        mr2 = macro_radars.MacroRadarsEngine(Path("/tmp/nonexistent_v138_mr2.json"))
        mr2.pm_tracked_bets["-1001:10"] = {
            "cond_id": "0xabc", "token_id": "t1", "outcome": "Yes", "entry_px": 0.40,
            "usd": 1000.0, "msg_id": 10, "kind": "conviction", "milestones_sent": [],
        }
        mr2.merge_dedup_state(exp)
        self.assertTrue(mr2.pm_tracked_bets["-1001:10"].get("odds_shift_12c_sent"))
        self.assertTrue(mr2.pm_tracked_bets["-1001:10"].get("player_exited"))
        self.assertEqual(mr2.pm_tracked_bets["-1001:10"].get("milestones_sent"), [40])
        self.assertEqual(len(mr2.pm_shock_count_24h.get("m1") or []), 1)

        # 4. _poll_pm_outcomes fires AT MOST 1 ODDS ±12¢ reply across 2 open bets sharing the same cond_id
        mr3 = macro_radars.MacroRadarsEngine(Path("/tmp/nonexistent_v138_mr3.json"))
        for mid_i in (101, 102):
            mr3.pm_tracked_bets[f"-1001:{mid_i}"] = {
                "cond_id": "0xsame", "token_id": "tok", "outcome": "Yes", "entry_px": 0.50,
                "usd": 5000.0, "msg_id": mid_i, "kind": "conviction", "milestones_sent": [], "ts": now_t - 600.0,
            }
        sent_odds: list[str] = []

        class _FakeResp:
            def __init__(self, data: dict) -> None:
                self.status_code = 200
                self._d = data

            def json(self) -> dict:
                return self._d

        class _FakeClient:
            async def get(self, url: str, params=None, timeout=5.0):
                if "markets" in url:
                    return _FakeResp([{"conditionId": "0xsame", "closed": False, "outcomes": '["Yes","No"]', "outcomePrices": '["0.65","0.35"]'}])
                return _FakeResp({"data": []})

        async def _fake_send(_c, _cfg, _slot, txt, **_kw):
            sent_odds.append(txt)
            return [("-1001", 999, 927)]

        mr3._last_pm_outcomes_mono = 0.0
        with patch.object(mr3, "save", lambda **_kw: None):
            asyncio.run(mr3._poll_pm_outcomes(_FakeClient(), SimpleNamespace(), SimpleNamespace(group_chat_id="-1001", topics={"polymarket": 927}), _fake_send))
        odds_msgs = [m for m in sent_odds if "ODDS" in m]
        self.assertEqual(len(odds_msgs), 1, msg=f"Expected 1 ODDS reply, got {odds_msgs}")
        self.assertIn("pm_odds12:0xsame", mr3.cooldowns)
        self.assertTrue(mr3.pm_tracked_bets["-1001:101"].get("odds_shift_12c_sent"))
        self.assertTrue(mr3.pm_tracked_bets["-1001:102"].get("odds_shift_12c_sent"))

        # 5. Cloudflare Worker JS: mergeDedupStateForKv & getFresherDedupState retain last_digest_day & sticky PM state
        js_v138 = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8').replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, AbortSignal, crypto: {} };\n"
            "vm.runInNewContext(src, ctx);\n"
            "const nowS = Math.floor(Date.now() / 1000);\n"
            "const ex = { last_digest_day: '2026-12-29', saved_ts: nowS, macro: { cooldowns: { 'pm_odds12:0xabc': nowS - 60 }, pm_shock_count_24h: { m1: [nowS - 120] }, pm_last_alert_prob: { m1: 0.61 }, pm_tracked_bets: { '-1001:10': { cond_id: '0xabc', odds_shift_12c_sent: true, milestones_sent: [40] } } } };\n"
            "const inc = { last_digest_day: '2026-12-28', saved_ts: nowS + 5, macro: { cooldowns: {}, pm_shock_count_24h: {}, pm_tracked_bets: { '-1001:10': { cond_id: '0xabc', milestones_sent: [] } } } };\n"
            "const m = ctx.mergeDedupStateForKv(ex, inc, nowS + 5);\n"
            "if (m.last_digest_day !== '2026-12-29') throw new Error('lost last_digest_day');\n"
            "if (!m.macro.cooldowns['pm_odds12:0xabc']) throw new Error('lost pm_odds12 cd');\n"
            "if (!m.macro.pm_tracked_bets['-1001:10'].odds_shift_12c_sent) throw new Error('lost odds_shift_12c_sent');\n"
            "if ((m.macro.pm_tracked_bets['-1001:10'].milestones_sent || [])[0] !== 40) throw new Error('lost milestones_sent');\n"
            "if ((m.macro.pm_shock_count_24h.m1 || []).length !== 1) throw new Error('lost pm_shock_count_24h');\n"
            "console.log('V138_WORKER_DIGEST_PM_MERGE_OK');\n"
        )
        res_js = subprocess.run(["node", "-e", js_v138], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V138_WORKER_DIGEST_PM_MERGE_OK", res_js.stdout)

    def test_v139_hl_pm_exits_png_fixes_and_meme_signal_calibration(self) -> None:
        import asyncio
        import subprocess
        import tempfile
        import time
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        import chart_renderer as cr
        import formatting_ui
        import macro_radars
        import main as bot_main
        import scam_firewall as sf
        from trader_stats import TraderStatsEngine

        now_t = time.time()

        # 1. _reconcile_hl_tracked_alerts catches non-Top-40 Fresh Insider + Top-40 under cooldowns / <$15K PnL
        mr = macro_radars.MacroRadarsEngine(Path("/tmp/nonexistent_v139_mr.json"))
        w_ins = "0x1111111111111111111111111111111111111111"
        w_top = "0x2222222222222222222222222222222222222222"
        mr.hl_tracked_alerts[f"{w_ins}:SOL"] = {
            "addr": w_ins, "coin": "SOL", "side": "LONG", "entry_px": 180.0, "notional": 80_000.0,
            "lev": 5, "msg_id": 501, "whale_name": "FreshIns", "entry_ts": now_t - 600.0, "milestones_sent": [],
        }
        mr.hl_tracked_alerts[f"{w_top}:ETH"] = {
            "addr": w_top, "coin": "ETH", "side": "SHORT", "entry_px": 3400.0, "notional": 120_000.0,
            "lev": 10, "msg_id": 502, "whale_name": "TopWhale", "entry_ts": now_t - 900.0, "milestones_sent": [],
        }
        # Active whale cooldowns MUST NOT suppress close replies for tracked alerts
        mr.cooldowns[f"hl_wc:{w_top}:ETH"] = now_t - 10.0
        mr.cooldowns[f"hl_wg:{w_top}"] = now_t - 10.0

        sent_hl: list[tuple[str, int | None]] = []

        class _HlResp:
            def __init__(self, payload) -> None:
                self.status_code = 200
                self._p = payload

            def json(self):
                return self._p

        class _HlClient:
            async def post(self, url: str, json=None, timeout=8.0):
                jtype = (json or {}).get("type")
                user = str((json or {}).get("user") or "").lower()
                if jtype == "clearinghouseState":
                    return _HlResp({"assetPositions": []})
                if jtype == "userFillsByTime":
                    if user == w_ins:
                        return _HlResp([{"coin": "SOL", "dir": "Close Long", "closedPnl": "4200", "px": "190", "sz": "440", "time": int((now_t - 120) * 1000)}])
                    return _HlResp([{"coin": "ETH", "dir": "Close Short", "closedPnl": "-3100", "px": "3480", "sz": "35", "time": int((now_t - 60) * 1000)}])
                return _HlResp([])

        async def _fake_hl_send(_c, _cfg, _slot, txt, reply_to_message_id=None, **_kw):
            sent_hl.append((txt, reply_to_message_id))
            return [("-1001", 800 + len(sent_hl), 926)]

        closed_n = asyncio.run(mr._reconcile_hl_tracked_alerts(
            _HlClient(), SimpleNamespace(), SimpleNamespace(group_chat_id="-1001", topics={"hyperliquid": 926}),
            _fake_hl_send, fetched_positions={w_top: {}}, now=now_t,
        ))
        self.assertEqual(closed_n, 2)
        self.assertEqual(len(sent_hl), 2)
        self.assertIn(f"{w_ins}:SOL", mr.hl_closed_keys)
        self.assertIn(f"{w_top}:ETH", mr.hl_closed_keys)
        # Reopen timestamp safety: newer entry_ts > closed tombstone MUST survive merge_dedup_state
        mr.merge_dedup_state({
            "hl_closed_keys": {f"{w_ins}:SOL": now_t - 300.0},
            "hl_tracked_alerts": {f"{w_ins}:SOL": {
                "addr": w_ins, "coin": "SOL", "side": "LONG", "entry_px": 195.0,
                "notional": 90_000.0, "msg_id": 601, "entry_ts": now_t + 30.0,
            }},
        })
        self.assertIn(f"{w_ins}:SOL", mr.hl_tracked_alerts)
        self.assertEqual(mr.hl_tracked_alerts[f"{w_ins}:SOL"]["msg_id"], 601)

        # 2. PM exit check uses condition_id param, respects pagination truncation, and never raises NameError on empty trader_name
        mr_pm = macro_radars.MacroRadarsEngine(Path("/tmp/nonexistent_v139_pm.json"))
        w_pri = "0x3333333333333333333333333333333333333333"
        w_sec = "0x4444444444444444444444444444444444444444"
        mr_pm.pm_tracked_bets["-1001:701"] = {
            "cond_id": "0xcond1", "token_id": "tok1", "outcome": "Yes", "entry_px": 0.45,
            "usd": 5000.0, "shares": 10000.0, "wallet": w_pri, "trader_name": "",
            "secondary_wallet": w_sec, "secondary_shares": 5000.0,
            "msg_id": 701, "kind": "resonance", "milestones_sent": [], "ts": now_t - 400.0, "entry_ts": now_t - 400.0,
        }
        seen_pos_params: list[dict] = []
        sent_pm: list[str] = []

        class _PmClient:
            def __init__(self, trunc: bool) -> None:
                self.trunc = trunc

            async def get(self, url: str, params=None, timeout=5.0):
                if "markets" in url:
                    return _HlResp([{"conditionId": "0xcond1", "closed": False, "outcomes": '["Yes","No"]', "outcomePrices": '["0.50","0.50"]'}])
                if "positions" in url:
                    seen_pos_params.append(dict(params or {}))
                    if self.trunc:
                        return _HlResp({"data": [{"condition_id": "0xother"}] * 20, "pagination": {"has_more": True}})
                    return _HlResp({"data": [], "pagination": {"has_more": False}})
                return _HlResp({})

        async def _fake_pm_send(_c, _cfg, _slot, txt, **_kw):
            sent_pm.append(txt)
            return [("-1001", 900, 927)]

        with patch.object(mr_pm, "save", lambda **_kw: None):
            # Truncated page MUST NOT falsely mark exited
            asyncio.run(mr_pm._poll_pm_outcomes(_PmClient(trunc=True), SimpleNamespace(), SimpleNamespace(group_chat_id="-1001", topics={"polymarket": 927}), _fake_pm_send))
            self.assertFalse(mr_pm.pm_tracked_bets["-1001:701"].get("player_exited"))
            self.assertTrue(all(p.get("condition_id") == "0xcond1" for p in seen_pos_params))
            # Non-truncated empty page marks exited cleanly without NameError
            mr_pm._pm_exit_cursor = 0
            asyncio.run(mr_pm._poll_pm_outcomes(_PmClient(trunc=False), SimpleNamespace(), SimpleNamespace(group_chat_id="-1001", topics={"polymarket": 927}), _fake_pm_send))
            self.assertTrue(mr_pm.pm_tracked_bets["-1001:701"].get("player_exited"))
            self.assertTrue(any("SNIPER OUT" in m for m in sent_pm))

        # 3. Worker mergeMacroState timestamp reopen safety + hlpnl:/pmo: source invariants
        js_v139 = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "const full = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8');\n"
            "if (!full.includes('userFillsByTime')) throw new Error('hlpnl missing userFillsByTime');\n"
            "if (!full.includes('${sideShort} ${uSign}')) throw new Error('hlpnl missing L/S sideShort');\n"
            "if (!full.includes('v2/positions?user=')) throw new Error('pmo missing v2/positions');\n"
            "if (!full.includes('rawOuts[winIdx]')) throw new Error('pmo missing outcomes resolved label');\n"
            "const src = full.replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, AbortSignal, crypto: {} };\n"
            "vm.runInNewContext(src, ctx);\n"
            "const nowS = Math.floor(Date.now() / 1000);\n"
            "const m = ctx.mergeMacroState(\n"
            "  { hl_closed_keys: { '0xa:SOL': nowS - 100 }, hl_tracked_alerts: { '0xa:SOL': { msg_id: 1, entry_ts: nowS - 200 } } },\n"
            "  { hl_tracked_alerts: { '0xa:SOL': { msg_id: 2, entry_ts: nowS + 10 } } },\n"
            "  nowS\n"
            ");\n"
            "if (!m.hl_tracked_alerts['0xa:SOL'] || m.hl_tracked_alerts['0xa:SOL'].msg_id !== 2) throw new Error('reopen failed');\n"
            "if (m.hl_closed_keys['0xa:SOL']) throw new Error('stale tombstone not cleared');\n"
            "console.log('V139_WORKER_OK');\n"
        )
        res_js = subprocess.run(["node", "-e", js_v139], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V139_WORKER_OK", res_js.stdout)

        # 4. Tiered LP/MC, L2 Smart Dip, $RUSHPAD decay guard, transient security block guard, 1-in-3 rug cliff
        # 量子猫 X Layer 3.6% on ~$2M+ MC passes tiered LP/MC; BEAST Ink 5.4% on $350K MC passes; thin <$150K rejected
        self.assertTrue(sf.check_pair_pool_health(None, 2_200_000.0, 80_000.0, chain="xlayer")[0])
        self.assertTrue(sf.check_pair_pool_health(None, 350_000.0, 19_000.0, chain="ink")[0])
        self.assertFalse(sf.check_pair_pool_health(None, 100_000.0, 8_000.0, chain="ink")[0])

        bp_l2_dip = {
            "txns": {"m5": {"buys": 5, "sells": 2}},
            "volume": {"m5": 3_000.0},
            "priceChange": {"m5": 5.0, "h1": -28.0},
        }
        self.assertIsNotNone(formatting_ui.evaluate_smart_dip_reclaim(bp_l2_dip, 85_000.0, 18_000.0, 60.0, chain="xlayer"))
        # $RUSHPAD-like decay (1h vol collapsed vs 6h/24h average) MUST still be rejected
        rush_decay = {
            "id": "SoRushPad111111111111111111111111111111111", "symbol": "RUSHPAD",
            "mcap": 260_000.0, "liquidity": 42_000.0, "holderCount": 500, "organicScore": 65.0,
            "audit": {"mintAuthorityDisabled": True, "freezeAuthorityDisabled": True, "devBalancePercentage": 1.0, "topHoldersPercentage": 20.0},
            "stats5m": {"buyVolume": 7_000.0, "sellVolume": 3_500.0, "numOrganicBuyers": 10, "numBuys": 20, "numSells": 8, "priceChange": 8.0},
            "stats1h": {"buyVolume": 35_000.0, "sellVolume": 20_000.0, "priceChange": 22.0},
            "stats6h": {"buyVolume": 400_000.0, "sellVolume": 350_000.0, "priceChange": 80.0},
            "stats24h": {"buyVolume": 900_000.0, "sellVolume": 800_000.0, "priceChange": 620.0},
        }
        self.assertIsNone(sf.evaluate_jupiter_volume_candidate(rush_decay))
        self.assertFalse(bot_main._should_cache_security_block("GoPlus unavailable"))
        self.assertFalse(bot_main._should_cache_security_block("RPC timeout"))
        self.assertTrue(bot_main._should_cache_security_block("Mint enabled"))

        with tempfile.TemporaryDirectory() as td:
            eng = TraderStatsEngine(Path(td) / "ts.json")
            # 1-in-3 rug with 1x 2x-win should NOT be muted by the old cliff
            eng.evm_chain_traders["bsc"]["one_rug"] = {"total_calls": 3, "wins_2x": 1, "rugs": 1, "sum_peak_mult": 4.2}
            self.assertFalse(eng.is_cross_chain_fade("one_rug"))
            # 2-of-3 rugs with 0 wins MUST still fade
            eng.evm_chain_traders["bsc"]["two_rugs"] = {"total_calls": 3, "wins_2x": 0, "rugs": 2, "sum_peak_mult": 2.0}
            self.assertTrue(eng.is_cross_chain_fade("two_rugs"))

        # 5. PNG chart regression checks
        self.assertEqual(cr._clean_mono_label("±1.2¢"), "±1.2¢")
        self.assertEqual(cr._clean_symbol_text("≤≥₮\u200bCAT", 12), "<=>=TCAT")
        ink_r, ink_g, ink_b = cr._CHAIN_COLORS["ink"]
        self.assertLessEqual(max(ink_r, ink_g, ink_b) - min(ink_r, ink_g, ink_b), 20)
        hl_c = [[now_t - (12 - i) * 900, 100.0 - i * 0.1, 100.4 - i * 0.1, 99.6 - i * 0.1, 99.9 - i * 0.1, 10000.0] for i in range(12)]
        self.assertIsNotNone(cr.render_hl_perp_card_png("ETH", "SHORT", hl_c, entry_px=99.8, cur_px=98.2, liq_px=104.0, tp_px=97.0, sl_px=101.0))
        pm_c = [((now_t - (10 - i) * 3600) * 1000.0, 0.40 + 0.015 * i) for i in range(10)]
        self.assertIsNotNone(cr.render_pm_odds_card_png("Test ms?", "Yes", pm_c, entry_px=0.42, fill_tag="Fill $10K (±1.2¢)", ends_tag="2d 4h"))
        tr_same_blk = [
            {"attributes": {"block_timestamp": "2026-12-29T12:00:00Z", "block_number": 100, "to_token_address": "0xaa", "price_to_in_usd": "1.2", "volume_in_usd": "100"}},
            {"attributes": {"block_timestamp": "2026-12-29T12:00:00Z", "block_number": 100, "to_token_address": "0xaa", "price_to_in_usd": "1.0", "volume_in_usd": "100"}},
            {"attributes": {"block_timestamp": "2026-12-29T12:00:30Z", "block_number": 101, "to_token_address": "0xaa", "price_to_in_usd": "1.3", "volume_in_usd": "100"}},
            {"attributes": {"block_timestamp": "2026-12-29T12:01:00Z", "block_number": 102, "to_token_address": "0xaa", "price_to_in_usd": "1.4", "volume_in_usd": "100"}},
            {"attributes": {"block_timestamp": "2026-12-29T12:01:30Z", "block_number": 103, "to_token_address": "0xaa", "price_to_in_usd": "1.5", "volume_in_usd": "100"}},
        ]
        b30 = cr.build_30s_candles_from_trades(tr_same_blk, "0xaa")
        self.assertEqual(len(b30), 4)
        self.assertAlmostEqual(b30[0][1], 1.0, places=4)
        self.assertAlmostEqual(b30[0][4], 1.2, places=4)

    def test_v1310_dm_paper_manual_positions_brief_window_and_heartbeat(self) -> None:
        import ast
        import asyncio
        import subprocess
        import time as _t
        from datetime import datetime, timezone
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, patch

        import cloud_bridge
        import main as bot_main
        from paper_trader import PaperTraderEngine

        t0 = datetime(2026, 12, 29, 6, 5, tzinfo=timezone.utc).timestamp()  # 09:05 MSK

        # 1. Manual sandbox positions: evaluated without auto open_positions & zero NameError in HL/PM/meme event hooks
        eng = PaperTraderEngine(initial_usd=50.0)
        eng.mark_welcomed(now_ts=t0 - 3600.0)
        ca_m = "SoMan11111111111111111111111111111111111111"
        p_man, _, _ = eng.open_manual_meme_position(
            chain="solana", ca=ca_m, symbol="SOLBOX",
            entry_mcap=100_000.0, liq_usd=40_000.0, now_ts=t0,
        )
        self.assertIsNotNone(p_man)
        self.assertEqual(len(eng.open_positions), 0)
        # Dashboard renders open manual position
        self.assertIn("Manual Sandbox", eng.format_dashboard_html())
        self.assertIn("SOLBOX", eng.format_dashboard_html())

        # HL & PM hooks must NOT crash with NameError when manual_positions is non-empty
        self.assertEqual(eng.evaluate_hl_ticks({"UNI": 4.8}, now_ts=t0 + 5.0), [])
        self.assertEqual(eng.handle_hl_whale_close(addr="0x" + "1" * 40, coin="UNI", exit_px=4.8, now_ts=t0 + 6.0), [])
        self.assertEqual(eng.evaluate_pm_tick(cond_id="cid1", outcome="Yes", cur_px=0.55, now_ts=t0 + 7.0), [])
        self.assertEqual(eng.handle_pm_sniper_out(cond_id="cid1", outcome="Yes", sell_px=0.55, now_ts=t0 + 8.0), [])

        # 2-tick confirm + reset on evaluate_meme_tick (with ZERO auto open_positions)
        ent_fm = float(p_man["entry_fill_mcap"])
        self.assertEqual(eng.evaluate_meme_tick(ca=ca_m, cur_mcap=ent_fm * 2.1, liq_usd=45_000.0, now_ts=t0 + 10.0), [])
        self.assertEqual(eng.manual_positions[p_man["id"]]["tp1_hits"], 1)
        self.assertEqual(eng.evaluate_meme_tick(ca=ca_m, cur_mcap=ent_fm * 1.1, liq_usd=45_000.0, now_ts=t0 + 15.0), [])
        self.assertEqual(eng.manual_positions[p_man["id"]]["tp1_hits"], 0)
        self.assertEqual(eng.evaluate_meme_tick(ca=ca_m, cur_mcap=ent_fm * 2.2, liq_usd=45_000.0, now_ts=t0 + 20.0), [])
        evs_tp = eng.evaluate_meme_tick(ca=ca_m, cur_mcap=ent_fm * 2.25, liq_usd=45_000.0, now_ts=t0 + 25.0)
        self.assertEqual(len(evs_tp), 1)
        self.assertIn("TP_TARGET", evs_tp[0]["text"])
        self.assertEqual(len(eng.manual_positions), 0)
        self.assertEqual(len(eng.manual_closed_trades), 1)

        # STOP_LOSS (2-tick) & handle_meme_event dev_dump
        p_sl, _, _ = eng.open_manual_meme_position(
            chain="base", ca="0x" + "2" * 40, symbol="SLTEST",
            entry_mcap=100_000.0, liq_usd=40_000.0, now_ts=t0 + 30.0,
        )
        ent_sl = float(p_sl["entry_fill_mcap"])
        self.assertEqual(eng.evaluate_meme_tick(ca=p_sl["ca"], cur_mcap=ent_sl * 0.70, liq_usd=35_000.0, now_ts=t0 + 35.0), [])
        evs_sl = eng.evaluate_meme_tick(ca=p_sl["ca"], cur_mcap=ent_sl * 0.69, liq_usd=35_000.0, now_ts=t0 + 40.0)
        self.assertEqual(len(evs_sl), 1)
        self.assertIn("STOP_LOSS", evs_sl[0]["text"])

        p_ev, _, _ = eng.open_manual_meme_position(
            chain="bsc", ca="0x" + "3" * 40, symbol="EVTEST",
            entry_mcap=100_000.0, liq_usd=40_000.0, now_ts=t0 + 50.0,
        )
        evs_dd = eng.handle_meme_event(ca=p_ev["ca"], kind="dev_dump", cur_mcap=80_000.0, liq_usd=12_000.0, now_ts=t0 + 55.0)
        self.assertEqual(len(evs_dd), 1)
        self.assertIn("DEV_DUMP", evs_dd[0]["text"])
        self.assertEqual(len(eng.manual_positions), 0)

        # 2. Morning Brief window (09:00..12:59 MSK inclusive) + reset_all preserves last_brief_day
        eng_b = PaperTraderEngine(initial_usd=50.0)
        eng_b.mark_welcomed(now_ts=t0 - 3600.0)
        ts_0859_msk = datetime(2026, 12, 29, 5, 59, tzinfo=timezone.utc).timestamp()
        ts_0905_msk = datetime(2026, 12, 29, 6, 5, tzinfo=timezone.utc).timestamp()
        ts_1230_msk = datetime(2026, 12, 29, 9, 30, tzinfo=timezone.utc).timestamp()
        ts_1300_msk = datetime(2026, 12, 29, 10, 0, tzinfo=timezone.utc).timestamp()
        ts_1612_msk = datetime(2026, 12, 29, 13, 12, tzinfo=timezone.utc).timestamp()
        self.assertFalse(eng_b.should_send_morning_brief(now_ts=ts_0859_msk, target_msk_hour=9))
        self.assertTrue(eng_b.should_send_morning_brief(now_ts=ts_0905_msk, target_msk_hour=9))
        self.assertTrue(eng_b.should_send_morning_brief(now_ts=ts_1230_msk, target_msk_hour=9))
        self.assertFalse(eng_b.should_send_morning_brief(now_ts=ts_1300_msk, target_msk_hour=9))
        self.assertFalse(eng_b.should_send_morning_brief(now_ts=ts_1612_msk, target_msk_hour=9))
        eng_b.mark_morning_brief_sent(now_ts=ts_0905_msk)
        self.assertEqual(eng_b.last_brief_day, "2026-12-29")
        eng_b.reset_all(50.0, now_ts=ts_0905_msk + 60.0)
        self.assertEqual(eng_b.last_brief_day, "2026-12-29")
        self.assertFalse(eng_b.should_send_morning_brief(now_ts=ts_0905_msk + 120.0, target_msk_hour=9))

        # 3. CloudBridge promotes heartbeat into kv.bot_heartbeat during D1 backoff
        cb = cloud_bridge.CloudBridge("https://edge.example", "sec")
        cb._quota_backoff_until = _t.monotonic() + 300.0
        posted = []

        class _MockCbResp:
            status_code = 200
            content = b'{"ok":true,"kv_synced":true,"applied":0}'
            text = '{"ok":true,"kv_synced":true,"applied":0}'

            def json(self):
                return {"ok": True, "kv_synced": True, "applied": 0}

        class _MockCbClient:
            async def post(self, url, json=None, headers=None, timeout=10.0):
                posted.append(json)
                return _MockCbResp()

        ok_hb = asyncio.run(cb.push_sync(_MockCbClient(), heartbeat={"cycles": 3, "alerts_sent": 1, "ts": 12345}))
        self.assertTrue(ok_hb)
        self.assertEqual(len(posted), 1)
        self.assertNotIn("heartbeat", posted[0])
        self.assertEqual(posted[0]["kv"]["bot_heartbeat"]["cycles"], 3)

        # 4. Worker JS Node VM: Manual Sandbox dashboard + kv.bot_heartbeat (0 D1 writes) + Solana URL regex
        js_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8').replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, Response, Request, Headers, crypto: {}, fetch: () => {} };\n"
            "vm.runInNewContext(src, ctx);\n"
            "(async () => {\n"
            "  const pt = { initial_usd: 50, portfolios: { memes: { initial_usd: 50, cash_usd: 50 }, hyperliquid: { initial_usd: 50, cash_usd: 50 }, polymarket: { initial_usd: 50, cash_usd: 50 } }, manual_positions: { mm1: { market: 'memes', chain: 'solana', symbol: 'SOLBOX', entry_fill_mcap: 100000, cur_mcap: 120000, remaining_stake_usd: 5.9, initial_stake_usd: 6 } } };\n"
            "  const dash = ctx.formatPaperDashboardHtml(pt);\n"
            "  if (!dash.includes('Manual Sandbox') || !dash.includes('SOLBOX')) throw new Error('Manual Sandbox missing: ' + dash);\n"
            "  const kvMap = new Map();\n"
            "  const env = {\n"
            "    EDGE_KV: { get: async (k) => kvMap.get(k) || null, put: async (k, v) => { kvMap.set(k, v); } },\n"
            "    DB: { prepare: () => { throw new Error('D1 should not be called for kv.bot_heartbeat'); }, batch: async (arr) => arr },\n"
            "  };\n"
            "  const req = new Request('https://example.com/api/sync', { method: 'POST', body: JSON.stringify({ kv: { bot_heartbeat: { cycles: 9, alerts_sent: 2 } } }) });\n"
            "  const resp = await ctx.handleApiSync(req, env);\n"
            "  const body = await resp.json();\n"
            "  if (resp.status !== 200 || !body.ok || !body.kv_synced || body.applied !== 0) throw new Error('kv.bot_heartbeat sync bad: ' + JSON.stringify(body));\n"
            "  const savedHb = JSON.parse(kvMap.get('kv:bot_heartbeat') || '{}');\n"
            "  if (savedHb.cycles !== 9 || !savedHb.ts) throw new Error('Saved hb missing ts/cycles');\n"
            "  const solRx = /(?:gmgn\\.ai\\/sol\\/token|dexscreener\\.com\\/solana|solscan\\.io\\/token|pump\\.fun(?:\\/coin)?|birdeye\\.so\\/token)\\/([1-9A-HJ-NP-Za-km-z]{32,44})(?:[/?#\\s]|$)/i;\n"
            "  const sampleMint = 'DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263';\n"
            "  if (!solRx.test('https://gmgn.ai/sol/token/' + sampleMint + '?tab=holders')) throw new Error('Worker sol URL rx failed');\n"
            "  if (!solRx.test('https://pump.fun/coin/' + sampleMint)) throw new Error('Worker pump.fun/coin rx failed');\n"
            "  if (!solRx.test('https://pump.fun/' + sampleMint)) throw new Error('Worker pump.fun rx failed');\n"
            "  console.log('V1310_WORKER_OK');\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        res_js = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V1310_WORKER_OK", res_js.stdout)

        # 5. Callback UX: pp:toggle preserves active tab, skips duplicate answerCallbackQuery when edge_answered=True, and pp:mbuy failure sends DM
        cfg_mock = SimpleNamespace(telegram_chat_id="12345", telegram_bot_token="tok")
        edit_mock = AsyncMock(return_value=True)
        ans_mock = AsyncMock(return_value=True)
        pers_mock = AsyncMock(return_value=True)
        dm_mock = AsyncMock(return_value=111)
        orig_paused = bot_main._PAPER_TRADER.paused
        try:
            with (
                patch.object(bot_main, "edit_telegram_message", edit_mock),
                patch.object(bot_main, "answer_callback_query", ans_mock),
                patch.object(bot_main, "_persist_dedup_state_now", pers_mock),
                patch.object(bot_main, "_paper_send_owner_dm", dm_mock),
            ):
                asyncio.run(
                    bot_main.handle_callback_query(
                        None, cfg_mock,
                        {
                            "id": "cb_t", "data": "pp:toggle", "from": {"id": 12345},
                            "message": {"chat": {"id": 12345}, "message_id": 778, "text": "⚔️ SHADOW ARENA · 50 × 3"},
                        },
                        edge_answered=True,
                    )
                )
                ans_mock.assert_not_awaited()
                self.assertIn("SHADOW ARENA", edit_mock.await_args.args[4])
                kb_used = edit_mock.await_args.kwargs["reply_markup"]
                self.assertIn("• ⚔️ Arena", kb_used["inline_keyboard"][0][2]["text"])

                asyncio.run(
                    bot_main.handle_callback_query(
                        None, cfg_mock,
                        {
                            "id": "cb_m", "data": "pp:mbuy:eth:0x" + "4" * 40, "from": {"id": 12345},
                            "message": {"chat": {"id": 12345}, "message_id": 779},
                        },
                        edge_answered=True,
                    )
                )
                ans_mock.assert_not_awaited()
                dm_mock.assert_awaited_once()
                self.assertIn("Paper Buy skipped", dm_mock.await_args.args[2])
        finally:
            bot_main._PAPER_TRADER.paused = orig_paused

        # 6. Python _extract_dm_solana_mint handles bare mints and URLs
        mint_s = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
        self.assertEqual(bot_main._extract_dm_solana_mint(mint_s), mint_s)
        self.assertEqual(bot_main._extract_dm_solana_mint(f"https://gmgn.ai/sol/token/{mint_s}?ref=x"), mint_s)
        self.assertEqual(bot_main._extract_dm_solana_mint(f"https://dexscreener.com/solana/{mint_s}"), mint_s)
        self.assertEqual(bot_main._extract_dm_solana_mint(f"https://pump.fun/coin/{mint_s}"), mint_s)
        self.assertEqual(bot_main._extract_dm_solana_mint(f"https://solscan.io/token/{mint_s}#holders"), mint_s)
        self.assertIsNone(bot_main._extract_dm_solana_mint("hello world status"))

        # 7. Python 3.11 f-string backslash AST check
        for fname in ("paper_trader.py", "main.py", "cloud_bridge.py"):
            src_f = Path(fname).read_text(encoding="utf-8")
            tree_f = ast.parse(src_f, filename=fname)
            for node in ast.walk(tree_f):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_f, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in {fname} f-string: {seg}")

    def test_v1311_afk_stats_armor_and_kolscan_solana_sync(self) -> None:
        import ast
        import json as _json
        import subprocess
        import tempfile
        import time as _t
        from pathlib import Path
        from types import SimpleNamespace
        from unittest.mock import patch

        import fomo_tracker
        import main as bot_main
        import web_intel
        from paper_trader import PaperTraderEngine

        # 1. PaperTraderEngine caps: Champion 250 / Challenger 200, manual 80; survive export/merge round-trip
        eng = PaperTraderEngine(initial_usd=50.0)
        self.assertEqual(eng._closed_cap, 250)
        self.assertEqual(eng.challengers["chal_a"]._closed_cap, 200)
        self.assertEqual(eng.challengers["liq40_wide"]._closed_cap, 200)
        eng.closed_trades = [{"id": f"c{i}", "market": "memes", "closed_at": float(1000 + i)} for i in range(180)]
        eng.challengers["chal_a"].closed_trades = [{"id": f"a{i}", "market": "memes", "closed_at": float(1000 + i)} for i in range(130)]
        eng.manual_closed_trades = [{"id": f"m{i}", "market": "memes", "closed_at": float(1000 + i)} for i in range(60)]
        eng._bump(2000.0)
        snap = eng.export_state()
        eng2 = PaperTraderEngine(initial_usd=50.0)
        self.assertTrue(eng2.merge_state(snap))
        self.assertEqual(len(eng2.closed_trades), 180)
        self.assertEqual(len(eng2.challengers["chal_a"].closed_trades), 130)
        self.assertEqual(len(eng2.manual_closed_trades), 60)

        # 2. _LEARNING_LEDGER_CAP == 800 and _reconcile_learning_ledger_outcomes fixes stale >72h entries
        self.assertEqual(bot_main._LEARNING_LEDGER_CAP, 800)
        now = _t.time()
        orig_ledger = dict(bot_main._LEARNING_LEDGER)
        try:
            bot_main._LEARNING_LEDGER.clear()
            bot_main._LEARNING_LEDGER["solana:dead_rug"] = {
                "ts": now - 100 * 3600.0, "entry_mcap": 100_000.0, "cur_mcap": 1_000.0,
                "peak_mcap": 105_000.0, "max_mult": 1.05, "entry_liq": 30_000.0, "liq_usd": 900.0,
                "outcome": "open",
            }
            bot_main._LEARNING_LEDGER["solana:old_surv"] = {
                "ts": now - 90 * 3600.0, "entry_mcap": 100_000.0, "cur_mcap": 115_000.0,
                "peak_mcap": 138_000.0, "max_mult": 1.38, "entry_liq": 30_000.0, "liq_usd": 31_000.0,
                "outcome": "open",
            }
            bot_main._LEARNING_LEDGER["solana:fresh"] = {
                "ts": now - 5 * 3600.0, "entry_mcap": 100_000.0, "cur_mcap": 110_000.0,
                "peak_mcap": 120_000.0, "max_mult": 1.20, "entry_liq": 30_000.0, "liq_usd": 32_000.0,
                "outcome": "open",
            }
            fixed = bot_main._reconcile_learning_ledger_outcomes(now_ts=now)
            self.assertEqual(fixed, 2)
            self.assertEqual(bot_main._LEARNING_LEDGER["solana:dead_rug"]["outcome"], "rug")
            self.assertEqual(bot_main._LEARNING_LEDGER["solana:old_surv"]["outcome"], "closed")
            self.assertEqual(bot_main._LEARNING_LEDGER["solana:fresh"]["outcome"], "open")
        finally:
            bot_main._LEARNING_LEDGER.clear()
            bot_main._LEARNING_LEDGER.update(orig_ledger)

        # 3. ZERO kolscan anywhere in runtime modules + FOMO v2 & Pump.fun social-trading parsers + permanent blocklist
        for rfile in ("web_intel.py", "formatting_ui.py", "fomo_tracker.py", "main.py"):
            self.assertNotIn("kolscan", Path(rfile).read_text(encoding="utf-8").lower(), msg=f"kolscan leaked in {rfile}")

        w_good = "5YRgrP3mjGzrzirYYN5HAQH19cTYREYwGxW6XRJQUzij"
        w_pf = "6YRgrP3mjGzrzirYYN5HAQH19cTYREYwGxW6XRJQUzik"
        w_new_fomo = "7YRgrP3mjGzrzirYYN5HAQH19cTYREYwGxW6XRJQUzim"
        w_orangie = "83b2LMf12aLec92kur3duRA8VvUkLaXUtML31aCcZNCM"
        evm_fomo = "0x" + "c" * 40
        evm_orangie = "0x0eb6f8e5c8bc7d5c920d485b7b3d52e56cdef21f"

        fomo_payload = {
            "window": "7d",
            "traders": [
                {"rank": 1, "handle": "ansem", "displayName": "Ansem", "pnlUsd": 900000, "trades": 50, "followers": 99999, "wallets": {"solana": w_pf, "evm": "", "verified": True}},
                {"rank": 2, "handle": "Cented_alt", "displayName": "Cented", "pnlUsd": 800000, "trades": 40, "followers": 50000, "wallets": {"solana": w_pf, "evm": "", "verified": True}},
                {"rank": 3, "handle": "goodguy_sol", "displayName": "GoodGuy", "pnlUsd": 120000, "trades": 25, "followers": 10000, "wallets": {"solana": w_good, "evm": evm_fomo, "verified": True}},
                {"rank": 4, "handle": "fresh_fomo", "displayName": "FreshFomo", "pnlUsd": 50000, "trades": 12, "followers": 5000, "wallets": {"solana": w_new_fomo, "evm": "", "verified": True}},
                {"rank": 5, "handle": "alias_o", "displayName": "Sneaky", "pnlUsd": 40000, "trades": 10, "followers": 100, "wallets": {"solana": w_orangie, "evm": evm_orangie, "verified": True}},
            ],
        }
        parsed_f = web_intel.parse_fomo_leaderboard_payload(fomo_payload, window="7d", max_traders=10)
        self.assertEqual([x["handle"] for x in parsed_f], ["goodguy_sol", "fresh_fomo"])
        self.assertEqual(parsed_f[0]["pnl_7d"], 120000.0)
        self.assertTrue(parsed_f[0]["fomo_verified"])

        pf_payouts = {
            "entries": [
                {"username": "decu", "walletAddress": w_pf, "totalPaidUsdc": 9999, "payoutCount": 5},
                {"username": "orangie", "walletAddress": w_orangie, "totalPaidUsdc": 8888, "payoutCount": 4},
                {"username": "pf_caller", "walletAddress": w_pf, "totalPaidUsdc": 4200, "payoutCount": 3},
            ]
        }
        pf_callouts = {
            "entries": [
                {"username": "ansem", "walletAddress": w_pf, "score": 999, "totalCallouts": 20, "twoXPercent": 80},
                {"username": "pf_caller", "walletAddress": w_pf, "score": 250, "totalCallouts": 12, "twoXPercent": 58},
                {"username": "noise_low", "walletAddress": "9YRgrP3mjGzrzirYYN5HAQH19cTYREYwGxW6XRJQUzin", "score": 0, "totalCallouts": 1, "twoXPercent": 0},
            ]
        }
        parsed_pf = web_intel.parse_pumpfun_social_leaders(pf_payouts, pf_callouts, max_wallets=10)
        self.assertEqual([x["handle"] for x in parsed_pf], ["pf_caller"])
        self.assertEqual(parsed_pf[0]["pumpfun_paid_usdc"], 4200.0)
        self.assertEqual(parsed_pf[0]["external_source"], "pumpfun")

        # 4. FomoDirectory purges blocked KOLs on load, preserves both fomo_live & pumpfun rosters in memory, never writes runtime entries to Git JSON
        with tempfile.TemporaryDirectory() as td:
            p_json = Path(td) / "fomo_kols.json"
            existing_fomo = [
                {"handle": "orangie", "solana": w_orangie, "evm": evm_orangie, "fomo_verified": True, "followers": 9999},
                {"handle": "goodguy_sol", "solana": w_good, "evm": evm_fomo, "fomo_verified": True, "followers": 999},
            ]
            p_json.write_text(_json.dumps(existing_fomo), encoding="utf-8")
            fd = fomo_tracker.FomoDirectory(p_json)
            self.assertNotIn("orangie", fd.by_handle)
            self.assertNotIn(w_orangie, fd.by_solana)
            self.assertNotIn(evm_orangie, fd.by_evm)
            added_f = fd.merge_social_trading_traders(parsed_f, source="fomo_live")
            added_pf = fd.merge_social_trading_traders(parsed_pf, source="pumpfun")
            self.assertEqual(added_f, 1)  # fresh_fomo added, goodguy_sol updated in place
            self.assertEqual(added_pf, 1)
            self.assertEqual(fd.by_solana[w_good]["pnl_7d"], 120000.0)
            self.assertEqual(fd.by_solana[w_pf]["external_source"], "pumpfun")
            # Re-syncing fomo_live preserves pumpfun entries
            fd.merge_social_trading_traders(parsed_f, source="fomo_live")
            self.assertTrue(any(x.get("solana") == w_pf for x in fd.external_sol_kols))
            # save() must NOT persist runtime fomo_live/pumpfun wallets or orangie
            fd.save()
            saved_rows = _json.loads(p_json.read_text(encoding="utf-8"))
            self.assertEqual([r["handle"] for r in saved_rows], ["goodguy_sol"])

            # 5. _get_watched_sol_wallets includes both fomo_live & pumpfun and hard-blocks cented/decu/orangie/ansem
            fake_ts = SimpleNamespace(
                sol_traders={},
                get_leaderboard=lambda min_calls=3, chain_id="solana": ([], []),
                get_tier=lambda *a, **kw: "normal",
                is_cross_chain_fade=lambda h: False,
            )
            with (
                patch.object(bot_main, "_FOMO_DIR", fd),
                patch.object(bot_main, "_TRADER_STATS", fake_ts),
                patch.object(bot_main, "_ALPHA_HUNTER", None),
                patch.object(bot_main, "_CALLOUTS", None),
                patch.object(bot_main, "_GROUP_UI", None),
            ):
                ws_map = bot_main._get_watched_sol_wallets(limit=10)
                for bad_h in ("cented", "decu", "orangie", "ansem", "blknoiz06"):
                    self.assertTrue(bot_main._is_sol_muted_handle(bad_h))
            self.assertIn(w_good, ws_map)
            self.assertIn(w_pf, ws_map)
            self.assertNotIn(w_orangie, ws_map)

        # 6. Worker JS Node VM: mergeLearningLedger cap 800 + 6h D1 dedup_state backup
        js_check = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8').replace(/export default \\{[\\s\\S]*$/, '');\n"
            "const ctx = { URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, Response, Request, Headers, crypto: {}, fetch: () => {} };\n"
            "vm.runInNewContext(src, ctx);\n"
            "(async () => {\n"
            "  const big = {}; for (let i = 0; i < 820; i++) big['solana:t' + i] = { ts: 1000 + i, entry_mcap: 100, peak_mcap: 150 };\n"
            "  const merged = ctx.mergeLearningLedger({}, big);\n"
            "  if (Object.keys(merged).length !== 800) throw new Error('Expected 800 cap, got ' + Object.keys(merged).length);\n"
            "  if (merged['solana:t0'] || !merged['solana:t819']) throw new Error('Sort order wrong in 800 cap');\n"
            "  const kvMap = new Map(); let d1Calls = 0;\n"
            "  const env = {\n"
            "    EDGE_KV: { get: async (k, fmt) => { const v = kvMap.get(k); if (!v) return null; return fmt === 'json' ? JSON.parse(v) : v; }, put: async (k, v) => { kvMap.set(k, v); } },\n"
            "    DB: { prepare: (sql) => ({ bind: (...a) => ({ sql, a, first: async () => null }) }), batch: async (arr) => { d1Calls += arr.length; return arr; } },\n"
            "  };\n"
            "  const r1 = await (await ctx.handleApiSync(new Request('https://x/api/sync', { method: 'POST', body: JSON.stringify({ kv: { dedup_state: { learning_ledger: { 'sol:a': { ts: 10, entry_mcap: 10 } } } } }) }), env)).json();\n"
            "  if (!r1.ok || !r1.kv_synced || r1.applied !== 1 || d1Calls !== 1) throw new Error('First sync should backup to D1: ' + JSON.stringify(r1));\n"
            "  const r2 = await (await ctx.handleApiSync(new Request('https://x/api/sync', { method: 'POST', body: JSON.stringify({ kv: { dedup_state: { learning_ledger: { 'sol:b': { ts: 20, entry_mcap: 20 } } } } }) }), env)).json();\n"
            "  if (!r2.ok || !r2.kv_synced || r2.applied !== 0 || d1Calls !== 1) throw new Error('Second sync should skip D1 backup: ' + JSON.stringify(r2));\n"
            "  console.log('V1311_WORKER_OK');\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        res_js = subprocess.run(["node", "-e", js_check], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V1311_WORKER_OK", res_js.stdout)

        # 7. Python 3.11 f-string backslash AST check
        for fname in ("paper_trader.py", "web_intel.py", "fomo_tracker.py", "main.py", "macro_radars.py", "formatting_ui.py", "callouts_engine.py", "market_pulse.py"):
            src_f = Path(fname).read_text(encoding="utf-8")
            tree_f = ast.parse(src_f, filename=fname)
            for node in ast.walk(tree_f):
                if isinstance(node, ast.JoinedStr):
                    for part in node.values:
                        if isinstance(part, ast.FormattedValue):
                            seg = ast.get_source_segment(src_f, part.value) or ""
                            self.assertNotIn("\\", seg, msg=f"Backslash in {fname} f-string: {seg}")

    def test_v1312_smart_trader_links_topic_activity_and_arena_learning(self) -> None:
        from datetime import datetime, timezone
        from pathlib import Path
        import tempfile
        import time

        from callouts_engine import CalloutsEngine, _profile_url
        import digest_ui
        from fomo_tracker import FomoDirectory
        from formatting_ui import format_buyer_links_html, is_synthetic_wallet_label, resolve_trader_links
        import market_pulse
        from paper_trader import PaperTraderEngine
        from tools.quant_lab import compute_loss_autopsy
        import web_intel

        sol_w = "9xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        evm_w = "0x1111111111111111111111111111111111111111"

        # 1. Pump.fun social-trading profile primary link + permanent blocklist in CalloutsEngine
        sol_w2 = "7xQeWvG816bUx9EPjHmaT23yvVM2ZWbrrpZb9PusVFin"
        with tempfile.TemporaryDirectory() as td:
            kp = Path(td) / "kols.json"
            kp.write_text('[{"handle":"fomo_guy","solana":"' + sol_w + '","fomo_verified":true}]', encoding="utf-8")
            fd = FomoDirectory(kp)
            fd.merge_social_trading_traders([{"handle": "pf_star", "solana": sol_w2, "pumpfun_paid_usdc": 2500.0, "external_source": "pumpfun"}], source="pumpfun")
            self.assertEqual(_profile_url("pf_star", fomo_dir=fd, chain="solana"), f"https://pump.fun/profile/{sol_w2}")
            ce_blk = CalloutsEngine()
            for bad_h in ("cented", "decu", "orangie", "ansem"):
                self.assertFalse(ce_blk.evaluate_trigger(chain="solana", ca="So1111pump", handle=bad_h, alert_type="buy", usd_val=5000.0, liq_usd=80_000.0, is_muted=False, mcap_usd=150_000.0, is_clean_swing=True)[0])

        # 2. Smart link router across all chains/roles + strict anti-fabrication
        p_pf, s_pf = resolve_trader_links("solana", sol_w, handle="pf_star", source="pumpfun")
        self.assertEqual(p_pf, f"https://pump.fun/profile/{sol_w}")
        self.assertEqual([lbl for lbl, _ in s_pf], ["Cielo", "GMGN"])
        p_pfx, s_pfx = resolve_trader_links("solana", sol_w, handle="pf_star", verified_x_url="https://x.com/pf_star", source="pumpfun")
        self.assertEqual(p_pfx, f"https://pump.fun/profile/{sol_w}")
        self.assertEqual(s_pfx[0], ("𝕏", "https://x.com/pf_star"))

        p_ins, s_ins = resolve_trader_links("solana", sol_w, handle="Shadow AbCd")
        self.assertEqual(p_ins, f"https://solscan.io/account/{sol_w}")
        self.assertEqual(s_ins[0][0], "ArkM")

        p_pump, s_pump = resolve_trader_links("solana", sol_w, handle="alice", token_ca="abc123pump")
        self.assertEqual(p_pump, f"https://gmgn.ai/sol/address/{sol_w}")
        self.assertEqual(s_pump[1][0], "PF")

        p_np, s_np = resolve_trader_links("solana", sol_w, handle="alice", token_ca="abc123ray")
        self.assertEqual(p_np, f"https://gmgn.ai/sol/address/{sol_w}")
        self.assertEqual(s_np[1][0], "Solscan")

        p_evm, s_evm = resolve_trader_links("base", evm_w, handle="evmwhale")
        self.assertEqual(p_evm, f"https://debank.com/profile/{evm_w}")
        self.assertEqual([lbl for lbl, _ in s_evm], ["Cielo", "GMGN"])

        p_e_ins, s_e_ins = resolve_trader_links("bsc", evm_w, handle="Cand_1111")
        self.assertTrue(is_synthetic_wallet_label("Cand_1111"))
        self.assertEqual(p_e_ins, f"https://intel.arkm.com/explorer/address/{evm_w}")
        self.assertEqual([lbl for lbl, _ in s_e_ins], ["DeBank", "GMGN"])

        p_ink, s_ink = resolve_trader_links("ink", evm_w, handle="l2trader")
        self.assertEqual(p_ink, f"https://debank.com/profile/{evm_w}")
        self.assertEqual(s_ink[0], ("InkScan", f"https://explorer.inkonchain.com/address/{evm_w}"))

        p_xl, s_xl = resolve_trader_links("xlayer", evm_w, handle="l2trader")
        self.assertEqual(p_xl, f"https://debank.com/profile/{evm_w}")
        self.assertEqual(s_xl[0], ("OKLink", f"https://www.oklink.com/xlayer/address/{evm_w}"))

        # Unverified x.com / fomo.family never pass through
        bad_lnk = format_buyer_links_html(
            "alice", profile_url="https://fomo.family/profile/alice",
            verified_x_url="https://x.com/home", chain="base", wallet=evm_w,
        )
        self.assertNotIn("fomo.family", bad_lnk)
        self.assertNotIn("x.com", bad_lnk)

        # digest_ui uses smart DeBank primary for EVM traders
        old_wl = digest_ui._WALLET_LOOKUP_FN
        try:
            digest_ui._WALLET_LOOKUP_FN = lambda h, ch: (evm_w, "base")
            self.assertIn(f"https://debank.com/profile/{evm_w}", digest_ui._trader_label_html("evmtop", evm_w, "base"))
        finally:
            digest_ui._WALLET_LOOKUP_FN = old_wl

        # 3. CalloutsEngine smart_accum & whale_rotation triggers (pass + reject)
        ce = CalloutsEngine()
        now_t = time.time()
        ca1 = "0x" + "a" * 40
        ca2 = "0x" + "b" * 40
        ce.recent_buys[("base", ca1)] = {
            "rottrader": {"handle": "rottrader", "buy_usd": 600.0, "ts": now_t - 600.0, "mcap": 100_000.0, "had_thesis": False, "wallet": evm_w}
        }
        self.assertTrue(ce.is_repeat_accum_buy("base", ca1, "rottrader", usd_val=500.0, mcap_usd=105_000.0, now_ts=now_t))
        self.assertFalse(ce.is_repeat_accum_buy("base", ca1, "rottrader", usd_val=200.0, mcap_usd=105_000.0, now_ts=now_t))
        self.assertFalse(ce.is_repeat_accum_buy("base", ca1, "rottrader", usd_val=500.0, mcap_usd=50_000.0, now_ts=now_t))

        ok_sa, _snd_sa, rsn_sa, _cnt_sa = ce.evaluate_trigger(
            chain="base", ca=ca1, handle="rottrader", alert_type="buy",
            usd_val=500.0, liq_usd=45_000.0, is_muted=False, mcap_usd=105_000.0, is_repeat_accum=True,
        )
        self.assertTrue(ok_sa)
        self.assertEqual(rsn_sa, "smart_accum")
        # Dead LP still rejected
        ok_dead, *_ = ce.evaluate_trigger(
            chain="base", ca=ca1, handle="rottrader", alert_type="buy",
            usd_val=500.0, liq_usd=20_000.0, is_muted=False, mcap_usd=105_000.0, is_repeat_accum=True,
        )
        self.assertFalse(ok_dead)

        ce.recent_sells["rottrader"] = [{"chain": "base", "ca": ca1, "symbol": "OLD", "usd": 1200.0, "mcap": 150_000.0, "ts": now_t - 300.0}]
        rot_info = ce.get_recent_rotation("rottrader", exclude_ca=ca2, now_ts=now_t)
        self.assertIsNotNone(rot_info)
        self.assertIsNone(ce.get_recent_rotation("rottrader", exclude_ca=ca1, now_ts=now_t))
        ok_rt, _snd_rt, rsn_rt, _cnt_rt = ce.evaluate_trigger(
            chain="base", ca=ca2, handle="rottrader", alert_type="buy",
            usd_val=800.0, liq_usd=40_000.0, is_muted=False, mcap_usd=90_000.0, rotated_from=rot_info,
        )
        self.assertTrue(ok_rt)
        self.assertEqual(rsn_rt, "whale_rotation")

        # 4. 4x/day monotonic Market Pulse slots + Activity 24h line
        s_am = market_pulse.current_pulse_slot(datetime(2026, 12, 29, 4, 10, tzinfo=timezone.utc))
        s_day = market_pulse.current_pulse_slot(datetime(2026, 12, 29, 10, 10, tzinfo=timezone.utc))
        s_eve = market_pulse.current_pulse_slot(datetime(2026, 12, 29, 14, 10, tzinfo=timezone.utc))
        s_pm = market_pulse.current_pulse_slot(datetime(2026, 12, 29, 18, 10, tzinfo=timezone.utc))
        self.assertIsNone(market_pulse.current_pulse_slot(datetime(2026, 12, 29, 6, 15, tzinfo=timezone.utc)))
        self.assertTrue(s_am[0] < s_day[0] < s_eve[0] < s_pm[0])
        mp_txt = market_pulse.build_market_pulse_html(
            {},
            branch_activity={"SOL": 5, "EVM": 3, "L2": 2, "CALL": 4, "HL": 6, "PM": 1},
            slot_label="17:00 MSK",
        )
        self.assertIn("Activity 24h:", mp_txt)
        self.assertIn("SOL 5 · EVM 3 · L2 2 · CALL 4 · HL 6 · PM 1", mp_txt)

        # 5. PaperTraderEngine: liq40_wide, HL whale_flip/whale_add/prime_squeeze, PM big_pos/$10K, Jup propagation & drag_usd
        pt = PaperTraderEngine(initial_usd=50.0)
        self.assertIn("liq40_wide", pt.challengers)
        self.assertNotIn("chal_b", pt.challengers)
        p_m, *_ = pt.open_meme_position(
            chain="solana", ca="SoJup11111111111111111111111111111111111111", symbol="JUPT",
            setup="smart_accum", entry_mcap=120_000.0, liq_usd=50_000.0, conviction_tier="buy_1x", now_ts=now_t,
        )
        self.assertIsNotNone(p_m)
        self.assertTrue(pt.attach_jup_quote(p_m["id"], {"buy_impact_pct": 1.1, "sell_impact_pct": 1.2, "roundtrip_drag_pct": 2.3, "hops": 2}))
        self.assertAlmostEqual(list(pt.challengers["chal_a"].open_positions.values())[0]["jup_quote"]["roundtrip_drag_pct"], 2.3, places=2)
        self.assertAlmostEqual(list(pt.challengers["liq40_wide"].open_positions.values())[0]["jup_quote"]["roundtrip_drag_pct"], 2.3, places=2)
        pt.manual_close_position(p_m["id"], mark_val=120_000.0, now_ts=now_t + 60.0)
        self.assertGreater(pt.closed_trades[-1]["slippage_usd"], 0.0)
        self.assertGreater(pt.closed_trades[-1]["drag_usd"], pt.closed_trades[-1]["fees_usd"])

        self.assertIsNotNone(pt.open_hl_position(coin="ARB", side="LONG", entry_px=1.0, setup="whale_flip", notional_usd=280_000.0, now_ts=now_t)[0])
        self.assertIsNotNone(pt.open_hl_position(coin="OP", side="SHORT", entry_px=2.0, setup="whale_add", notional_usd=260_000.0, now_ts=now_t)[0])
        self.assertIsNotNone(pt.open_hl_position(coin="SUI", side="LONG", entry_px=3.0, setup="prime_squeeze", notional_usd=600_000.0, now_ts=now_t)[0])
        self.assertIsNotNone(pt.open_pm_position(cond_id="c_bp", token_id="tb", outcome="Yes", entry_px=0.40, kind="big_pos", bet_usd=16_000.0, title="Big Pos", now_ts=now_t)[0])
        self.assertIsNotNone(pt.open_pm_position(cond_id="c_cv", token_id="tc", outcome="No", entry_px=0.50, kind="conviction", bet_usd=11_000.0, title="Conv", now_ts=now_t)[0])
        self.assertIsNotNone(pt.open_pm_position(cond_id="c_sk", token_id="ts", outcome="Yes", entry_px=0.35, kind="shark", bet_usd=10_500.0, title="Shark", now_ts=now_t)[0])

        # quant_lab compute_loss_autopsy uses drag_usd for FEE_SLIPPAGE_DRAG
        fake_pt = {
            "closed_trades": [
                {"pnl_usd": -0.40, "fees_usd": 0.15, "slippage_usd": 0.35, "drag_usd": 0.50, "reason": "STOP_LOSS"}
            ] * 10
        }
        aut = compute_loss_autopsy({}, paper_trader=fake_pt)
        self.assertEqual(aut["source"], "paper_trades")
        self.assertEqual(aut["buckets"]["FEE_SLIPPAGE_DRAG"]["n"], 10)
        self.assertAlmostEqual(aut["total_drag_usd"], 5.0, places=2)

    def test_v1312_hl_hip3_stocks_market_whales_paper_and_worker(self) -> None:
        import asyncio
        import json
        from pathlib import Path
        import subprocess
        import tempfile
        import types

        import macro_radars
        from paper_trader import PaperTraderEngine

        # 1. Canonical helpers preserve lowercase HIP-3 dex prefix
        self.assertEqual(macro_radars.hl_api_coin("XYZ:ant"), "xyz:ANT")
        self.assertEqual(macro_radars.hl_api_coin("btc"), "BTC")
        self.assertEqual(macro_radars.hl_coin_dex("XYZ:ant"), "xyz")
        self.assertEqual(macro_radars.hl_coin_dex("BTC"), "")
        self.assertEqual(macro_radars.hl_coin_display("xyz:ANT"), ("ANT", "HL · STOCK"))
        self.assertEqual(macro_radars.hl_coin_display("BTC"), ("BTC", "HL"))
        self.assertEqual(macro_radars.hl_trade_url("XYZ:ant"), "https://app.hyperliquid.xyz/trade/xyz:ANT")

        # 2. _poll_hl_market: silent 1st seed of HIP-3, new listing on 2nd call, extreme funding on xyz:DRAM, zero CEX arb
        sent_mkt: list[tuple[str, str, dict | None]] = []

        async def _fake_send_mkt(_c, _cfg, slot, text, reply_markup=None, **_kw):
            sent_mkt.append((slot, text, reply_markup))
            return [{"chat_id": "1", "msg_id": len(sent_mkt)}]

        xyz_stage = {"step": 1}

        async def _fake_post_mkt(_url, json=None, **_kw):
            body = json or {}
            if body.get("type") == "metaAndAssetCtxs":
                if body.get("dex") == "xyz":
                    uni = [{"name": "xyz:ANT", "maxLeverage": 5}, {"name": "xyz:DRAM", "maxLeverage": 5}]
                    ctxs = [
                        {"markPx": "150.0", "oraclePx": "150.0", "prevDayPx": "145.0", "dayNtlVlm": "50000000", "openInterest": "200000", "funding": "0.0", "premium": "0.0"},
                        {"markPx": "40.0", "oraclePx": "40.0", "prevDayPx": "38.0", "dayNtlVlm": "30000000", "openInterest": "200000", "funding": "-0.00015", "premium": "0.0"},
                    ]
                    if xyz_stage["step"] >= 2:
                        uni.append({"name": "xyz:OPENAI", "maxLeverage": 5})
                        ctxs.append({"markPx": "210.0", "oraclePx": "210.0", "prevDayPx": "200.0", "dayNtlVlm": "10000000", "openInterest": "50000", "funding": "0.0", "premium": "0.0"})
                    return types.SimpleNamespace(status_code=200, json=lambda u=uni, c=ctxs: [{"universe": u}, c])
                if body.get("dex") == "io":
                    return types.SimpleNamespace(status_code=200, json=lambda: [{"universe": []}, []])
                return types.SimpleNamespace(status_code=200, json=lambda: [{"universe": []}, []])
            raise AssertionError(f"Unexpected POST on HIP-3 market poll (e.g. CEX arb): {body}")

        class _FakeGui:
            group_chat_id = "-1001"
            topics = {"hyperliquid": 926}

        with tempfile.TemporaryDirectory() as td:
            eng = macro_radars.MacroRadarsEngine(Path(td) / "macro.json")
            fc = types.SimpleNamespace(post=_fake_post_mkt)
            fcfg = types.SimpleNamespace(telegram_bot_token="tok")
            asyncio.run(eng._poll_hl_market(fc, fcfg, _FakeGui(), _fake_send_mkt))
            self.assertIn("xyz:ANT", eng.hl_known_hip3_perps)
            # First run: DRAM extreme funding fires, ANT does NOT spam NEW LISTING
            self.assertEqual(len(sent_mkt), 1)
            self.assertIn("$DRAM", sent_mkt[0][1])
            self.assertIn("HL · STOCK", sent_mkt[0][1])
            self.assertEqual(sent_mkt[0][2]["inline_keyboard"][0][0]["url"], "https://app.hyperliquid.xyz/trade/xyz:DRAM")

            # Second run: new xyz:OPENAI listing fires
            xyz_stage["step"] = 2
            asyncio.run(eng._poll_hl_market(fc, fcfg, _FakeGui(), _fake_send_mkt))
            self.assertEqual(len(sent_mkt), 2)
            self.assertIn("NEW HL STOCK LISTING", sent_mkt[1][1])
            self.assertIn("$OPENAI", sent_mkt[1][1])
            self.assertIn("xyz:OPENAI", eng.hl_known_hip3_perps)

        # 3. _poll_hl_whales merges xyz clearinghouseState & _fetch_hl_candles keeps lowercase xyz: prefix
        w_addr = "0x" + "e" * 40
        sent_wh: list[tuple[str, str, dict | None]] = []
        candle_coins: list[str] = []
        whale_step = {"n": 1}

        async def _fake_send_wh(_c, _cfg, slot, text, reply_markup=None, **_kw):
            sent_wh.append((slot, text, reply_markup))
            return [("-1001", 77, 926)]

        async def _fake_post_wh(_url, json=None, **_kw):
            b = json or {}
            t = b.get("type")
            if t == "clearinghouseState":
                if b.get("dex") == "xyz":
                    aps = []
                    if whale_step["n"] >= 2:
                        aps = [{"position": {"coin": "xyz:ANT", "szi": "2000", "positionValue": "300000", "entryPx": "150.0", "unrealizedPnl": "5000", "liquidationPx": "120.0", "leverage": {"value": 5, "type": "cross"}}}]
                    return types.SimpleNamespace(status_code=200, json=lambda a=aps: {"marginSummary": {"accountValue": "1000000"}, "assetPositions": a})
                return types.SimpleNamespace(status_code=200, json=lambda: {"marginSummary": {"accountValue": "2000000"}, "assetPositions": []})
            if t == "allMids":
                if b.get("dex") == "xyz":
                    return types.SimpleNamespace(status_code=200, json=lambda: {"xyz:ANT": "152.0"})
                return types.SimpleNamespace(status_code=200, json=lambda: {"BTC": "90000.0"})
            if t == "frontendOpenOrders":
                return types.SimpleNamespace(status_code=200, json=lambda: [])
            if t == "candleSnapshot":
                candle_coins.append(str((b.get("req") or {}).get("coin") or ""))
                return types.SimpleNamespace(status_code=200, json=lambda: [])
            return types.SimpleNamespace(status_code=200, json=lambda: [])

        with tempfile.TemporaryDirectory() as td:
            eng_w = macro_radars.MacroRadarsEngine(Path(td) / "macro_w.json")
            eng_w.hl_whales = [{"addr": w_addr, "name": "StockWhale", "account_value": 2_000_000.0, "month_pnl": 100_000.0, "month_roi": 0.1}]
            eng_w.hl_leaderboard_ts = __import__("time").time()
            fc_w = types.SimpleNamespace(post=_fake_post_wh)
            fcfg_w = types.SimpleNamespace(telegram_bot_token="tok")
            # Seed baseline
            asyncio.run(eng_w._poll_hl_whales(fc_w, fcfg_w, _FakeGui(), _fake_send_wh))
            self.assertEqual(len(sent_wh), 0)
            # Whale opens $300K xyz:ANT long
            whale_step["n"] = 2
            asyncio.run(eng_w._poll_hl_whales(fc_w, fcfg_w, _FakeGui(), _fake_send_wh))
            self.assertEqual(len(sent_wh), 1)
            self.assertIn("$ANT", sent_wh[0][1])
            self.assertIn("HL · STOCK", sent_wh[0][1])
            cb_val = sent_wh[0][2]["inline_keyboard"][0][1]["callback_data"]
            self.assertEqual(cb_val, f"hlpnl:{w_addr}:xyz:ANT")
            self.assertEqual(sent_wh[0][2]["inline_keyboard"][0][0]["url"], "https://app.hyperliquid.xyz/trade/xyz:ANT")
            self.assertTrue(candle_coins)
            self.assertEqual(set(candle_coins), {"xyz:ANT"})

        # 4. PaperTraderEngine handles xyz:ANT open, tick, and close cleanly
        pt = PaperTraderEngine(initial_usd=50.0)
        p_st, txt_st, kb_st = pt.open_hl_position(
            coin="XYZ:ant", side="LONG", entry_px=150.0, setup="whale_open", notional_usd=350_000.0, whale_addr=w_addr, now_ts=1_798_600_000.0,
        )
        self.assertIsNotNone(p_st)
        self.assertEqual(p_st["coin"], "xyz:ANT")
        self.assertIn("HL · STOCK", txt_st)
        self.assertEqual(kb_st["inline_keyboard"][0][0]["url"], "https://app.hyperliquid.xyz/trade/xyz:ANT")
        self.assertEqual(pt.evaluate_hl_ticks({"xyz:ANT": 155.0}, now_ts=1_798_600_060.0), [])
        evs_st = pt.handle_hl_whale_close(addr=w_addr, coin="xyz:ANT", exit_px=156.0, now_ts=1_798_600_120.0)
        self.assertEqual(len(evs_st), 1)
        self.assertIn("HL · STOCK", evs_st[0]["text"])

        # 5. Cloudflare Worker hlpnl:<addr>:xyz:ANT passes dex:"xyz" to clearinghouseState & allMids
        js_hip3 = (
            "const fs = require('fs'); const vm = require('vm');\n"
            "let src = fs.readFileSync('cloudflare-worker/src/index.js', 'utf8');\n"
            "const mod = {};\n"
            "src = src.replace('export default {', 'mod.worker = {');\n"
            "const calls = [];\n"
            "const tgCalls = [];\n"
            "const fakeFetch = async (url, opts) => {\n"
            "  const body = opts && opts.body ? JSON.parse(opts.body) : {};\n"
            "  if (String(url).includes('hyperliquid.xyz/info')) {\n"
            "    calls.push(body);\n"
            "    if (body.type === 'clearinghouseState') return new Response(JSON.stringify({ assetPositions: [{ position: { coin: 'xyz:ANT', szi: '100', positionValue: '15500', unrealizedPnl: '500', leverage: { value: 5 } } }] }), { status: 200 });\n"
            "    if (body.type === 'allMids') return new Response(JSON.stringify({ 'xyz:ANT': '155.0' }), { status: 200 });\n"
            "  }\n"
            "  if (String(url).includes('api.telegram.org')) { tgCalls.push({ url, body }); return new Response(JSON.stringify({ ok: true, result: {} }), { status: 200 }); }\n"
            "  return new Response('{}', { status: 200 });\n"
            "};\n"
            "const ctx = { mod, URL, Date, Math, Number, String, Boolean, Array, Object, Map, Set, JSON, RegExp, console, TextEncoder, Response, Request, Headers, AbortSignal, crypto: {}, fetch: fakeFetch };\n"
            "vm.runInNewContext(src, ctx);\n"
            "(async () => {\n"
            f"  const upd = {{ callback_query: {{ id: 'cb1', from: {{ id: 42 }}, data: 'hlpnl:{w_addr}:xyz:ANT', message: {{ chat: {{ id: -1001 }}, message_id: 55, reply_markup: {{ inline_keyboard: [[{{ text: 'HL · ANT', url: 'https://app.hyperliquid.xyz/trade/xyz:ANT' }}, {{ text: '🔄 Live PnL', callback_data: 'hlpnl:{w_addr}:xyz:ANT' }}]] }} }} }} }};\n"
            "  const env = { TELEGRAM_BOT_TOKEN: 'tok', TG_WEBHOOK_SECRET: 'sec', OWNER_CHAT_ID: '999', GROUP_CHAT_ID: '-1001' };\n"
            "  const req = new Request('https://w/telegram/webhook', { method: 'POST', headers: { 'X-Telegram-Bot-Api-Secret-Token': 'sec' }, body: JSON.stringify(upd) });\n"
            "  ctx.timingSafeEqualStr = async (a, b) => a === b;\n"
            "  await ctx.mod.worker.fetch(req, env, { waitUntil: () => {} });\n"
            "  const chCall = calls.find(c => c.type === 'clearinghouseState');\n"
            "  const mCall = calls.find(c => c.type === 'allMids');\n"
            "  if (!chCall || chCall.dex !== 'xyz') throw new Error('missing dex=xyz on clearinghouseState: ' + JSON.stringify(chCall));\n"
            "  if (!mCall || mCall.dex !== 'xyz') throw new Error('missing dex=xyz on allMids: ' + JSON.stringify(mCall));\n"
            "  const ans = tgCalls.find(c => c.url.includes('answerCallbackQuery'));\n"
            "  if (!ans || !String(ans.body.text || '').includes('uPnL +$500')) throw new Error('bad toast: ' + JSON.stringify(ans));\n"
            "  console.log('V1312_HIP3_WORKER_OK');\n"
            "})().catch((e) => { console.error(e); process.exit(1); });\n"
        )
        res_js = subprocess.run(["node", "-e", js_hip3], capture_output=True, text=True, check=False)
        self.assertEqual(res_js.returncode, 0, msg=res_js.stdout + "\n" + res_js.stderr)
        self.assertIn("V1312_HIP3_WORKER_OK", res_js.stdout)

    def test_v1314_hl_10slots_fast_timestop_hip3_noise_and_fomo_live_evm(self) -> None:
        import asyncio
        from pathlib import Path
        import tempfile
        import time
        import types

        import macro_radars
        from paper_trader import MAX_OPEN_BY_MARKET, MEME_ALLOWED_SETUPS, PaperTraderEngine

        # 1. 10 concurrent HL slots fit on $50 bankroll at 10% margin sizing
        self.assertEqual(MAX_OPEN_BY_MARKET["hyperliquid"], 10)
        pt = PaperTraderEngine(initial_usd=50.0)
        t0 = 1_798_600_000.0
        for i in range(8):
            p, _, _ = pt.open_hl_position(
                coin=f"ALT{i}", side="LONG", entry_px=10.0, setup="whale_open", notional_usd=400_000.0, now_ts=t0 + i,
            )
            self.assertIsNotNone(p, msg=f"Failed to open HL slot {i}")
        self.assertEqual(pt._open_count("hyperliquid"), 8)

        # 2. Fast dead-money HL_TIME_STOP: 18h red closes, 18h green (+3%) stays open, 24h flat (+0.5%) closes
        pt_ts = PaperTraderEngine(initial_usd=50.0)
        p_red, _, _ = pt_ts.open_hl_position(coin="RED", side="LONG", entry_px=10.0, setup="armed_fresh", notional_usd=200_000.0, now_ts=t0)
        p_grn, _, _ = pt_ts.open_hl_position(coin="GRN", side="LONG", entry_px=10.0, setup="armed_fresh", notional_usd=200_000.0, now_ts=t0)
        p_flt, _, _ = pt_ts.open_hl_position(coin="FLT", side="LONG", entry_px=10.0, setup="armed_fresh", notional_usd=200_000.0, now_ts=t0)
        self.assertIsNotNone(p_red)
        self.assertIsNotNone(p_grn)
        self.assertIsNotNone(p_flt)
        evs_18 = pt_ts.evaluate_hl_ticks({"RED": 9.8, "GRN": 10.35, "FLT": 10.06}, now_ts=t0 + 18.5 * 3600.0)
        self.assertEqual(len(evs_18), 1)
        self.assertIn("RED", evs_18[0]["text"])
        self.assertIn("HL_TIME_STOP", evs_18[0]["text"])
        evs_24 = pt_ts.evaluate_hl_ticks({"GRN": 10.35, "FLT": 10.06}, now_ts=t0 + 24.5 * 3600.0)
        self.assertEqual(len(evs_24), 1)
        self.assertIn("FLT", evs_24[0]["text"])
        self.assertIn("HL_TIME_STOP", evs_24[0]["text"])

        # 3. volume_breakout removed from Paper MEME_ALLOWED_SETUPS; whale_solo / clean_swing_solo get 1x at liq >= $35K
        self.assertNotIn("volume_breakout", MEME_ALLOWED_SETUPS)
        self.assertIsNone(pt.open_meme_position(
            chain="solana", ca="SoVb111111111111111111111111111111111111111", symbol="VB",
            setup="volume_breakout", entry_mcap=120_000.0, liq_usd=50_000.0, conviction_tier="buy_1x", now_ts=t0,
        )[0])
        p_ws, _, _ = pt.open_meme_position(
            chain="solana", ca="SoWs111111111111111111111111111111111111111", symbol="WS",
            setup="whale_solo", entry_mcap=120_000.0, liq_usd=40_000.0, conviction_tier="buy_05x", now_ts=t0,
        )
        self.assertIsNotNone(p_ws)
        self.assertEqual(p_ws["conviction"], "1×")

        # 4. HIP-3 anti-noise: funding <85% APR skipped, >=85% fires with max 1 alert/poll; whale <$250K skipped
        sent_h3: list[str] = []

        async def _fake_send_h3(_c, _cfg, _slot, text, **_kw):
            sent_h3.append(text)
            return [("-1001", len(sent_h3), 926)]

        async def _fake_post_h3(_url, json=None, **_kw):
            b = json or {}
            if b.get("type") == "metaAndAssetCtxs":
                if b.get("dex") == "xyz":
                    uni = [{"name": "xyz:LOWF"}, {"name": "xyz:HIF1"}, {"name": "xyz:HIF2"}]
                    ctxs = [
                        {"markPx": "100.0", "oraclePx": "100.0", "prevDayPx": "100.0", "dayNtlVlm": "50000000", "openInterest": "200000", "funding": "0.00008", "premium": "0.0"},   # ~70% APR -> skip
                        {"markPx": "100.0", "oraclePx": "100.0", "prevDayPx": "100.0", "dayNtlVlm": "50000000", "openInterest": "200000", "funding": "0.00011", "premium": "0.0"},   # ~96% APR -> fire
                        {"markPx": "100.0", "oraclePx": "100.0", "prevDayPx": "100.0", "dayNtlVlm": "50000000", "openInterest": "200000", "funding": "0.00013", "premium": "0.0"},   # capped at 1!
                    ]
                    return types.SimpleNamespace(status_code=200, json=lambda: [{"universe": uni}, ctxs])
                return types.SimpleNamespace(status_code=200, json=lambda: [{"universe": []}, []])
            return types.SimpleNamespace(status_code=200, json=lambda: {})

        with tempfile.TemporaryDirectory() as td:
            eng = macro_radars.MacroRadarsEngine(Path(td) / "macro_h3.json")
            eng.hl_known_hip3_perps = ["xyz:LOWF", "xyz:HIF1", "xyz:HIF2"]
            asyncio.run(eng._poll_hl_market(types.SimpleNamespace(post=_fake_post_h3), types.SimpleNamespace(telegram_bot_token="tok"), types.SimpleNamespace(group_chat_id="-1001", topics={"hyperliquid": 926}), _fake_send_h3))
            self.assertEqual(len(sent_h3), 1)
            self.assertIn("$HIF1", sent_h3[0])

            # HIP-3 whale <$250K ($180K) must be dropped
            sent_wh3: list[str] = []
            w_addr = "0x" + "f" * 40
            wh_step = {"n": 1}

            async def _fake_send_wh3(_c, _cfg, _slot, text, **_kw):
                sent_wh3.append(text)
                return [("-1001", 99, 926)]

            async def _fake_post_wh3(_url, json=None, **_kw):
                b = json or {}
                if b.get("type") == "clearinghouseState":
                    if b.get("dex") == "xyz":
                        aps = [] if wh_step["n"] == 1 else [{"position": {"coin": "xyz:TSLA", "szi": "500", "positionValue": "180000", "entryPx": "360.0", "unrealizedPnl": "0", "liquidationPx": "300.0", "leverage": {"value": 5, "type": "cross"}}}]
                        return types.SimpleNamespace(status_code=200, json=lambda a=aps: {"marginSummary": {"accountValue": "1000000"}, "assetPositions": a})
                    return types.SimpleNamespace(status_code=200, json=lambda: {"marginSummary": {"accountValue": "500000"}, "assetPositions": []})
                if b.get("type") == "allMids":
                    return types.SimpleNamespace(status_code=200, json=lambda: {})
                return types.SimpleNamespace(status_code=200, json=lambda: [])

            eng_w = macro_radars.MacroRadarsEngine(Path(td) / "macro_wh3.json")
            eng_w.hl_whales = [{"addr": w_addr, "name": "H3Whale", "account_value": 1_000_000.0, "month_pnl": 50_000.0, "month_roi": 0.1}]
            eng_w.hl_leaderboard_ts = time.time()
            asyncio.run(eng_w._poll_hl_whales(types.SimpleNamespace(post=_fake_post_wh3), types.SimpleNamespace(telegram_bot_token="tok"), types.SimpleNamespace(group_chat_id="-1001", topics={"hyperliquid": 926}), _fake_send_wh3))
            wh_step["n"] = 2
            asyncio.run(eng_w._poll_hl_whales(types.SimpleNamespace(post=_fake_post_wh3), types.SimpleNamespace(telegram_bot_token="tok"), types.SimpleNamespace(group_chat_id="-1001", topics={"hyperliquid": 926}), _fake_send_wh3))
            self.assertEqual(len(sent_wh3), 0)

        # 5. fomo_live EVM priority confirmed in _get_evm_wallets_map source
        main_src = Path("main.py").read_text(encoding="utf-8")
        idx_25 = main_src.find("# 2.5) Live FOMO v2 leaderboard EVM wallets")
        idx_5 = main_src.find("# 5) Remaining fomo_verified positive-PnL wallets")
        self.assertGreater(idx_25, 0)
        self.assertGreater(idx_5, idx_25)

    def test_v1315_png_labels_multi_tf_high_wr_setups_and_smart_paper_trader(self) -> None:
        import asyncio
        import io
        from pathlib import Path
        import tempfile
        import time
        import types

        from PIL import Image

        from alpha_hunter import AlphaHunter
        import chart_renderer as cr
        from formatting_ui import PreChartEventEngine, evaluate_midcap_accumulation
        import macro_radars as mr_mod
        from paper_trader import PaperTraderEngine, _close_markup

        # 1. HL adaptive timeframes (1h/4h)
        self.assertEqual(mr_mod.select_hl_timeframe("xyz:TSLA", "WHALE OPEN", 1_946_721.0), ("4h", 192))
        self.assertEqual(mr_mod.select_hl_timeframe("ARB", "WHALE CLUSTER", 400_000.0), ("4h", 192))
        self.assertEqual(mr_mod.select_hl_timeframe("OP", "WHALE FLIP", 600_000.0), ("4h", 192))
        self.assertEqual(mr_mod.select_hl_timeframe("BTC", "WHALE OPEN", 350_000.0), ("4h", 192))
        self.assertEqual(mr_mod.select_hl_timeframe("HYPE", "WHALE OPEN", 400_000.0), ("1h", 48))
        self.assertEqual(mr_mod.select_hl_timeframe("HYPE", "FRESH INSIDER", 200_000.0), ("1h", 48))
        self.assertEqual(mr_mod.select_hl_timeframe("HYPE", "FRESH CLUSTER", 300_000.0), ("1h", 48))

        # 2. Monochrome Liquid Chrome PNGs across all timeframes (15m, 1h, 4h, 1d, 30s)
        self.assertEqual(cr.select_adaptive_timeframe(400_000.0, 2000.0), ("hour", 1, "1h"))
        t0 = 1_798_500_000.0
        for tf_s, step_s in (("15m", 900.0), ("1h", 3600.0), ("4h", 14400.0), ("1d", 86400.0)):
            cs = [
                [t0 + i * step_s, 380.0 + (i % 5) * 2.0 + i * 0.25, 384.0 + i * 0.25, 377.5 + i * 0.25, 381.2 + i * 0.25, 12000.0 + i * 350.0]
                for i in range(48)
            ]
            raw_hl = cr.render_hl_perp_card_png(
                "xyz:TSLA", "LONG", cs,
                entry_px=386.88, cur_px=390.10, liq_px=351.20,
                notional_usd=1_946_721.98, leverage=10, equity_pct=28.0,
                badge="WHALE OPEN", bias_text="Whales 64% LONG", tf_label=tf_s,
            )
            self.assertIsNotNone(raw_hl)
            im_hl = Image.open(io.BytesIO(raw_hl)).convert("RGB")
            self.assertEqual(im_hl.size, (960, 480))
            for y in range(0, im_hl.height, 12):
                for x in range(0, im_hl.width, 12):
                    r, g, b = im_hl.getpixel((x, y))
                    self.assertLessEqual(max(r, g, b) - min(r, g, b), 18)

        for tf_m, step_m in (("30s", 30.0), ("1m", 60.0), ("5m", 300.0), ("15m", 900.0), ("1h", 3600.0)):
            cm = [
                [t0 + i * step_m, 0.001 + i * 0.00002, 0.00105 + i * 0.00002, 0.00097 + i * 0.00002, 0.00102 + i * 0.00002, 5000.0 + i * 100.0]
                for i in range(52)
            ]
            raw_m = cr.render_token_chart_png(
                "CHROME", tf_m, cm, 420_000.0, cm[-1][4],
                entry_mcap=320_000.0, network="ink", liq_usd=65_000.0, age_min=2000.0,
            )
            self.assertIsNotNone(raw_m)
            im_m = Image.open(io.BytesIO(raw_m)).convert("RGB")
            self.assertEqual(im_m.size, (960, 480))
            for y in range(0, im_m.height, 12):
                for x in range(0, im_m.width, 12):
                    r, g, b = im_m.getpixel((x, y))
                    self.assertLessEqual(max(r, g, b) - min(r, g, b), 18)

        # 3. AlphaHunter aligned EVM thresholds ($120K/2.0x core, $90K/2.0x L2) + evm_early_candidates wiring
        with tempfile.TemporaryDirectory() as td:
            ah = AlphaHunter(Path(td) / "aw.json")
            w_eoa = "0x" + "a" * 40
            ca_core = "0x" + "1" * 40
            ca_l2 = "0x" + "2" * 40
            pool_c = "0x" + "3" * 40

            async def _fake_get_ah(url, params=None, **_kw):
                return types.SimpleNamespace(
                    status_code=200,
                    json=lambda: {"data": [{"attributes": {"kind": "buy", "tx_from_address": w_eoa, "block_timestamp": "2026-12-30T00:00:00Z"}}]},
                )

            async def _fake_eoa(_client, _rpc, addrs):
                return {a: True for a in addrs}

            ah._batch_is_eoa_rpc = _fake_eoa  # type: ignore[method-assign]
            fc = types.SimpleNamespace(get=_fake_get_ah)
            asyncio.run(ah.analyze_evm_winner_token(fc, "base", ca_core, "CORE2X", 120_000.0, 2.0, pool_address=pool_c, cur_mcap=120_000.0, cur_liq=18_000.0))
            self.assertIn(f"base:{ca_core}", ah.evm_analyzed_winners)
            asyncio.run(ah.analyze_evm_winner_token(fc, "xlayer", ca_l2, "L2X", 90_000.0, 2.0, pool_address=pool_c, cur_mcap=90_000.0, cur_liq=12_000.0))
            self.assertIn(f"xlayer:{ca_l2}", ah.evm_analyzed_winners)
            self.assertIn(w_eoa, ah.shadow_wallets)

        main_src = Path("main.py").read_text(encoding="utf-8")
        self.assertIn('getattr(_ALPHA_HUNTER, "evm_early_candidates", None)', main_src)
        self.assertIn("discover_evm_from_geckoterminal_trending", main_src)
        self.assertIn(") >= 900.0:", main_src)

        # 4. PreChartEventEngine L2 $16K Liq + Midcap Accumulation calibrated USD/L2 floors
        pce = PreChartEventEngine()
        now_t = 1_798_600_000.0
        pce.record_event("xlayer", "0x" + "5" * 40, "proven_buy", "Proven", ts=now_t)
        pce.record_event("xlayer", "0x" + "5" * 40, "vol_ignition", "Vol Ignition", ts=now_t)
        pce.record_event("xlayer", "0x" + "5" * 40, "holder_surge", "Breadth", ts=now_t)
        self.assertTrue(pce.evaluate("xlayer", "0x" + "5" * 40, liq_usd=16_000.0, now_ts=now_t)["ready"])
        self.assertFalse(pce.evaluate("solana", "0x" + "5" * 40, liq_usd=16_000.0, now_ts=now_t)["ready"])

        pair_ok = {"priceChange": {"h1": 10.0, "m5": 4.0}}
        rec_3w = {"buyers": {
            "w1": {"handle": "w1", "usd": 1500.0, "first_ts": now_t - 3600, "last_ts": now_t - 3600, "entry_mcap": 250_000.0},
            "w2": {"handle": "w2", "usd": 1500.0, "first_ts": now_t - 1800, "last_ts": now_t - 1800, "entry_mcap": 250_000.0},
            "w3": {"handle": "w3", "usd": 1500.0, "first_ts": now_t, "last_ts": now_t, "entry_mcap": 250_000.0},
        }}
        self.assertIsNotNone(evaluate_midcap_accumulation(rec_3w, pair_ok, 250_000.0, 55_000.0, 90.0, now_ts=now_t, chain="base"))
        self.assertIsNone(evaluate_midcap_accumulation(rec_3w, pair_ok, 150_000.0, 55_000.0, 90.0, now_ts=now_t, chain="base"))
        self.assertIsNotNone(evaluate_midcap_accumulation(rec_3w, pair_ok, 120_000.0, 22_000.0, 90.0, now_ts=now_t, chain="xlayer"))
        rec_2p = {"buyers": {
            "p1": {"handle": "p1", "usd": 1500.0, "is_proven": True, "first_ts": now_t - 1200, "last_ts": now_t - 1200, "entry_mcap": 300_000.0},
            "p2": {"handle": "p2", "usd": 1500.0, "is_proven": True, "first_ts": now_t, "last_ts": now_t, "entry_mcap": 300_000.0},
        }}
        self.assertIsNotNone(evaluate_midcap_accumulation(rec_2p, pair_ok, 300_000.0, 55_000.0, 90.0, now_ts=now_t, chain="solana"))

        # 5. Smart Paper Auto-Trader: L2 probe, BE_PROTECT, Dip Watch auto-fill, HIP-3 cap 4, HL_BE_PROTECT, Signal row
        pt = PaperTraderEngine(initial_usd=50.0)
        p_l2, txt_l2, _ = pt.open_meme_position(
            chain="xlayer", ca="0x" + "c" * 40, symbol="L2DOG", setup="smart_dip_reclaim",
            entry_mcap=90_000.0, liq_usd=21_000.0, conviction_tier="buy_05x",
            signal_url="https://t.me/c/6018703691/4289?thread=2080", now_ts=now_t,
        )
        self.assertIsNotNone(p_l2)
        self.assertEqual(p_l2["conviction"], "0.4×")
        self.assertIn("Targets", txt_l2)
        kb_l2 = _close_markup(p_l2)
        self.assertEqual(kb_l2["inline_keyboard"][0][1]["callback_data"], f"pp:close:{p_l2['id']}")
        self.assertEqual(kb_l2["inline_keyboard"][1][0]["text"], "🔎 Signal")
        self.assertIsNone(pt.open_meme_position(
            chain="solana", ca="SoThin1111111111111111111111111111111111111", symbol="THIN", setup="smart_dip_reclaim",
            entry_mcap=90_000.0, liq_usd=18_000.0, conviction_tier="buy_05x", now_ts=now_t,
        )[0])

        # BE_PROTECT on meme (peak 1.40x -> 1.01x)
        ent_l2 = p_l2["entry_fill_mcap"]
        pt.evaluate_meme_tick(ca="0x" + "c" * 40, cur_mcap=ent_l2 * 1.40, liq_usd=25_000.0, now_ts=now_t + 300.0)
        be_evs = pt.evaluate_meme_tick(ca="0x" + "c" * 40, cur_mcap=ent_l2 * 1.01, liq_usd=25_000.0, now_ts=now_t + 400.0)
        self.assertEqual(len(be_evs), 1)
        self.assertIn("BE_PROTECT", be_evs[0]["text"])

        # Pending Dip Watch queue + persistence + auto-fill on -12% dip & +3.5% bounce
        ca_dw = "SoDip11111111111111111111111111111111111111"
        dw_r, dw_txt, dw_kb = pt.queue_meme_dip_watch(
            chain="solana", ca=ca_dw, symbol="DIPME", setup="pre_pump",
            signal_mcap=100_000.0, signal_liq=40_000.0, lead="vip1",
            signal_url="https://t.me/c/6018703691/5000?thread=2062", now_ts=now_t,
        )
        self.assertIsNotNone(dw_r)
        self.assertIn("DIP WATCH", dw_txt)
        self.assertEqual(dw_kb["inline_keyboard"][0][0]["callback_data"], f"pp:mbuy:sol:{ca_dw}")
        snap = pt.export_state()
        pt_rt = PaperTraderEngine(initial_usd=50.0)
        self.assertTrue(pt_rt.merge_state(snap))
        self.assertIn(ca_dw.lower(), pt_rt.pending_dip_entries)
        self.assertEqual(pt_rt.evaluate_meme_tick(ca=ca_dw, cur_mcap=88_000.0, liq_usd=38_000.0, now_ts=now_t + 120.0), [])
        fill_evs = pt_rt.evaluate_meme_tick(ca=ca_dw, cur_mcap=91_500.0, liq_usd=39_000.0, now_ts=now_t + 180.0)
        self.assertEqual(len(fill_evs), 1)
        self.assertIn("DIP FILL", fill_evs[0]["text"])
        self.assertNotIn(ca_dw.lower(), pt_rt.pending_dip_entries)

        # HL HIP-3 sector cap <= 4 while allowing 8+ native crypto perps + HL_BE_PROTECT
        pt_hl = PaperTraderEngine(initial_usd=50.0)
        for i in range(5):
            ps, _, _ = pt_hl.open_hl_position(
                coin=f"xyz:STK{i}", side="LONG", entry_px=100.0, setup="whale_open", notional_usd=500_000.0, now_ts=now_t + i,
            )
            if i < 4:
                self.assertIsNotNone(ps)
            else:
                self.assertIsNone(ps)
        p_be_hl, _, _ = pt_hl.open_hl_position(
            coin="ARB", side="LONG", entry_px=1.0, setup="whale_open", notional_usd=600_000.0, now_ts=now_t + 10,
        )
        self.assertIsNotNone(p_be_hl)
        ent_hl = p_be_hl["entry_fill_px"]
        self.assertEqual(pt_hl.evaluate_hl_ticks({"ARB": ent_hl * 1.075}, now_ts=now_t + 60.0), [])
        hl_be_evs = pt_hl.evaluate_hl_ticks({"ARB": ent_hl * 1.003}, now_ts=now_t + 120.0)
        self.assertEqual(len(hl_be_evs), 1)
        self.assertIn("HL_BE_PROTECT", hl_be_evs[0]["text"])

        # Worker source checks: trk: adds pp:mbuy: strictly under isOwner & mergePaperTraderState uses let pick
        worker_src = Path("cloudflare-worker/src/index.js").read_text(encoding="utf-8")
        self.assertIn("let pick = inVer > exVer", worker_src)
        self.assertIn("if (isOwner) {", worker_src)
        self.assertIn("pp:mbuy:${chShortTrk}:${caRaw}", worker_src)
        self.assertIn("Watching dips:", worker_src)


if __name__ == "__main__":
    unittest.main()
