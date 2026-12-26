from __future__ import annotations

import unittest

from tools.insider_forensics import (
    BuyerRecord,
    TokenScanResult,
    WalletProfile,
    classify_wallet_precision,
    detect_insider_clusters,
    find_cross_runner_insiders,
    is_legacy_4x_stamp,
    parse_solana_funding_from_tx,
    render_obsidian_report,
)


class TestInsiderForensics(unittest.TestCase):
    def test_legacy_4x_stamp_detection(self) -> None:
        self.assertTrue(is_legacy_4x_stamp({"symbol": "SANT", "mult": 4.0, "entry_mc": 50000}))
        self.assertTrue(is_legacy_4x_stamp({"symbol": "SI", "mult": 4.0}))
        self.assertFalse(is_legacy_4x_stamp({"symbol": "GOAT", "mult": 6.67, "entry_mc": 39500}))
        self.assertFalse(is_legacy_4x_stamp({"symbol": "TAPP", "mult": 38.0, "entry_mc": 22000}))

    def test_parse_solana_funding_system_transfer_and_fallback(self) -> None:
        target = "TargetWallet111111111111111111111111111111"
        funder = "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9"
        tx = {
            "blockTime": 1766700000,
            "meta": {"err": None, "innerInstructions": []},
            "transaction": {
                "message": {
                    "accountKeys": [funder, target],
                    "instructions": [
                        {
                            "program": "system",
                            "parsed": {
                                "type": "transfer",
                                "info": {"source": funder, "destination": target, "lamports": 2_500_000_000},
                            },
                        }
                    ],
                }
            },
        }
        src, sol, ts = parse_solana_funding_from_tx(tx, target)
        self.assertEqual(src, funder)
        self.assertEqual(sol, 2.5)
        self.assertEqual(ts, 1766700000)

        # Balance-delta fallback when no parsed system instruction exists
        tx_fb = {
            "blockTime": 1766700100,
            "meta": {"err": None, "preBalances": [5_000_000_000, 0], "postBalances": [3_000_000_000, 1_990_000_000]},
            "transaction": {"message": {"accountKeys": [{"pubkey": funder}, {"pubkey": target}], "instructions": []}},
        }
        src2, sol2, ts2 = parse_solana_funding_from_tx(tx_fb, target)
        self.assertEqual(src2, funder)
        self.assertAlmostEqual(sol2 or 0.0, 1.99, places=2)
        self.assertEqual(ts2, 1766700100)

    def test_classify_precision_separates_spray_toxic_legacy_and_diamond(self) -> None:
        # 1. Toxic rugger (even if cadence is low)
        p_low = WalletProfile(wallet="W1", chain="solana", tx_count=40, tx_per_day=3.0, age_days=14.0, open_mints=8)
        v, _, _, _ = classify_wallet_precision(p_low, ledger_stats={"calls": 5, "wins_2x": 1, "alive": 0, "rugs": 3})
        self.assertEqual(v, "TOXIC")

        # 2. Spray bot (high cadence)
        p_bot = WalletProfile(wallet="W2", chain="solana", tx_count=1000, tx_capped=True, tx_per_day=85.0, age_days=11.0, open_mints=45)
        v_bot, _, _, _ = classify_wallet_precision(
            p_bot,
            d1_rec={"runner_wins": [{"symbol": "GOAT", "mult": 6.67, "entry_mc": 39500}, {"symbol": "Freenet", "mult": 12.9, "entry_mc": 24300}]},
        )
        self.assertEqual(v_bot, "SPRAY_BOT")

        # 3. High-precision diamond
        v_dia, _, rwins, leg = classify_wallet_precision(
            p_low,
            d1_rec={"runner_wins": [{"symbol": "GOAT", "mult": 6.67, "entry_mc": 39500}, {"symbol": "Freenet", "mult": 12.9, "entry_mc": 24300}]},
            ledger_stats={"calls": 0, "wins_2x": 0, "alive": 0, "rugs": 0},
        )
        self.assertEqual(v_dia, "HIGH_PRECISION")
        self.assertEqual(len(rwins), 2)
        self.assertEqual(leg, 0)

        # 4. Legacy x4.00 noise
        p_old = WalletProfile(wallet="W4", chain="solana", tx_count=120, tx_per_day=4.0, age_days=30.0, open_mints=20)
        v_leg, _, rwins_l, leg_n = classify_wallet_precision(
            p_old,
            d1_rec={"runner_wins": [{"symbol": "SANT", "mult": 4.0, "entry_mc": 50000}]},
        )
        self.assertEqual(v_leg, "LEGACY_NOISE")
        self.assertEqual(rwins_l, [])
        self.assertEqual(leg_n, 1)

    def test_detect_insider_clusters_private_cex_wave_and_spray_exclusion(self) -> None:
        launch_ts = 1_766_701_000
        cex_a = "5tzFkiKscXHK5ZXCGbXZxdw7gTjjD1mBwuoFbhUvuAi9"
        cex_b = "5VCwKtCXgCJ6kit5FybXjvriW3xELsFDhYrPSqtJNmcD"
        priv_f = "PrivateOperator111111111111111111111111111"

        buyers = [
            # Private cluster pair
            BuyerRecord("P1", "solana", "top_holder", supply_pct=2.1, buy_ts=launch_ts + 20, verdict="WATCH",
                        profile=WalletProfile("P1", "solana", tx_count=12, age_days=2.0, funder=priv_f, funder_kind="private", funder_label="PrivOp", funding_ts=launch_ts - 600, funding_native=5.0)),
            BuyerRecord("P2", "solana", "top_holder", supply_pct=1.8, buy_ts=launch_ts + 25, verdict="WATCH",
                        profile=WalletProfile("P2", "solana", tx_count=10, age_days=2.0, funder=priv_f, funder_kind="private", funder_label="PrivOp", funding_ts=launch_ts - 580, funding_native=5.0)),
            # Same-CEX withdrawal cluster (similar amounts within 120s pre-launch)
            BuyerRecord("C1", "solana", "pool_trade", buy_usd=4200, buy_ts=launch_ts + 60, verdict="WATCH",
                        profile=WalletProfile("C1", "solana", tx_count=6, age_days=1.0, funder=cex_a, funder_kind="cex", funder_label="Binance 2", funding_ts=launch_ts - 200, funding_native=10.0)),
            BuyerRecord("C2", "solana", "pool_trade", buy_usd=4100, buy_ts=launch_ts + 80, verdict="WATCH",
                        profile=WalletProfile("C2", "solana", tx_count=8, age_days=1.0, funder=cex_a, funder_kind="cex", funder_label="Binance 2", funding_ts=launch_ts - 110, funding_native=10.5)),
            # 3rd wallet from different CEX within 600s -> triggers multi-CEX wave too
            BuyerRecord("C3", "solana", "pool_trade", buy_usd=3900, buy_ts=launch_ts + 90, verdict="WATCH",
                        profile=WalletProfile("C3", "solana", tx_count=9, age_days=1.0, funder=cex_b, funder_kind="cex", funder_label="OKX", funding_ts=launch_ts - 90, funding_native=9.8)),
            # Spray bot sharing priv_f MUST be excluded
            BuyerRecord("BOT1", "solana", "pool_trade", buy_usd=500, buy_ts=launch_ts + 5, verdict="SPRAY_BOT",
                        profile=WalletProfile("BOT1", "solana", tx_count=1000, tx_capped=True, tx_per_day=90.0, funder=priv_f, funder_kind="private")),
        ]

        priv_c, cex_c, waves, spray_n = detect_insider_clusters(buyers, launch_ts=launch_ts)
        self.assertEqual(spray_n, 1)
        self.assertEqual(len(priv_c), 1)
        self.assertEqual(priv_c[0]["count"], 2)
        self.assertNotIn("BOT1", priv_c[0]["wallets"])

        self.assertEqual(len(cex_c), 1)
        self.assertEqual(cex_c[0]["funder_label"], "Binance 2")
        self.assertEqual(cex_c[0]["confidence"], "HIGH")
        self.assertEqual(cex_c[0]["phase"], "PRE-LAUNCH")
        self.assertTrue(cex_c[0]["amount_similar"])

        self.assertEqual(len(waves), 1)
        self.assertEqual(waves[0]["distinct_funders"], 2)
        self.assertEqual(waves[0]["count"], 3)

    def test_cross_runner_repeat_and_report_render(self) -> None:
        w_prof = WalletProfile("RepeatInsider111111111111111111111111111", "solana", tx_count=25, tx_per_day=2.5, funder="PrivDonor111", funder_kind="private", funder_label="PrivDonor")
        sc1 = TokenScanResult(chain="solana", ca="CA1", symbol="FLY", buyers=[BuyerRecord(w_prof.wallet, "solana", "top_holder", supply_pct=1.2, profile=w_prof, verdict="WATCH")])
        sc2 = TokenScanResult(chain="solana", ca="CA2", symbol="TAPP", buyers=[BuyerRecord(w_prof.wallet, "solana", "top_holder", supply_pct=0.9, profile=w_prof, verdict="WATCH")])
        rw, rf = find_cross_runner_insiders([sc1, sc2])
        self.assertEqual(len(rw), 1)
        self.assertEqual(rw[0]["count"], 2)
        self.assertEqual(len(rf), 1)
        md = render_obsidian_report([], {"total_in_db": 0, "audited": 0, "counts": {}}, [sc1, sc2], rw, rf, has_helius=False, has_publicnode_token=False)
        self.assertIn("Аудит инсайдеров", md)
        self.assertIn("FLY", md)
        self.assertNotIn("auto-generated", md[:300])

    def test_select_top_runners_balances_evm_and_solana(self) -> None:
        from tools.insider_forensics import select_top_runners_from_ledger

        state = {
            "dedup_state": {
                "learning_ledger": {
                    "k1": {"chain": "solana", "ca": "SOL1", "symbol": "S1", "peak_mcap": 1_500_000, "max_mult": 5.0, "liq_usd": 80_000},
                    "k2": {"chain": "solana", "ca": "SOL2", "symbol": "S2", "peak_mcap": 1_200_000, "max_mult": 8.0, "liq_usd": 60_000},
                    "k3": {"chain": "solana", "ca": "SOL3", "symbol": "S3", "peak_mcap": 900_000, "max_mult": 6.0, "liq_usd": 50_000},
                    "k4": {"chain": "solana", "ca": "SOL4", "symbol": "S4", "peak_mcap": 800_000, "max_mult": 4.0, "liq_usd": 40_000},
                    "k5": {"chain": "ethereum", "ca": "0xETH1", "symbol": "PEPE++", "peak_mcap": 575_000, "max_mult": 7.3, "liq_usd": 50_000},
                    "k6": {"chain": "base", "ca": "0xBASE1", "symbol": "GOOSE", "peak_mcap": 485_000, "max_mult": 4.6, "liq_usd": 45_000},
                    "k7": {"chain": "bsc", "ca": "0xBSC1", "symbol": "HUXIN", "peak_mcap": 253_000, "max_mult": 11.5, "liq_usd": 30_000},
                }
            }
        }
        picked = select_top_runners_from_ledger(state, max_runners=5)
        chains = {c for c, _, _ in picked}
        self.assertEqual(len(picked), 5)
        self.assertTrue({"solana", "ethereum", "base", "bsc"}.issubset(chains))

    def test_parse_solana_early_buyers_from_txs(self) -> None:
        from tools.insider_forensics import parse_solana_early_buyers_from_txs

        mint = "Mint111111111111111111111111111111111111111"
        txs = [
            {
                "blockTime": 1766700010,
                "meta": {
                    "err": None,
                    "preTokenBalances": [
                        {"mint": mint, "owner": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P", "uiTokenAmount": {"uiAmount": 1_000_000.0}},
                    ],
                    "postTokenBalances": [
                        {"mint": mint, "owner": "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P", "uiTokenAmount": {"uiAmount": 900_000.0}},
                        {"mint": mint, "owner": "EarlyBuyerA1111111111111111111111111111111", "uiTokenAmount": {"uiAmount": 100_000.0}},
                    ],
                },
                "transaction": {"signatures": ["sig_early_1"]},
            },
            {
                "blockTime": 1766700020,
                "meta": {"err": {"InstructionError": [0, "Custom"]}, "preTokenBalances": [], "postTokenBalances": [
                    {"mint": mint, "owner": "FailedBuyer111111111111111111111111111111", "uiTokenAmount": {"uiAmount": 50_000.0}},
                ]},
                "transaction": {"signatures": ["sig_fail"]},
            },
        ]
        buyers = parse_solana_early_buyers_from_txs(txs, mint)
        self.assertEqual(len(buyers), 1)
        self.assertEqual(buyers[0]["wallet"], "EarlyBuyerA1111111111111111111111111111111")
        self.assertEqual(buyers[0]["buy_ts"], 1766700010)
        self.assertEqual(buyers[0]["tx_hash"], "sig_early_1")


if __name__ == "__main__":
    unittest.main()
