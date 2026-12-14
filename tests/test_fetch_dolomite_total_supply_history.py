import importlib
import unittest
from decimal import Decimal
from unittest import mock

from validate_data import RULES


class DolomiteTotalSupplyHistoryTest(unittest.TestCase):
    def rolling_fixture(self):
        module = self.history_module()
        start = 1_780_000_000 // 86400 * 86400
        previous_rows = [{'date': start + day * 86400, 'totalLiquidityUSD': 100 + day}
                         for day in range(90)]
        previous = {'schemaVersion': 2, 'source': 'defillama_then_dolomite_official_market_metrics',
                    'activeChains': sorted(module.ACTIVE_ASSETS_CHAINS),
                    'officialWindowStart': start, 'totalSupply': previous_rows,
                    'tvl': [dict(row, totalLiquidityUSD=row['totalLiquidityUSD'] / 2) for row in previous_rows]}
        fresh = [dict(row, totalLiquidityUSD=200 + day)
                 for day, row in enumerate(previous_rows[-30:])]
        return module, previous, fresh, start + 89 * 86400 + 3600

    def test_chain_history_keeps_daily_archive_and_excludes_stale_intraday_values(self):
        module = self.history_module()
        day = 86400
        chains = sorted(module.ACTIVE_ASSETS_CHAINS)
        histories = [
            {"chain": name, "currentSupplyUsd": 100, "points": {2*day: 100+i, 3*day: 110+i},
             "borrowPoints": {2*day: 40, 3*day: 42}}
            for i, name in enumerate(chains)
        ]
        current = {"last_updated": "1970-01-04T01:00:00Z", "staleChains": ["Ethereum"],
                   "currentChainTvls": {chain+suffix: value for chain in chains
                                        for suffix, value in (("", 80), ("-borrowed", 50))}}
        history = module.build_chain_history(histories, [2*day, 3*day], current,
            {"ethereum": [[day, 96, 38], [day+3, 99, 39], [2*day, 1, 0]]})
        self.assertEqual(set(history), {chain.lower() for chain in chains})
        self.assertEqual(history["ethereum"][0], [day, 96, 38])
        self.assertEqual(history["ethereum"][-1], [3*day, 112, 42])
        self.assertEqual(history["berachain"][-1], [3*day+3600, 130, 50])
        self.assertEqual(history["arbitrum"][0], [2*day, 100, 40])

    def test_onchain_days_replace_berachain_in_both_history_views(self):
        module = self.history_module()
        stamp = 86400
        histories = [
            {"chain": chain, "currentSupplyUsd": 100, "points": {stamp: 100},
             "borrowPoints": {stamp: 40}}
            for chain in ("Arbitrum", "Ethereum")
        ]
        current = {"last_updated": "1970-01-02T01:00:00Z", "currentChainTvls": {
            "Berachain": 75, "Berachain-borrowed": 15}}
        chain_history = module.build_chain_history(
            histories, [stamp], current, {}, {stamp: (80, 14)},
        )
        self.assertEqual(chain_history["berachain"], [[stamp, 80, 14], [stamp + 3600, 90, 15]])
        supply, tvl = module.combine_chain_history(chain_history, [stamp])
        self.assertEqual(supply, [{"date": stamp, "totalLiquidityUSD": 280}])
        self.assertEqual(tvl, [{"date": stamp, "totalLiquidityUSD": 186}])

    def test_berachain_archive_reuses_only_days_with_onchain_block_proof(self):
        module = self.history_module()
        day = 86400
        previous = {
            "chainHistory": {"berachain": [[day, 50, 20], [2*day, 200, 15]]},
            "berachainOnchainBlocks": {str(day): 100},
        }
        with mock.patch.object(module, "fetch_berachain_day", return_value=(200, 60, 16)) as fetch:
            rows, blocks = module.berachain_daily_history([day, 2*day], previous)
        fetch.assert_called_once_with(2*day)
        self.assertEqual(rows, {day: (50, 20), 2*day: (60, 16)})
        self.assertEqual(blocks, {str(day): 100, str(2*day): 200})

    def test_berachain_usd_uses_oracle_scale_for_different_token_decimals(self):
        module = self.history_module()
        from eth_abi import encode

        def result(types, values):
            return (True, encode(types, values))

        output = [
            result(["uint128", "uint128"], [500_000, 3_000_000]),
            result(["uint256"], [10**30]),
            result(["uint128", "uint128"], [10**18, 2 * 10**18]),
            result(["uint256"], [30 * 10**18]),
        ]
        self.assertEqual(module.bera_liquidity_usd(output, 2), (63, Decimal("30.5")))
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            module.bera_liquidity_usd(output[:-1], 2)
        with self.assertRaisesRegex(ValueError, "unpriced balance"):
            module.bera_liquidity_usd(output[:3] + [result(["uint256"], [0])], 2)
        empty_market = [result(["uint128", "uint128"], [0, 0]), (False, b"")]
        retired_market = [result(["uint128", "uint128"], [0, 4995]), (False, b"")]
        with_retired_market = output + 14 * empty_market + retired_market
        self.assertEqual(module.bera_liquidity_usd(with_retired_market, 17), (63, Decimal("30.5")))
        with self.assertRaisesRegex(ValueError, "unpriced balance"):
            module.bera_liquidity_usd(with_retired_market[:-2] + [
                result(["uint128", "uint128"], [0, 4996]), (False, b""),
            ], 17)

    def test_incomplete_archived_chains_are_rebuilt_in_totals_and_not_refetched(self):
        module = self.history_module()
        day = 86400
        chains = {"ethereum": [[day, 900, 350], [2*day, 0, 0], [3*day, 910, 355]],
                  "arbitrum": [[day, 30, 9], [2*day, 4, 1], [3*day, 30, 9]],
                  "berachain": [[day, 25, 2], [2*day, 24, 2], [3*day, 25, 2]]}
        restored = {"Ethereum": (101, 906, 354), "Arbitrum": (202, 30, 9)}
        with mock.patch.object(module, "fetch_subgraph_day",
                               side_effect=lambda name, stamp: restored[name]) as read:
            blocks = module.verify_chain_days(chains, [], [3*day], {})
            self.assertEqual(read.call_count, 2)
            self.assertEqual(blocks["ethereum"], {str(2*day): 101})
            self.assertEqual(blocks["arbitrum"], {str(2*day): 202})
            previous = {"chainHistory": chains, "subgraphDayBlocks": blocks}
            self.assertEqual(module.verify_chain_days(chains, [], [3*day], previous), blocks)
            self.assertEqual(read.call_count, 2)
        supply, tvl = module.combine_chain_history(chains, [day, 2*day, 3*day])
        self.assertEqual([r["totalLiquidityUSD"] for r in supply], [955, 960, 965])
        self.assertEqual(tvl[1]["totalLiquidityUSD"], 595)

    def test_real_drop_is_preserved_and_cached_even_in_refresh_window(self):
        module = self.history_module()
        day = 86400
        chains = {"ethereum": [[day, 100, 50], [2*day, 9, 2], [2*day+42, 1, 0]]}
        with mock.patch.object(module, "fetch_subgraph_day", return_value=(99, 9, 2)) as read:
            blocks = module.verify_chain_days(chains, [], [day, 2*day], {})
            read.assert_called_once_with("Ethereum", 2*day)
            prev = {"chainHistory": chains, "subgraphDayBlocks": blocks}
            second = {"ethereum": [[day, 100, 50], [2*day, 0, 0]]}
            module.verify_chain_days(second, [], [day, 2*day], prev)
            self.assertEqual(second["ethereum"][-1], [2*day, 9, 2])
            self.assertEqual(read.call_count, 1)

    def test_missing_market_day_is_not_zero_or_a_new_listing(self):
        module = self.history_module()
        day = 86400
        markets = [{"chain": "Ethereum", "points": {day: 10, 3*day: 11}},
                   {"chain": "Ethereum", "points": {3*day: 5}}]
        chains = {"ethereum": [[day, 100, 10], [2*day, 89, 11], [3*day, 100, 10]]}
        with mock.patch.object(module, "fetch_subgraph_day", return_value=(89, 98, 12)) as read:
            module.verify_chain_days(chains, markets, [day, 2*day, 3*day], {})
            read.assert_called_once_with("Ethereum", 2*day)
        self.assertEqual(chains["ethereum"][1], [2*day, 98, 12])
        self.assertEqual(module._parse_metric_rows([
            {"timestamp": day, "supplyLiquidityUSD": None, "borrowLiquidityUSD": "0"},
            {"timestamp": 2*day, "supplyLiquidityUSD": "50", "borrowLiquidityUSD": "invalid"},
        ]), ({}, {}))

    def test_block_snapshot_requires_all_markets_and_correct_block(self):
        module = self.history_module()
        token = {"marketId": "0", "supplyLiquidityUSD": "10", "borrowLiquidityUSD": "3"}
        other = dict(token, marketId="1")
        payload = {"_meta": {"block": {"number": 123}},
                   "dolomiteMargins": [{"numberOfMarkets": 2}], "tokens": [token, other]}
        self.assertEqual(module.subgraph_day_totals(payload, 123), (20, 6))
        for tokens in ([token], [token, token], [token, dict(other, supplyLiquidityUSD=None)]):
            with self.assertRaises(ValueError):
                module.subgraph_day_totals(dict(payload, tokens=tokens), 123)
        with self.assertRaises(ValueError):
            module.subgraph_day_totals(payload, 122)

    def test_unavailable_block_never_confirms_an_incomplete_chain(self):
        module = self.history_module()
        chains = {"ethereum": [[86400, 700, 150], [172800, 0, 0]]}
        with mock.patch.object(module, "fetch_subgraph_day", side_effect=ValueError("Incomplete")):
            with self.assertRaisesRegex(ValueError, "Incomplete"):
                module.verify_chain_days(chains, [], [86400, 172800], {})

    def test_daily_cutoff_selects_last_block_with_repeated_timestamp(self):
        module = self.history_module()
        rpc = mock.Mock()
        def header(method, args):
            height = 100000 if args[0] == "latest" else int(args[0], 16)
            return {"number": hex(height), "timestamp": hex(height // 4)}
        rpc.call.side_effect = header
        self.assertEqual(module._day_block(rpc, 10000), 40003)
        self.assertLess(rpc.call.call_count, 30)

    def test_rolling_30_days_preserve_verified_official_archive(self):
        module, previous, fresh, now = self.rolling_fixture()
        rows = module.preserve_official_history(fresh, previous, 'totalSupply', now)
        self.assertEqual(rows, previous['totalSupply'][:-30] + fresh)
        self.assertEqual(len(rows), 90)

    def test_rolling_net_tvl_preserves_its_own_values(self):
        module, previous, fresh, now = self.rolling_fixture()
        rows = module.preserve_official_history(fresh, previous, 'tvl', now)
        self.assertEqual(rows, previous['tvl'][:-30] + fresh)

    def test_short_window_without_verified_archive_fails(self):
        module, _, fresh, now = self.rolling_fixture()
        for previous in ({}, {'source': 'unknown'}, {'schemaVersion': 1}):
            with self.subTest(previous=previous), self.assertRaises(ValueError):
                module.preserve_official_history(fresh, previous, 'totalSupply', now)

    def test_incompatible_network_scope_cannot_fill_short_window(self):
        module, previous, fresh, now = self.rolling_fixture()
        previous['activeChains'] = ['Ethereum']
        with self.assertRaises(ValueError):
            module.preserve_official_history(fresh, previous, 'totalSupply', now)

    def test_archive_cannot_hide_stale_or_incomplete_refresh(self):
        module, previous, fresh, now = self.rolling_fixture()
        for rows, target in ((fresh[:29], now), (fresh, now + 3 * 86400),
                             (fresh[:-2] + fresh[-1:], now), (fresh, now - 86400)):
            with self.subTest(rows=len(rows), target=target), self.assertRaises(ValueError):
                module.preserve_official_history(rows, previous, 'totalSupply', target)

    def test_archive_gap_is_not_filled_with_defillama(self):
        module, previous, fresh, now = self.rolling_fixture()
        previous['totalSupply'] = previous['totalSupply'][:59]
        with self.assertRaises(ValueError):
            module.preserve_official_history(fresh, previous, 'totalSupply', now)

    def test_old_intraday_snapshot_is_not_retained_as_official_daily_history(self):
        module, previous, fresh, now = self.rolling_fixture()
        previous['totalSupply'].insert(1, {'date': previous['officialWindowStart'] + 3600,
                                         'totalLiquidityUSD': 999})
        rows = module.preserve_official_history(fresh, previous, 'totalSupply', now)
        self.assertEqual(len(rows), 90)
        self.assertNotIn(999, [row['totalLiquidityUSD'] for row in rows])

    def test_full_fresh_window_can_bootstrap_without_archive(self):
        module, previous, _, now = self.rolling_fixture()
        self.assertEqual(module.preserve_official_history(previous['totalSupply'], {}, 'totalSupply', now),
                         previous['totalSupply'])

    def history_module(self):
        try:
            return importlib.import_module("fetch_dolomite_total_supply_history")
        except ModuleNotFoundError:
            self.fail("fetch_dolomite_total_supply_history.py is missing")

    def test_aggregates_complete_official_market_history(self):
        module = self.history_module()
        aggregate = module.aggregate_market_histories(
            [
                {
                    "marketKey": "ethereum:usdc",
                    "currentSupplyUsd": 100,
                    "points": {
                        10: 80,
                        20: 90,
                    },
                },
                {
                    "marketKey": "arbitrum:weth",
                    "currentSupplyUsd": 50,
                    "points": {
                        10: 40,
                        20: 50,
                    },
                },
                {
                    "marketKey": "ethereum:inactive",
                    "currentSupplyUsd": 0,
                    "points": {
                        10: 5,
                    },
                },
            ]
        )

        self.assertEqual(
            aggregate,
            [
                {"date": 10, "totalLiquidityUSD": 125},
                {"date": 20, "totalLiquidityUSD": 140},
            ],
        )

    def test_short_new_market_does_not_collapse_established_history(self):
        module = self.history_module()
        aggregate = module.aggregate_market_histories(
            [
                {
                    "marketKey": "arbitrum:weth",
                    "currentSupplyUsd": 100,
                    "points": {
                        10: 80,
                        20: 90,
                        30: 100,
                    },
                },
                {
                    "marketKey": "arbitrum:new-market",
                    "currentSupplyUsd": 10,
                    "points": {
                        30: 10,
                    },
                },
            ]
        )

        self.assertEqual(
            aggregate,
            [
                {"date": 10, "totalLiquidityUSD": 80},
                {"date": 20, "totalLiquidityUSD": 90},
                {"date": 30, "totalLiquidityUSD": 110},
            ],
        )

    def test_merges_official_window_and_anchors_latest_to_current_supply(self):
        module = self.history_module()
        merged = module.merge_total_supply_histories(
            [
                {"date": 1, "totalLiquidityUSD": 100},
                {"date": 5, "totalLiquidityUSD": 120},
                {"date": 10, "totalLiquidityUSD": 140},
            ],
            [
                {"date": 10, "totalLiquidityUSD": 200},
                {"date": 20, "totalLiquidityUSD": 220},
            ],
            current_timestamp=25,
            current_supply=215,
        )

        self.assertEqual(
            merged,
            [
                {"date": 1, "totalLiquidityUSD": 100},
                {"date": 5, "totalLiquidityUSD": 120},
                {"date": 10, "totalLiquidityUSD": 200},
                {"date": 20, "totalLiquidityUSD": 220},
                {"date": 25, "totalLiquidityUSD": 215},
            ],
        )

    def test_aggregates_net_tvl_as_supply_minus_borrowed(self):
        module = self.history_module()

        self.assertTrue(
            hasattr(module, "aggregate_net_tvl_histories"),
            "official Net TVL history aggregator is missing",
        )
        aggregate = module.aggregate_net_tvl_histories(
            [
                {
                    "marketKey": "ethereum:usdc",
                    "currentSupplyUsd": 100,
                    "points": {10: 80, 20: 90},
                    "borrowPoints": {10: 20, 20: 25},
                },
                {
                    "marketKey": "arbitrum:weth",
                    "currentSupplyUsd": 50,
                    "points": {10: 40, 20: 50},
                    "borrowPoints": {10: 10, 20: 15},
                },
                {
                    "marketKey": "ethereum:inactive",
                    "currentSupplyUsd": 0,
                    "points": {10: 5},
                    "borrowPoints": {10: 1},
                },
            ]
        )

        self.assertEqual(
            aggregate,
            [
                {"date": 10, "totalLiquidityUSD": 94},
                {"date": 20, "totalLiquidityUSD": 100},
            ],
        )

    def test_net_tvl_allows_negative_market_component_when_protocol_total_is_positive(self):
        module = self.history_module()

        try:
            aggregate = module.aggregate_net_tvl_histories(
                [
                    {
                        "marketKey": "berachain:virtual-liquidity",
                        "currentSupplyUsd": 10,
                        "points": {10: 10},
                        "borrowPoints": {10: 20},
                    },
                    {
                        "marketKey": "ethereum:collateral",
                        "currentSupplyUsd": 50,
                        "points": {10: 50},
                        "borrowPoints": {10: 0},
                    },
                ]
            )
        except ValueError as exc:
            self.fail(f"protocol-level Net TVL should remain valid: {exc}")

        self.assertEqual(
            aggregate,
            [{"date": 10, "totalLiquidityUSD": 40}],
        )

    def test_excludes_active_market_with_stale_metrics_from_recent_window(self):
        module = self.history_module()
        try:
            aggregate = module.aggregate_market_histories(
                [
                    {
                        "marketKey": "ethereum:fresh",
                        "currentSupplyUsd": 100,
                        "points": {
                            1_000_000: 80,
                            1_086_400: 90,
                        },
                    },
                    {
                        "marketKey": "xlayer:stale",
                        "currentSupplyUsd": 50,
                        "points": {
                            1_000: 50,
                            87_400: 50,
                        },
                    },
                ]
            )
        except ValueError as exc:
            self.fail(f"stale market should not erase recent coverage: {exc}")

        self.assertEqual(
            aggregate,
            [
                {"date": 1_000_000, "totalLiquidityUSD": 80},
                {"date": 1_086_400, "totalLiquidityUSD": 90},
            ],
        )

    def test_transient_failure_for_immaterial_market_is_marked_stale(self):
        module = self.history_module()
        markets = [
            {
                "marketKey": "mantle:major",
                "currentSupplyUsd": Decimal("814000000"),
            },
            {
                "marketKey": "mantle:tiny",
                "currentSupplyUsd": Decimal("12"),
            },
        ]

        def fake_fetch(market):
            if market["marketKey"] == "mantle:tiny":
                raise RuntimeError("HTTP 500")
            return {
                **market,
                "points": {1_000_000: Decimal("800000000")},
                "borrowPoints": {1_000_000: Decimal("300000000")},
            }

        with mock.patch.object(module, "_fetch_metric_series", side_effect=fake_fetch):
            histories = module._fetch_all_market_histories(markets)

        recent, stale = module.split_recent_market_histories(histories)
        stale_supply = module.validate_official_snapshot_coverage(
            Decimal("814000012"),
            Decimal("514000000"),
            stale,
        )

        self.assertEqual(["mantle:major"], [market["marketKey"] for market in recent])
        self.assertEqual(["mantle:tiny"], [market["marketKey"] for market in stale])
        self.assertEqual("HTTP 500", stale[0]["fetchError"])
        self.assertEqual(Decimal("12"), stale_supply)

    def test_material_missing_market_share_still_fails(self):
        module = self.history_module()

        with self.assertRaisesRegex(ValueError, "stale market coverage"):
            module.validate_official_snapshot_coverage(
                Decimal("814000000"),
                Decimal("514000000"),
                [{"marketKey": "mantle:material", "currentSupplyUsd": Decimal("1000000")}],
            )

    def test_material_stale_market_is_refetched_before_validation(self):
        module = self.history_module()
        histories = [
            {
                "marketKey": "ethereum:fresh",
                "currentSupplyUsd": Decimal("800000000"),
                "points": {1_000_000: Decimal("790000000")},
                "borrowPoints": {1_000_000: Decimal("280000000")},
            },
            {
                "marketKey": "xlayer:material",
                "currentSupplyUsd": Decimal("12000000"),
                "points": {1_000: Decimal("11000000")},
                "borrowPoints": {1_000: Decimal("1000000")},
            },
        ]
        refreshed_market = {
            **histories[1],
            "points": {1_000_000: Decimal("12000000")},
            "borrowPoints": {1_000_000: Decimal("1000000")},
        }

        with mock.patch.object(module, "_fetch_metric_series", return_value=refreshed_market) as fetch:
            refreshed = module.retry_stale_market_histories(histories)

        fetch.assert_called_once_with(histories[1], revalidate=True)
        recent, stale = module.split_recent_market_histories(refreshed)
        self.assertEqual([], stale)
        self.assertEqual(
            {"ethereum:fresh", "xlayer:material"},
            {row["marketKey"] for row in recent},
        )

    def test_material_coverage_retries_after_delay_and_never_relaxes_the_limit(self):
        module = self.history_module()
        newest = 10 * 86400
        markets = [{"marketKey": "A", "currentSupplyUsd": 999, "points": {newest: 999}},
                   {"marketKey": "B", "currentSupplyUsd": 100, "points": {1: 100}}]
        fresh = dict(markets[1], points={newest: 100})
        with mock.patch.object(module.time, "sleep") as pause, mock.patch.object(module, "_fetch_metric_series", side_effect=[markets[1], fresh]) as fetch:
            result = module.refresh_market_coverage(markets, Decimal(1099))
        pause.assert_called_once()
        self.assertEqual(fetch.call_args_list, [mock.call(markets[1], revalidate=True)] * 2)
        self.assertEqual(result, [markets[0], fresh])

    def test_failed_stale_market_retry_keeps_strict_failure(self):
        module = self.history_module()
        histories = [
            {
                "marketKey": "ethereum:fresh",
                "currentSupplyUsd": Decimal("800000000"),
                "points": {1_000_000: Decimal("790000000")},
                "borrowPoints": {1_000_000: Decimal("280000000")},
            },
            {
                "marketKey": "xlayer:material",
                "currentSupplyUsd": Decimal("12000000"),
                "points": {},
                "borrowPoints": {},
            },
        ]

        with mock.patch.object(module, "_fetch_metric_series", side_effect=RuntimeError("still stale")):
            refreshed = module.retry_stale_market_histories(histories)

        _, stale = module.split_recent_market_histories(refreshed)
        with self.assertRaisesRegex(ValueError, "stale market coverage"):
            module.validate_official_snapshot_coverage(
                Decimal("812000000"),
                Decimal("519000000"),
                stale,
            )

    def test_validator_requires_official_total_supply_history(self):
        rules = RULES.get("dolomite_total_supply_history.json")

        self.assertIsNotNone(rules)
        self.assertIn("totalSupply", rules["required_keys"])
        self.assertIn("currentSupply", rules["required_keys"])
        self.assertIn("tvl", rules["required_keys"])
        self.assertIn("currentTvl", rules["required_keys"])
        descriptions = [description for description, _ in rules["checks"]]
        self.assertIn(
            "latest Total Supply history must match current supply",
            descriptions,
        )
        self.assertIn(
            "latest Net TVL history must match current Net TVL",
            descriptions,
        )
        self.assertIn(
            "Net TVL history must reconcile with Total Supply history",
            descriptions,
        )


if __name__ == "__main__":
    unittest.main()
