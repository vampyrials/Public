from __future__ import annotations

import unittest

from tools.polymarket_insiders import (
    CandidateEntry,
    MarketInfo,
    ScanSummary,
    WalletIntel,
    _clean_display_name,
    classify_market_category,
    classify_mm_or_noise,
    compute_stealth_impact,
    detect_niche_snipers,
    detect_same_outcome_clusters,
    detect_stealth_fresh_insiders,
    is_crypto_price_ladder,
    is_sports_market,
    parse_wallet_intel,
    render_obsidian_report,
    select_target_markets,
)


class TestPolymarketInsiders(unittest.TestCase):
    def test_sports_and_crypto_ladder_filters(self) -> None:
        # Sports & entertainment spam -> excluded
        self.assertTrue(is_sports_market({"sportsMarketType": "moneyline", "question": "Lakers vs Celtics"}))
        self.assertTrue(is_sports_market({"slug": "bel1-bru-rch-2026-12-26-bru", "title": "Will Club Brugge win on 2026-12-26?"}))
        self.assertTrue(is_sports_market({"question": "Highest temperature in NYC on Dec 28 above 45 degrees Fahrenheit?"}))
        self.assertTrue(is_sports_market({"question": "Will Elon Musk post 300+ tweets this week?"}))

        # Crypto strike-price ladders -> excluded
        self.assertTrue(is_crypto_price_ladder("Will Bitcoin be above $120,000 on December 31?", "btc-above-on-dec-31"))
        self.assertTrue(is_crypto_price_ladder("Ethereum Up or Down - December 26, 2PM ET", "ethereum-up-or-down"))
        self.assertTrue(is_crypto_price_ladder("Will Solana dip to $110 before January?", "what-price-will-solana"))

        # Real geopolitical, tech, regulatory, and crypto-event markets -> KEPT
        self.assertFalse(is_sports_market({"question": "US strike on Cuba by December 31?", "slug": "us-strike-on-cuba-by-december-31"}))
        self.assertFalse(is_crypto_price_ladder("US strike on Cuba by December 31?", "us-strike-on-cuba-by-december-31"))
        self.assertFalse(is_crypto_price_ladder("Will Satoshi move any Bitcoin in 2026?", "will-satoshi-move-any-bitcoin-in-2026"))
        self.assertFalse(is_crypto_price_ladder("Will Coinbase list Hyperliquid (HYPE) in Q1?", "will-coinbase-list-hype"))
        self.assertFalse(is_crypto_price_ladder("Will SEC approve a Solana spot ETF by March?", "sec-approve-solana-etf"))

    def test_anti_mm_and_anti_noise_filter(self) -> None:
        # 1. SPLIT/MERGE MM
        mm_here = WalletIntel(wallet="0x" + "1" * 40, split_merge_here=1, split_merge_total=1, n_acts=5, n_mkts=1)
        rej, reason = classify_mm_or_noise(mm_here)
        self.assertTrue(rej)
        self.assertEqual(reason, "split_merge_mm")

        mm_other = WalletIntel(wallet="0x" + "2" * 40, split_merge_here=0, split_merge_total=2, n_acts=10, n_mkts=2)
        rej2, reason2 = classify_mm_or_noise(mm_other)
        self.assertTrue(rej2)
        self.assertEqual(reason2, "split_merge_mm")

        # 2. Two-sided hedger (both >= $500 and ratio >= 0.25)
        hedger = WalletIntel(wallet="0x" + "3" * 40, target_side_usd=2000.0, opposite_side_usd=600.0, n_acts=8, n_mkts=1)
        rej3, reason3 = classify_mm_or_noise(hedger)
        self.assertTrue(rej3)
        self.assertEqual(reason3, "two_sided_hedge")

        # Skewed small dust opposite leg should NOT be rejected as hedger
        non_hedger = WalletIntel(wallet="0x" + "4" * 40, target_side_usd=5000.0, opposite_side_usd=300.0, n_acts=6, n_mkts=1)
        self.assertEqual(classify_mm_or_noise(non_hedger), (False, ""))

        # Ratio < 0.25 ($4000 vs $600 -> 0.15) should NOT be rejected as hedger
        skewed = WalletIntel(wallet="0x" + "5" * 40, target_side_usd=4000.0, opposite_side_usd=600.0, n_acts=6, n_mkts=1)
        self.assertEqual(classify_mm_or_noise(skewed), (False, ""))

        # 3. High-churn spray (n_acts >= 50 and n_mkts >= 15 with negative/flat PnL)
        spray_neg = WalletIntel(wallet="0x" + "6" * 40, n_acts=50, n_mkts=15, all_time_pnl=-1400.0)
        self.assertEqual(classify_mm_or_noise(spray_neg), (True, "high_churn_spray"))

        spray_flat = WalletIntel(wallet="0x" + "7" * 40, n_acts=50, n_mkts=18, all_time_pnl=0.0)
        self.assertEqual(classify_mm_or_noise(spray_flat), (True, "high_churn_spray"))

        # Profitable multi-market whale is NOT spray
        pro_whale = WalletIntel(wallet="0x" + "8" * 40, n_acts=50, n_mkts=20, all_time_pnl=42_000.0)
        self.assertEqual(classify_mm_or_noise(pro_whale), (False, ""))

    def test_parse_wallet_intel_extracts_conviction_and_mm_flags(self) -> None:
        now = 1_798_300_000.0
        cid = "0xcond_target"
        w = "0x" + "a" * 40
        act_rows = [
            {"condition_id": cid, "type": "TRADE", "side": "BUY", "outcome": "Yes", "timestamp": now - 1200, "name": "ghost_buyer"},
            {"condition_id": cid, "type": "TRADE", "side": "BUY", "outcome": "Yes", "timestamp": now - 600},
        ]
        pos_rows = [
            {"condition_id": cid, "outcome": "Yes", "outcome_index": 0, "current_value": 8500.0, "avg_price": 0.28, "first_entry_at": now - 1200},
            {"condition_id": "0xother", "outcome": "No", "outcome_index": 1, "current_value": 1500.0, "avg_price": 0.50},
        ]
        intel = parse_wallet_intel(
            wallet=w,
            target_cond_id=cid,
            target_outcome="Yes",
            act_rows=act_rows,
            pos_rows=pos_rows,
            val_data={"value": 10_000.0},
            lb_data={"pnl": 1200.0, "volume": 10_000.0, "rank_pnl": 5000},
            now=now,
        )
        self.assertFalse(intel.is_rejected)
        self.assertEqual(intel.n_acts, 2)
        self.assertEqual(intel.n_mkts, 2)
        self.assertAlmostEqual(intel.conviction_pct, 85.0, places=1)
        self.assertAlmostEqual(intel.wallet_age_sec or 0.0, 1200.0, places=1)
        self.assertEqual(intel.name, "ghost_buyer")

        # Same payload with SPLIT activity -> rejected as split_merge_mm
        act_mm = act_rows + [{"condition_id": cid, "type": "SPLIT", "timestamp": now - 100}]
        intel_mm = parse_wallet_intel(w, cid, "Yes", act_mm, pos_rows, {"value": 10_000.0}, None, now)
        self.assertTrue(intel_mm.is_rejected)
        self.assertEqual(intel_mm.reject_reason, "split_merge_mm")

    def test_detector_a_stealth_fresh_scoring_and_gates(self) -> None:
        w_niche = "0x" + "a" * 40
        w_mega = "0x" + "b" * 40
        w_mm = "0x" + "c" * 40
        w_low_conv = "0x" + "d" * 40
        w_high_odds = "0x" + "e" * 40

        entries = [
            CandidateEntry(wallet=w_niche, condition_id="0xm1", outcome="Yes", bet_usd=6000.0, price=0.22, market_vol_24h=15_000.0, market_question="Niche Reg Approval"),
            CandidateEntry(wallet=w_mega, condition_id="0xm2", outcome="Yes", bet_usd=6000.0, price=0.22, market_vol_24h=2_000_000.0, market_question="Mega Market"),
            CandidateEntry(wallet=w_mm, condition_id="0xm1", outcome="Yes", bet_usd=12_000.0, price=0.22, market_vol_24h=15_000.0, market_question="Niche Reg Approval"),
            CandidateEntry(wallet=w_low_conv, condition_id="0xm1", outcome="Yes", bet_usd=5000.0, price=0.22, market_vol_24h=15_000.0, market_question="Niche Reg Approval"),
            CandidateEntry(wallet=w_high_odds, condition_id="0xm1", outcome="Yes", bet_usd=5000.0, price=0.89, market_vol_24h=15_000.0, market_question="Niche Reg Approval"),
        ]
        intel_map = {
            (w_niche, "0xm1", "Yes"): WalletIntel(wallet=w_niche, n_acts=2, n_mkts=1, conviction_pct=96.0, wallet_age_sec=3600.0),
            (w_mega, "0xm2", "Yes"): WalletIntel(wallet=w_mega, n_acts=2, n_mkts=1, conviction_pct=96.0, wallet_age_sec=3600.0),
            (w_mm, "0xm1", "Yes"): WalletIntel(wallet=w_mm, n_acts=3, n_mkts=1, conviction_pct=95.0, is_rejected=True, reject_reason="split_merge_mm"),
            (w_low_conv, "0xm1", "Yes"): WalletIntel(wallet=w_low_conv, n_acts=3, n_mkts=2, conviction_pct=50.0),
            (w_high_odds, "0xm1", "Yes"): WalletIntel(wallet=w_high_odds, n_acts=2, n_mkts=1, conviction_pct=95.0),
        }

        sigs = detect_stealth_fresh_insiders(entries, intel_map)
        self.assertEqual([s.intel.wallet for s in sigs], [w_niche, w_mega])
        self.assertAlmostEqual(sigs[0].impact_ratio, compute_stealth_impact(6000.0, 15_000.0), places=4)
        self.assertGreater(sigs[0].stealth_score, sigs[1].stealth_score)

    def test_detector_b_same_outcome_cluster_window_coholders_and_exclusions(self) -> None:
        base_ts = 1_798_280_000
        w1, w2, w3, w4, w5, w6 = (f"0x{i}" + "0" * 39 for i in range(1, 7))
        entries = [
            # Tight 40-min trade cluster on (0xc1, Yes)
            CandidateEntry(wallet=w1, condition_id="0xc1", outcome="Yes", bet_usd=2500.0, price=0.31, first_ts=base_ts, source="trade", market_vol_24h=30_000.0, market_question="M&A Deal"),
            CandidateEntry(wallet=w2, condition_id="0xc1", outcome="Yes", bet_usd=3100.0, price=0.34, first_ts=base_ts + 2400, source="trade", market_vol_24h=30_000.0, market_question="M&A Deal"),
            # MM wallet on same outcome MUST be excluded
            CandidateEntry(wallet=w3, condition_id="0xc1", outcome="Yes", bet_usd=8000.0, price=0.32, first_ts=base_ts + 1200, source="trade", market_vol_24h=30_000.0, market_question="M&A Deal"),
            # Wide wallet (> 4 mkts) on same outcome MUST be excluded
            CandidateEntry(wallet=w4, condition_id="0xc1", outcome="Yes", bet_usd=4000.0, price=0.33, first_ts=base_ts + 1500, source="trade", market_vol_24h=30_000.0, market_question="M&A Deal"),
            # Two wallets > 6h apart (10h) on (0xc2, No), NOT co-holders -> MUST NOT cluster
            CandidateEntry(wallet=w1, condition_id="0xc2", outcome="No", bet_usd=2000.0, price=0.40, first_ts=base_ts, source="trade", market_vol_24h=50_000.0, market_question="Too Wide"),
            CandidateEntry(wallet=w2, condition_id="0xc2", outcome="No", bet_usd=2000.0, price=0.41, first_ts=base_ts + 36_000, source="trade", market_vol_24h=50_000.0, market_question="Too Wide"),
            # Two fresh co-holders discovered via v2/holders on (0xc3, Yes)
            CandidateEntry(wallet=w5, condition_id="0xc3", outcome="Yes", holder_usd=4500.0, price=0.18, source="holder", market_vol_24h=20_000.0, market_question="Co-Holder Niche"),
            CandidateEntry(wallet=w6, condition_id="0xc3", outcome="Yes", holder_usd=3500.0, price=0.18, source="holder", market_vol_24h=20_000.0, market_question="Co-Holder Niche"),
        ]
        intel_map = {
            (w1, "0xc1", "Yes"): WalletIntel(wallet=w1, n_acts=2, n_mkts=1, conviction_pct=90.0),
            (w2, "0xc1", "Yes"): WalletIntel(wallet=w2, n_acts=4, n_mkts=2, conviction_pct=80.0),
            (w3, "0xc1", "Yes"): WalletIntel(wallet=w3, n_acts=5, n_mkts=1, is_rejected=True, reject_reason="two_sided_hedge"),
            (w4, "0xc1", "Yes"): WalletIntel(wallet=w4, n_acts=12, n_mkts=8, conviction_pct=40.0),
            (w1, "0xc2", "No"): WalletIntel(wallet=w1, n_acts=2, n_mkts=1, conviction_pct=90.0),
            (w2, "0xc2", "No"): WalletIntel(wallet=w2, n_acts=4, n_mkts=2, conviction_pct=80.0),
            (w5, "0xc3", "Yes"): WalletIntel(wallet=w5, n_acts=3, n_mkts=2, conviction_pct=88.0),
            (w6, "0xc3", "Yes"): WalletIntel(wallet=w6, n_acts=2, n_mkts=1, conviction_pct=92.0),
        }

        clusters = detect_same_outcome_clusters(entries, intel_map)
        by_cid = {c.condition_id: c for c in clusters}
        self.assertIn("0xc1", by_cid)
        self.assertNotIn("0xc2", by_cid)
        self.assertIn("0xc3", by_cid)

        c1 = by_cid["0xc1"]
        self.assertEqual(c1.mode, "trade_window")
        self.assertEqual(c1.wallet_count, 2)
        self.assertAlmostEqual(c1.combined_usd, 5600.0, places=1)
        self.assertAlmostEqual(c1.price_min, 0.31, places=4)
        self.assertAlmostEqual(c1.price_max, 0.34, places=4)
        self.assertEqual(c1.timing_spread_sec, 2400)

        c3 = by_cid["0xc3"]
        self.assertEqual(c3.mode, "co_holders")
        self.assertEqual(c3.wallet_count, 2)
        self.assertAlmostEqual(c3.combined_usd, 8000.0, places=1)

    def test_detector_c_high_calibration_niche_snipers(self) -> None:
        w_pnl = "0x" + "a" * 40
        w_roi = "0x" + "b" * 40
        w_loser = "0x" + "c" * 40
        w_broad = "0x" + "d" * 40
        w_low_conv = "0x" + "e" * 40

        entries = [
            CandidateEntry(wallet=w_pnl, condition_id="0xm1", outcome="Yes", bet_usd=8000.0, price=0.35, market_question="Policy Vote"),
            CandidateEntry(wallet=w_roi, condition_id="0xm1", outcome="Yes", bet_usd=2500.0, price=0.35, market_question="Policy Vote"),
            CandidateEntry(wallet=w_loser, condition_id="0xm1", outcome="Yes", bet_usd=5000.0, price=0.35, market_question="Policy Vote"),
            CandidateEntry(wallet=w_broad, condition_id="0xm1", outcome="Yes", bet_usd=5000.0, price=0.35, market_question="Policy Vote"),
            CandidateEntry(wallet=w_low_conv, condition_id="0xm1", outcome="Yes", bet_usd=5000.0, price=0.35, market_question="Policy Vote"),
        ]
        intel_map = {
            (w_pnl, "0xm1", "Yes"): WalletIntel(wallet=w_pnl, n_acts=20, n_mkts=7, conviction_pct=55.0, all_time_pnl=18_500.0, all_time_vol=220_000.0),
            (w_roi, "0xm1", "Yes"): WalletIntel(wallet=w_roi, n_acts=12, n_mkts=5, conviction_pct=48.0, all_time_pnl=2_400.0, all_time_vol=12_000.0),
            (w_loser, "0xm1", "Yes"): WalletIntel(wallet=w_loser, n_acts=10, n_mkts=5, conviction_pct=60.0, all_time_pnl=-3_000.0, all_time_vol=50_000.0),
            (w_broad, "0xm1", "Yes"): WalletIntel(wallet=w_broad, n_acts=40, n_mkts=16, conviction_pct=60.0, all_time_pnl=25_000.0, all_time_vol=100_000.0),
            (w_low_conv, "0xm1", "Yes"): WalletIntel(wallet=w_low_conv, n_acts=15, n_mkts=6, conviction_pct=25.0, all_time_pnl=25_000.0, all_time_vol=100_000.0),
        }

        snipers = detect_niche_snipers(entries, intel_map)
        wallets = [s.intel.wallet for s in snipers]
        self.assertIn(w_pnl, wallets)
        self.assertIn(w_roi, wallets)
        self.assertNotIn(w_loser, wallets)
        self.assertNotIn(w_broad, wallets)
        self.assertNotIn(w_low_conv, wallets)

    def test_markdown_render_excludes_auto_generated_in_header(self) -> None:
        w = "0x" + "f" * 40
        entry = CandidateEntry(
            wallet=w,
            condition_id="0xm1",
            outcome="Yes",
            bet_usd=7500.0,
            price=0.25,
            market_question="Will SEC approve XYZ ETF?",
            event_slug="will-sec-approve-xyz-etf",
            market_vol_24h=25_000.0,
            category="REG/CORP",
        )
        intel = WalletIntel(
            wallet=w,
            name="quiet_desk",
            n_acts=3,
            n_mkts=1,
            wallet_age_sec=7200.0,
            conviction_pct=95.0,
            all_time_pnl=12_000.0,
            all_time_vol=40_000.0,
            polygon_usdc_e=150.0,
        )
        stealth = detect_stealth_fresh_insiders([entry], {(w, "0xm1", "Yes"): intel})
        snipers = detect_niche_snipers([entry], {(w, "0xm1", "Yes"): intel})
        summary = ScanSummary(
            scanned_at_utc="2026-12-26 14:00 UTC",
            markets_fetched=200,
            excluded_sports=80,
            excluded_ladders=35,
            markets_scanned=40,
            wallets_profiled=45,
            rejected_total=6,
            rejected_by_reason={"split_merge_mm": 2, "two_sided_hedge": 3, "high_churn_spray": 1},
            markets=[MarketInfo("0xm1", "Will SEC approve XYZ ETF?", "xyz", "will-sec-approve-xyz-etf", "REG/CORP", 25_000.0, 12_000.0, "2027-01-15", ["Yes", "No"], [0.25, 0.75])],
            stealth_signals=stealth,
            cluster_signals=[],
            sniper_signals=snipers,
            rejected_samples=[{"wallet": "0x" + "1" * 40, "name": "mm_bot", "reason": "split_merge_mm", "n_acts": 50, "n_mkts": 10, "split_merge_total": 8, "target_side_usd": 2000.0, "opposite_side_usd": 1900.0, "all_time_pnl": 500.0, "market": "Test"}],
        )
        md = render_obsidian_report(summary)
        self.assertNotIn("auto-generated", md[:300].lower())
        self.assertNotIn("auto-generated", md.lower())
        self.assertIn("Polymarket Инсайдеры", md)
        self.assertIn("Detector A", md)
        self.assertIn("Detector B", md)
        self.assertIn("Detector C", md)
        self.assertIn("quiet_desk", md)
        self.assertIn("https://polymarket.com/event/will-sec-approve-xyz-etf", md)

    def test_category_classification_event_cap_and_display_name(self) -> None:
        self.assertEqual(classify_market_category("Variational FDV above $800M one day after launch?", "variational-fdv"), "CRYPTO")
        self.assertEqual(classify_market_category("Will OpenAI have the best AI model?", "best-ai-model"), "TECH/AI")
        self.assertEqual(classify_market_category("US strike on Cuba by December 31?", "us-strike-cuba"), "GEOPOL")
        self.assertEqual(
            _clean_display_name("0xfb40c57e47ac03d69e6bf90b4d7d8eaceec8151a-1794257556832", "0x6cae4cee8c86251e3d3883d3f835ba8897f33aa9"),
            "0x6cae..3aa9",
        )
        self.assertEqual(_clean_display_name("seeps24", "0x6cae4cee8c86251e3d3883d3f835ba8897f33aa9"), "seeps24")

        # Event-slug diversity cap prevents one multi-candidate election from hogging all slots
        now = 1_798_300_000.0
        raw_mkts = [
            {
                "conditionId": f"0xfr{i}",
                "question": f"Will Candidate {i} win the 2027 French presidential election?",
                "slug": f"fr-{i}",
                "events": [{"slug": "french-election-2027"}],
                "volume24hr": 80_000 - i * 1000,
                "liquidityNum": 50_000,
                "outcomes": '["Yes","No"]',
                "outcomePrices": '["0.25","0.75"]',
                "endDate": "2027-05-01T00:00:00Z",
                "active": True,
                "closed": False,
            }
            for i in range(6)
        ] + [
            {
                "conditionId": f"0xtech{i}",
                "question": f"Will OpenAI release GPT-{i + 6}?",
                "slug": f"openai-{i}",
                "events": [{"slug": f"openai-event-{i}"}],
                "volume24hr": 40_000,
                "liquidityNum": 30_000,
                "outcomes": '["Yes","No"]',
                "outcomePrices": '["0.35","0.65"]',
                "endDate": "2027-05-01T00:00:00Z",
                "active": True,
                "closed": False,
            }
            for i in range(3)
        ]
        selected, _, _ = select_target_markets(raw_mkts, now=now, max_markets=5, max_per_event=2)
        fr_count = sum(1 for m in selected if m.event_slug == "french-election-2027")
        self.assertEqual(len(selected), 5)
        self.assertLessEqual(fr_count, 2)


if __name__ == "__main__":
    unittest.main()
