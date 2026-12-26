from __future__ import annotations

import unittest

from tools.hyperliquid_insiders import (
    ARB_NATIVE_USDC_ADDR,
    ERC20_TRANSFER_TOPIC0,
    HL_BRIDGE2_ADDR,
    HL_BRIDGE2_TOPIC,
    AggregatedDepositor,
    CoinMarketInfo,
    ForwardRoute,
    ScanReport,
    aggregate_deposits,
    classify_hl_wallet,
    decode_usdc_transfer_log,
    detect_coordinated_clusters,
    parse_meta_and_asset_ctxs,
    render_obsidian_report,
)


def _pad_addr(addr: str) -> str:
    return "0x" + ("0" * 24) + addr.lower().replace("0x", "")


def _make_ch_state(
    *,
    account_value: float,
    margin_used: float = 0.0,
    withdrawable: float = 0.0,
    positions: list[dict[str, object]] | None = None,
) -> dict[str, object]:
    pos_entries = []
    total_ntl = 0.0
    for p in positions or []:
        ntl = float(p["positionValue"])
        total_ntl += abs(ntl)
        pos_entries.append({"type": "oneWay", "position": p})
    return {
        "marginSummary": {
            "accountValue": str(account_value),
            "totalMarginUsed": str(margin_used),
            "totalNtlPos": str(total_ntl),
        },
        "withdrawable": str(withdrawable),
        "assetPositions": pos_entries,
    }


def _sample_markets() -> dict[str, CoinMarketInfo]:
    payload = [
        {
            "universe": [
                {"name": "BTC", "maxLeverage": 40},
                {"name": "ETH", "maxLeverage": 25},
                {"name": "HYPE", "maxLeverage": 10},
                {"name": "LIT", "maxLeverage": 5},
            ]
        },
        [
            {"markPx": "50000.0", "oraclePx": "50000.0", "openInterest": "40000.0", "dayNtlVlm": "2000000000", "funding": "0.0000125"},
            {"markPx": "2000.0", "oraclePx": "2000.0", "openInterest": "300000.0", "dayNtlVlm": "900000000", "funding": "0.0000125"},
            {"markPx": "20.0", "oraclePx": "20.0", "openInterest": "500000.0", "dayNtlVlm": "80000000", "funding": "0.00002"},
            {"markPx": "1.0", "oraclePx": "1.0", "openInterest": "4000000.0", "dayNtlVlm": "5000000", "funding": "-0.0001"},
        ],
    ]
    return parse_meta_and_asset_ctxs(payload)


class TestHyperliquidInsiders(unittest.TestCase):
    def test_decode_usdc_transfer_log_and_aggregation(self) -> None:
        sender_a = "0x1111111111111111111111111111111111111111"
        sender_b = "0x2222222222222222222222222222222222222222"
        other_to = "0x9999999999999999999999999999999999999999"

        raw_logs = [
            # $10,000 from sender_a to Bridge2
            {
                "address": ARB_NATIVE_USDC_ADDR,
                "topics": [ERC20_TRANSFER_TOPIC0, _pad_addr(sender_a), HL_BRIDGE2_TOPIC],
                "data": hex(10_000 * 1_000_000),
                "blockNumber": hex(500_000_000),
                "logIndex": "0x1",
                "transactionHash": "0xaaa1",
            },
            # $12,500 from sender_a to Bridge2 (aggregates to $22,500 >= $15,000)
            {
                "address": ARB_NATIVE_USDC_ADDR,
                "topics": [ERC20_TRANSFER_TOPIC0, _pad_addr(sender_a), HL_BRIDGE2_TOPIC],
                "data": hex(12_500 * 1_000_000),
                "blockNumber": hex(500_000_100),
                "logIndex": "0x2",
                "transactionHash": "0xaaa2",
            },
            # $5,000 from sender_b to Bridge2 (below threshold)
            {
                "address": ARB_NATIVE_USDC_ADDR,
                "topics": [ERC20_TRANSFER_TOPIC0, _pad_addr(sender_b), HL_BRIDGE2_TOPIC],
                "data": hex(5_000 * 1_000_000),
                "blockNumber": hex(500_000_200),
                "logIndex": "0x3",
                "transactionHash": "0xbbb1",
            },
            # Wrong recipient (must be ignored)
            {
                "address": ARB_NATIVE_USDC_ADDR,
                "topics": [ERC20_TRANSFER_TOPIC0, _pad_addr(sender_b), _pad_addr(other_to)],
                "data": hex(100_000 * 1_000_000),
                "blockNumber": hex(500_000_201),
                "logIndex": "0x4",
                "transactionHash": "0xbbb2",
            },
            # Removed reorg log (must be ignored)
            {
                "address": ARB_NATIVE_USDC_ADDR,
                "topics": [ERC20_TRANSFER_TOPIC0, _pad_addr(sender_b), HL_BRIDGE2_TOPIC],
                "data": hex(200_000 * 1_000_000),
                "blockNumber": hex(500_000_202),
                "logIndex": "0x5",
                "transactionHash": "0xbbb3",
                "removed": True,
            },
        ]

        decoded = [ev for lg in raw_logs if (ev := decode_usdc_transfer_log(lg)) is not None]
        self.assertEqual(len(decoded), 3)
        self.assertEqual(decoded[0].wallet, sender_a)
        self.assertAlmostEqual(decoded[0].amount_usd, 10_000.0)
        self.assertEqual(decoded[0].block_number, 500_000_000)

        agg = aggregate_deposits(decoded, min_deposit_usd=15_000.0)
        self.assertEqual(len(agg), 1)
        self.assertEqual(agg[0].wallet, sender_a)
        self.assertAlmostEqual(agg[0].total_deposit_usd, 22_500.0)
        self.assertEqual(agg[0].deposit_count, 2)
        self.assertEqual(agg[0].tx_hashes, ["0xaaa1", "0xaaa2"])

    def test_classify_fresh_dormant_armed_and_routine(self) -> None:
        now_ts = 1_798_300_000
        markets = _sample_markets()

        # 1. FRESH_INSIDER: 6h-old account, 18 fills, concentrated 100% LONG HYPE $180K
        dep_fresh = AggregatedDepositor(
            wallet="0xaaaa000000000000000000000000000000000001",
            total_deposit_usd=45_000.0,
            deposit_count=1,
            first_deposit_ts=now_ts - 6 * 3600,
            last_deposit_ts=now_ts - 6 * 3600,
        )
        ch_fresh = _make_ch_state(
            account_value=46_500.0,
            margin_used=18_000.0,
            positions=[
                {
                    "coin": "HYPE",
                    "szi": "9000.0",
                    "positionValue": "180000.0",
                    "entryPx": "19.8",
                    "unrealizedPnl": "1800.0",
                    "marginUsed": "18000.0",
                    "leverage": {"type": "cross", "value": 10},
                    "liquidationPx": "15.2",
                }
            ],
        )
        fills_fresh = [{"coin": "HYPE", "time": (now_ts - 5 * 3600 + i * 10) * 1000} for i in range(18)]
        ledger_fresh = [{"time": (now_ts - 6 * 3600) * 1000, "hash": "0x1", "delta": {"type": "deposit", "usdc": "45000.0"}}]
        r_fresh = classify_hl_wallet(dep_fresh, ch_fresh, fills_fresh, ledger_fresh, markets, now_ts=now_ts)
        self.assertEqual(r_fresh.verdict, "FRESH_INSIDER")
        self.assertEqual(r_fresh.top_coin, "HYPE")
        self.assertEqual(r_fresh.top_direction, "LONG")
        self.assertAlmostEqual(r_fresh.top_coin_notional_pct, 100.0)
        # HYPE OI = 500,000 * $20 = $10,000,000 -> $180K = 1.8%
        self.assertAlmostEqual(r_fresh.top_oi_impact_pct or 0.0, 1.8, places=2)

        # 2. DORMANT_INSIDER: active 45d ago (120 old fills), completely silent 30d, just bridged $60K & opened $240K SHORT LIT
        dep_dorm = AggregatedDepositor(
            wallet="0xaaaa000000000000000000000000000000000002",
            total_deposit_usd=60_000.0,
            deposit_count=1,
            first_deposit_ts=now_ts - 2 * 3600,
            last_deposit_ts=now_ts - 2 * 3600,
        )
        ch_dorm = _make_ch_state(
            account_value=61_000.0,
            margin_used=48_000.0,
            positions=[
                {
                    "coin": "LIT",
                    "szi": "-240000.0",
                    "positionValue": "240000.0",
                    "entryPx": "1.01",
                    "unrealizedPnl": "2400.0",
                    "marginUsed": "48000.0",
                    "leverage": {"type": "isolated", "value": 5},
                    "liquidationPx": "1.20",
                }
            ],
        )
        old_fills = [
            {"coin": ["BTC", "ETH", "SOL", "DOGE"][i % 4], "time": (now_ts - 35 * 86_400 + i * 60) * 1000}
            for i in range(120)
        ]
        new_fills = [{"coin": "LIT", "time": (now_ts - 3600 + i * 5) * 1000} for i in range(12)]
        ledger_dorm = [
            {"time": (now_ts - 45 * 86_400) * 1000, "hash": "0xold", "delta": {"type": "deposit", "usdc": "10000.0"}},
            {"time": (now_ts - 2 * 3600) * 1000, "hash": "0xnew", "delta": {"type": "deposit", "usdc": "60000.0"}},
        ]
        r_dorm = classify_hl_wallet(dep_dorm, ch_dorm, new_fills + old_fills, ledger_dorm, markets, now_ts=now_ts)
        self.assertEqual(r_dorm.verdict, "DORMANT_INSIDER")
        self.assertGreaterEqual(r_dorm.prior_dormancy_days, 30.0)
        self.assertEqual(r_dorm.top_coin, "LIT")
        self.assertEqual(r_dorm.top_direction, "SHORT")
        # LIT OI = $4,000,000 -> $240K = 6.0%
        self.assertAlmostEqual(r_dorm.top_oi_impact_pct or 0.0, 6.0, places=2)

        # 3. ARMED_FRESH: brand-new account bridged $85K 2h ago, sitting on idle USDC ready to fire
        dep_armed = AggregatedDepositor(
            wallet="0xaaaa000000000000000000000000000000000003",
            total_deposit_usd=85_000.0,
            deposit_count=1,
            first_deposit_ts=now_ts - 2 * 3600,
            last_deposit_ts=now_ts - 2 * 3600,
        )
        ch_armed = _make_ch_state(account_value=85_000.0, margin_used=0.0, withdrawable=85_000.0, positions=[])
        ledger_armed = [{"time": (now_ts - 2 * 3600) * 1000, "hash": "0xarm", "delta": {"type": "deposit", "usdc": "85000.0"}}]
        r_armed = classify_hl_wallet(dep_armed, ch_armed, [], ledger_armed, markets, spot_usdc=85_000.0, now_ts=now_ts)
        self.assertEqual(r_armed.verdict, "ARMED_FRESH")
        self.assertAlmostEqual(r_armed.idle_usdc, 85_000.0)

        # 4. ROUTINE_OR_MM: >100 recent fills across 4 coins OR hedged 2-coin 50/50 book
        dep_mm = AggregatedDepositor(
            wallet="0xaaaa000000000000000000000000000000000004",
            total_deposit_usd=120_000.0,
            deposit_count=1,
            first_deposit_ts=now_ts - 3600,
            last_deposit_ts=now_ts - 3600,
        )
        ch_mm = _make_ch_state(
            account_value=150_000.0,
            margin_used=50_000.0,
            positions=[
                {"coin": "BTC", "szi": "2.0", "positionValue": "100000.0", "entryPx": "50000", "unrealizedPnl": "0", "marginUsed": "25000", "leverage": {"type": "cross", "value": 4}},
                {"coin": "ETH", "szi": "-50.0", "positionValue": "100000.0", "entryPx": "2000", "unrealizedPnl": "0", "marginUsed": "25000", "leverage": {"type": "cross", "value": 4}},
            ],
        )
        fills_mm = [
            {"coin": ["BTC", "ETH", "HYPE", "LIT"][i % 4], "time": (now_ts - 86_400 + i * 60) * 1000}
            for i in range(140)
        ]
        ledger_mm = [{"time": (now_ts - 20 * 86_400) * 1000, "hash": "0xmm", "delta": {"type": "deposit", "usdc": "50000.0"}}]
        r_mm = classify_hl_wallet(dep_mm, ch_mm, fills_mm, ledger_mm, markets, now_ts=now_ts)
        self.assertEqual(r_mm.verdict, "ROUTINE_OR_MM")

    def test_coordinated_altcoin_cluster_and_obsidian_render(self) -> None:
        now_ts = 1_798_300_000
        markets = _sample_markets()

        # Two fresh/dormant wallets both SHORT LIT -> CRITICAL altcoin cluster
        w1 = classify_hl_wallet(
            AggregatedDepositor("0x1000000000000000000000000000000000000001", 40_000.0, 1, now_ts - 3600, now_ts - 3600),
            _make_ch_state(
                account_value=40_000.0,
                margin_used=30_000.0,
                positions=[{"coin": "LIT", "szi": "-150000", "positionValue": "150000", "entryPx": "1.0", "unrealizedPnl": "500", "marginUsed": "30000", "leverage": {"type": "cross", "value": 5}}],
            ),
            [{"coin": "LIT", "time": (now_ts - 3000) * 1000}],
            [{"time": (now_ts - 3600) * 1000, "hash": "0x1", "delta": {"type": "deposit", "usdc": "40000"}}],
            markets,
            now_ts=now_ts,
        )
        w2 = classify_hl_wallet(
            AggregatedDepositor("0x1000000000000000000000000000000000000002", 55_000.0, 1, now_ts - 1800, now_ts - 1800),
            _make_ch_state(
                account_value=55_000.0,
                margin_used=40_000.0,
                positions=[{"coin": "LIT", "szi": "-200000", "positionValue": "200000", "entryPx": "1.0", "unrealizedPnl": "-300", "marginUsed": "40000", "leverage": {"type": "cross", "value": 5}}],
            ),
            [{"coin": "LIT", "time": (now_ts - 1200) * 1000}, {"coin": "ETH", "time": (now_ts - 30 * 86_400) * 1000}],
            [
                {"time": (now_ts - 30 * 86_400) * 1000, "hash": "0x2a", "delta": {"type": "deposit", "usdc": "5000"}},
                {"time": (now_ts - 1800) * 1000, "hash": "0x2b", "delta": {"type": "deposit", "usdc": "55000"}},
            ],
            markets,
            now_ts=now_ts,
        )
        # Opposite side (LONG LIT) must NOT join the SHORT LIT cluster
        w3 = classify_hl_wallet(
            AggregatedDepositor("0x1000000000000000000000000000000000000003", 30_000.0, 1, now_ts - 1500, now_ts - 1500),
            _make_ch_state(
                account_value=30_000.0,
                margin_used=15_000.0,
                positions=[{"coin": "LIT", "szi": "60000", "positionValue": "60000", "entryPx": "1.0", "unrealizedPnl": "0", "marginUsed": "15000", "leverage": {"type": "cross", "value": 4}}],
            ),
            [{"coin": "LIT", "time": (now_ts - 1000) * 1000}],
            [{"time": (now_ts - 1500) * 1000, "hash": "0x3", "delta": {"type": "deposit", "usdc": "30000"}}],
            markets,
            now_ts=now_ts,
        )

        clusters = detect_coordinated_clusters([w1, w2, w3], coin_markets=markets)
        self.assertEqual(len(clusters), 1)
        c = clusters[0]
        self.assertEqual(c.coin, "LIT")
        self.assertEqual(c.direction, "SHORT")
        self.assertTrue(c.is_altcoin)
        self.assertEqual(c.wallet_count, 2)
        self.assertAlmostEqual(c.total_notional_usd, 350_000.0)
        # $350,000 / $4,000,000 = 8.75% OI
        self.assertAlmostEqual(c.oi_impact_pct or 0.0, 8.75, places=2)
        self.assertEqual(c.severity, "CRITICAL")

        report = ScanReport(
            scanned_at_ts=now_ts,
            hours=8.0,
            min_deposit_usd=15_000.0,
            rpc_url="https://arb1.arbitrum.io/rpc",
            from_block=536_780_000,
            to_block=536_885_000,
            total_bridge2_logs=210,
            total_bridge2_usd=1_350_000.0,
            unique_bridge2_senders=145,
            qualifying_direct_senders=3,
            relay_unwrapped_count=1,
            forward_unwrapped_count=0,
            profiled_wallets=[w1, w2, w3],
            clusters=clusters,
            forward_routes=[
                ForwardRoute(
                    sender="0xf70da97812cb96acdf810712aa562db8dfa3dbef",
                    destination=w1.wallet,
                    amount_usd=40_000.0,
                    timestamp=now_ts - 3600,
                    kind="bridge_solver",
                )
            ],
        )
        md = render_obsidian_report(report)
        self.assertNotIn("auto-generated", md[:300].lower())
        self.assertIn("Hyperliquid Инсайдеры", md)
        self.assertIn("LIT", md)
        self.assertIn("8.750%", md)
        self.assertIn("FRESH_INSIDER", md)
        self.assertIn("DORMANT_INSIDER", md)
        self.assertIn(HL_BRIDGE2_ADDR[:6], md)


    def test_bridge_solver_detection_and_2coin_concentration_boundary(self) -> None:
        now_ts = 1_798_300_000
        markets = _sample_markets()

        # Bridge solver fanning out 25 sends to 15 unique wallets in the scan window
        solver = "0xf70da97812cb96acdf810712aa562db8dfa3dbef"
        solver_ledger = [
            {
                "time": (now_ts - 1800 + i * 10) * 1000,
                "hash": f"0xs{i}",
                "delta": {
                    "type": "send",
                    "user": solver,
                    "destination": f"0x000000000000000000000000000000000000{(i % 15) + 1:04x}",
                    "token": "USDC",
                    "usdcValue": "2500.0",
                },
            }
            for i in range(25)
        ]
        r_solver = classify_hl_wallet(
            AggregatedDepositor(solver, 600_000.0, 4, now_ts - 3600, now_ts - 600),
            _make_ch_state(account_value=1_000_000.0, positions=[]),
            [],
            solver_ledger,
            markets,
            now_ts=now_ts,
            scan_hours=8.0,
        )
        self.assertEqual(r_solver.verdict, "BRIDGE_SOLVER")

        # 2-coin fresh account with 80/20 split (>=70% concentrated) -> FRESH_INSIDER
        dep_2c = AggregatedDepositor("0x2000000000000000000000000000000000000001", 30_000.0, 1, now_ts - 7200, now_ts - 7200)
        ch_80_20 = _make_ch_state(
            account_value=30_000.0,
            margin_used=12_000.0,
            positions=[
                {"coin": "HYPE", "szi": "4000", "positionValue": "80000", "entryPx": "20", "unrealizedPnl": "0", "marginUsed": "8000", "leverage": {"type": "cross", "value": 10}},
                {"coin": "BTC", "szi": "-0.4", "positionValue": "20000", "entryPx": "50000", "unrealizedPnl": "0", "marginUsed": "4000", "leverage": {"type": "cross", "value": 5}},
            ],
        )
        ledger_2c = [{"time": (now_ts - 7200) * 1000, "hash": "0x2c", "delta": {"type": "deposit", "usdc": "30000"}}]
        r_80_20 = classify_hl_wallet(dep_2c, ch_80_20, [{"coin": "HYPE", "time": (now_ts - 6000) * 1000}], ledger_2c, markets, now_ts=now_ts)
        self.assertEqual(r_80_20.verdict, "FRESH_INSIDER")
        self.assertAlmostEqual(r_80_20.top_coin_notional_pct, 80.0)

        # 2-coin fresh account with 55/45 hedged split (<70%) -> ROUTINE_OR_MM
        ch_55_45 = _make_ch_state(
            account_value=30_000.0,
            margin_used=12_000.0,
            positions=[
                {"coin": "HYPE", "szi": "2750", "positionValue": "55000", "entryPx": "20", "unrealizedPnl": "0", "marginUsed": "6000", "leverage": {"type": "cross", "value": 10}},
                {"coin": "BTC", "szi": "-0.9", "positionValue": "45000", "entryPx": "50000", "unrealizedPnl": "0", "marginUsed": "6000", "leverage": {"type": "cross", "value": 5}},
            ],
        )
        r_55_45 = classify_hl_wallet(dep_2c, ch_55_45, [{"coin": "HYPE", "time": (now_ts - 6000) * 1000}], ledger_2c, markets, now_ts=now_ts)
        self.assertEqual(r_55_45.verdict, "ROUTINE_OR_MM")


if __name__ == "__main__":
    unittest.main()
