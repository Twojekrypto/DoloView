import unittest
import contextlib
import io
import json
import os
import subprocess
import tempfile
from decimal import Decimal
from unittest import mock
from datetime import datetime, timezone
from pathlib import Path

import fetch_dolomite_revenue as revenue_module
from fetch_dolomite_revenue import (
    FEE_REBATE_ROLLING_CLAIMS_ABI,
    apply_borrow_fee_rebates,
    build_output,
    classify_known_rebate_snapshot_reset,
    expected_onchain_audit_target_date,
    fee_rebate_epoch_from_transaction_input,
    fee_rebate_transaction_context_from_input,
    fetch_borrow_fee_rebate_data,
    get_market_token_metadata,
    onchain_audit_assurance,
    normalized_borrow_fee_rebate_metadata,
    preserve_previous_borrow_fee_rebate_data,
    previous_borrow_fee_rebate_market_metadata,
    token_metadata,
)
from hexbytes import HexBytes
from web3 import Web3
from validate_data import (
    RULES,
    ValidationResult,
    _dolomite_revenue_borrow_fee_rebate_max_audits_valid,
    _dolomite_revenue_chain_windows_valid,
    _dolomite_revenue_totals_valid,
    _dolomite_revenue_window_totals_valid,
    validate_file,
)


START_TS = 1_700_000_000
DAY_SECONDS = 86_400
ROOT = Path(__file__).resolve().parents[1]
KNOWN_RESET_TX_HASH = "0x6d85363b5942efbaff9ed80943e4e415edc5e578a3f1e8f1b0c9207c2bec8a7c"


def known_reset_events():
    return [
        {"marketId": 1, "totalRaw": 40, "blockNumber": 24_055_329},
        {"marketId": 2, "totalRaw": 15, "blockNumber": 24_055_329},
    ]


def known_reset_previous_totals():
    return {1: 140, 2: 85}


def metric_payload(total24h, latest_value, step):
    chart_rows = []
    breakdown_rows = []
    for index in range(31):
        timestamp = START_TS + index * DAY_SECONDS
        value = latest_value if index == 30 else (index + 1) * step
        chart_rows.append([timestamp, value])
        breakdown_rows.append([timestamp, {"Ethereum": {"interest": value}}])

    return {
        "total24h": total24h,
        "total48hto24h": step,
        "total7d": step * 7,
        "total30d": step * 30,
        "totalAllTime": step * 300,
        "totalDataChart": chart_rows,
        "totalDataChartBreakdown": breakdown_rows,
    }


def metric_payload_with_berachain(total24h, latest_value, step, latest_berachain_value):
    payload = metric_payload(total24h, latest_value, step)
    for index, row in enumerate(payload["totalDataChart"]):
        value = row[1]
        berachain_value = latest_berachain_value if index == 30 else min(value, latest_berachain_value)
        ethereum_value = max(value - berachain_value, 0)
        payload["totalDataChartBreakdown"][index][1] = {
            "Berachain": {"interest": berachain_value},
            "Ethereum": {"interest": ethereum_value},
        }
    return payload


def borrow_fee_rebate_metadata():
    return {
        "veDoloStartTimestamp": 1779321600,
        "veDoloHoldingFactor": "5.000000000000000000",
        "currentEpochIndex": 6,
        "currentEpochStartTimestamp": 1782345600,
        "onchainFeeRebateEpochIndexMap": {"80094": 4},
        "onchainRollingClaimsEpochIndexMap": {"80094": 4},
        "allChainRebateInfo": {
            "80094": {
                "startEpoch": 1,
                "claimsEnabled": False,
                "rebatePercentage": "0.100000000000000006",
                "marketToRebateInfo": {
                    "0": {"startEpoch": 1, "endEpoch": None},
                    "1": {"startEpoch": 1, "endEpoch": None},
                },
            }
        },
    }


def rebate_allocation_series(day_values):
    rows = []
    for index, (fees_usd, gross_revenue_usd) in enumerate(day_values, start=1):
        supply_side_revenue_usd = max(fees_usd - gross_revenue_usd, 0)
        rows.append({
            "timestamp": index,
            "date": f"day-{index}",
            "feesUSD": fees_usd,
            "revenueUSD": gross_revenue_usd,
            "supplySideRevenueUSD": supply_side_revenue_usd,
            "chains": {
                "Berachain": {
                    "feesUSD": fees_usd,
                    "revenueUSD": gross_revenue_usd,
                    "supplySideRevenueUSD": supply_side_revenue_usd,
                }
            },
        })
    return rows


def rebate_allocation_metadata(rebate_usd, day_count, calculation_mode=None):
    epoch = {
        "periodStartTimestamp": 1,
        "periodEndTimestamp": day_count + 1,
        "rebateUSD": rebate_usd,
    }
    if calculation_mode is not None:
        epoch["calculationMode"] = calculation_mode
    return {"chains": {"Berachain": {"epochRebates": [epoch]}}}


class FetchDolomiteRevenueTest(unittest.TestCase):
    def test_fee_rebate_epoch_uses_handler_expected_epoch_from_calldata(self):
        w3 = Web3()
        contract = w3.eth.contract(abi=[{
            "inputs": [
                {"internalType": "uint256[]", "name": "_marketIds", "type": "uint256[]"},
                {"internalType": "bytes32[]", "name": "_merkleRoots", "type": "bytes32[]"},
                {"internalType": "uint256[]", "name": "_totalAmounts", "type": "uint256[]"},
                {"internalType": "uint256", "name": "_expectedEpoch", "type": "uint256"},
                {"internalType": "bool", "name": "_incrementEpoch", "type": "bool"},
            ],
            "name": "handlerSetMerkleRoots",
            "outputs": [],
            "stateMutability": "nonpayable",
            "type": "function",
        }])
        calldata = contract.encode_abi(
            "handlerSetMerkleRoots",
            args=[
                [0, 1],
                [b"\x11" * 32, b"\x22" * 32],
                [123, 456],
                5,
                True,
            ],
        )

        self.assertEqual(
            fee_rebate_transaction_context_from_input(w3, calldata),
            {"expectedEpoch": 5, "incrementEpoch": True},
        )
        self.assertEqual(fee_rebate_epoch_from_transaction_input(w3, calldata), 5)

    def test_fee_rebate_epoch_decodes_legacy_four_argument_handler(self):
        w3 = Web3()
        legacy_contract = w3.eth.contract(abi=[{
            "inputs": [
                {"internalType": "uint256[]", "name": "_marketIds", "type": "uint256[]"},
                {"internalType": "bytes32[]", "name": "_merkleRoots", "type": "bytes32[]"},
                {"internalType": "uint256[]", "name": "_totalAmounts", "type": "uint256[]"},
                {"internalType": "uint256", "name": "_expectedEpoch", "type": "uint256"},
            ],
            "name": "handlerSetMerkleRoots",
            "outputs": [],
            "stateMutability": "nonpayable",
            "type": "function",
        }])
        calldata = legacy_contract.encode_abi(
            "handlerSetMerkleRoots",
            args=[
                [0, 1],
                [b"\x11" * 32, b"\x22" * 32],
                [123, 456],
                1,
            ],
        )

        self.assertEqual(
            fee_rebate_transaction_context_from_input(w3, calldata),
            {"expectedEpoch": 1, "incrementEpoch": True},
        )
        self.assertEqual(fee_rebate_epoch_from_transaction_input(w3, calldata), 1)

    def test_known_epoch_snapshot_reset_requires_full_audited_transaction(self):
        result = classify_known_rebate_snapshot_reset(
            "80094",
            "0x6d85363b5942efbaff9ed80943e4e415edc5e578a3f1e8f1b0c9207c2bec8a7c",
            {"expectedEpoch": 9, "incrementEpoch": True},
            [
                {"marketId": 1, "totalRaw": 40, "blockNumber": 24055329},
                {"marketId": 2, "totalRaw": 15, "blockNumber": 24055329},
            ],
            {1: 140, 2: 85},
        )

        self.assertEqual(result["calculationMode"], "known_epoch_snapshot_reset")
        self.assertEqual(result["rebateRawByMarket"], {1: 40, 2: 15})
        self.assertEqual(result["resetMarketCount"], 2)
        self.assertEqual(result["aggregateAdjustmentRaw"], -170)
        self.assertIsNotNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH.upper(),
            {"expectedEpoch": 9, "incrementEpoch": True},
            known_reset_events(), known_reset_previous_totals(),
        ))

        context = {"expectedEpoch": 9, "incrementEpoch": True}
        events = known_reset_events()
        previous_totals = known_reset_previous_totals()
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", "0x" + "00" * 32, context, events, previous_totals,
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "1", KNOWN_RESET_TX_HASH, context, events, previous_totals,
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH,
            {"expectedEpoch": 8, "incrementEpoch": True}, events, previous_totals,
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH,
            {"expectedEpoch": 9, "incrementEpoch": False}, events, previous_totals,
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context,
            [dict(events[0], blockNumber=24_055_328), events[1]], previous_totals,
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context, events, {1: 140},
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context, [events[0], events[0]], {1: 140},
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context,
            [dict(events[0], totalRaw=0), events[1]], previous_totals,
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context,
            [events[0], dict(events[1], totalRaw=95)], previous_totals,
        ))

    def test_known_epoch_snapshot_reset_requires_at_least_two_markets(self):
        events = known_reset_events()

        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH,
            {"expectedEpoch": 9, "incrementEpoch": True},
            [events[0]], {1: 140},
        ))

    def test_known_epoch_snapshot_reset_requires_uint256_market_ids(self):
        events = known_reset_events()
        context = {"expectedEpoch": 9, "incrementEpoch": True}

        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context,
            [dict(events[0], marketId=True), events[1]], {1: 140, 2: 85},
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context,
            events, {True: 140, 2: 85},
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context,
            [dict(events[0], marketId="1"), events[1]], {"1": 140, 2: 85},
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context,
            [dict(events[0], marketId=-1), events[1]], {-1: 140, 2: 85},
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context,
            [dict(events[0], marketId=2 ** 256), events[1]], {2 ** 256: 140, 2: 85},
        ))

    def test_known_epoch_snapshot_reset_requires_exact_positive_integer_previous_totals(self):
        events = known_reset_events()
        context = {"expectedEpoch": 9, "incrementEpoch": True}

        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context, events, {1: 140, 2: 85, 3: 10},
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context, events, {1: 0, 2: 85},
        ))
        self.assertIsNone(classify_known_rebate_snapshot_reset(
            "80094", KNOWN_RESET_TX_HASH, context, events, {1: "140", 2: 85},
        ))

    def test_fetch_rebate_data_replaces_same_epoch_snapshot_and_removes_rolled_back_epoch(self):
        actual_w3 = Web3()
        handler = actual_w3.eth.contract(abi=FEE_REBATE_ROLLING_CLAIMS_ABI)
        initial_tx = "0x" + "11" * 32
        normal_epoch10_tx = "0x" + "22" * 32
        unknown_reset_tx = "0x" + "23" * 32

        def transaction_input(epoch, totals, increment_epoch=True):
            return handler.encode_abi(
                "handlerSetMerkleRoots",
                args=[
                    [1, 2],
                    [b"\x11" * 32, b"\x22" * 32],
                    totals,
                    epoch,
                    increment_epoch,
                ],
            )

        transaction_inputs = {
            initial_tx: transaction_input(8, [140, 85]),
            KNOWN_RESET_TX_HASH: transaction_input(9, [40, 15]),
            normal_epoch10_tx: transaction_input(10, [50, 15]),
            unknown_reset_tx: transaction_input(10, [40, 15], increment_epoch=False),
        }

        def rebate_log(tx_hash, block_number, transaction_index, log_index, market_id, total_raw):
            return {
                "transactionHash": HexBytes(tx_hash),
                "blockNumber": block_number,
                "transactionIndex": transaction_index,
                "logIndex": log_index,
                "data": actual_w3.codec.encode(
                    ["uint256", "bytes32", "uint256"],
                    [market_id, b"\x33" * 32, total_raw],
                ),
            }

        logs = [
            rebate_log(initial_tx, 24_055_328, 0, 0, 1, 140),
            rebate_log(initial_tx, 24_055_328, 0, 1, 2, 85),
            rebate_log(KNOWN_RESET_TX_HASH, 24_055_329, 0, 0, 1, 40),
            rebate_log(KNOWN_RESET_TX_HASH, 24_055_329, 0, 1, 2, 15),
            rebate_log(normal_epoch10_tx, 24_055_330, 0, 0, 1, 50),
            rebate_log(normal_epoch10_tx, 24_055_330, 0, 1, 2, 15),
            rebate_log(unknown_reset_tx, 24_055_331, 0, 0, 1, 40),
            rebate_log(unknown_reset_tx, 24_055_331, 0, 1, 2, 15),
        ]
        block_timestamps = {
            24_055_328: 1_784_160_000,
            24_055_329: 1_784_160_012,
            24_055_330: 1_784_160_024,
            24_055_331: 1_784_160_036,
        }
        token_metadata = {
            1: {
                "token": "0x" + "01" * 20,
                "symbol": "TOKEN1",
                "decimals": 1,
            },
            2: {
                "token": "0x" + "02" * 20,
                "symbol": "TOKEN2",
                "decimals": 1,
            },
        }

        fake_w3 = mock.MagicMock()
        fake_w3.codec = actual_w3.codec
        fake_w3.eth.block_number = 24_055_331
        fake_w3.eth.contract.side_effect = actual_w3.eth.contract
        fake_w3.eth.get_transaction_receipt.return_value = {"blockNumber": 22_269_000}
        fake_w3.eth.get_block.side_effect = lambda block_number: {
            "timestamp": block_timestamps[block_number],
        }
        def get_transaction(tx_hash):
            normalized_hash = tx_hash.hex().lower()
            if not normalized_hash.startswith("0x"):
                normalized_hash = "0x" + normalized_hash
            return {"input": transaction_inputs[normalized_hash]}

        fake_w3.eth.get_transaction.side_effect = get_transaction

        with (
            mock.patch("fetch_dolomite_revenue.rpc_client.get_endpoints", return_value=["https://empty.example", "https://rpc.example"]),
            mock.patch("fetch_dolomite_revenue.get_logs_chunked", side_effect=[[], logs]),
            mock.patch(
                "fetch_dolomite_revenue.get_market_token_metadata",
                side_effect=lambda _w3, market_id, _cache, _canonical: token_metadata[market_id],
            ),
            mock.patch(
                "fetch_dolomite_revenue.fetch_historical_prices",
                side_effect=lambda _timestamp, coin_ids: {coin_id: 2 for coin_id in coin_ids},
            ),
            mock.patch("fetch_dolomite_revenue.Web3") as web3_class,
        ):
            web3_class.return_value = fake_w3
            web3_class.HTTPProvider.return_value = object()
            web3_class.keccak.side_effect = Web3.keccak
            web3_class.to_checksum_address.side_effect = Web3.to_checksum_address
            result = fetch_borrow_fee_rebate_data()

        chain = result["chains"]["Berachain"]
        epochs = {row["epoch"]: row for row in chain["epochRebates"]}
        self.assertEqual(epochs[8]["rebateUSD"], 45)
        self.assertIn(9, epochs)
        epoch9 = epochs[9]
        self.assertGreater(epoch9["rebateUSD"], 0)
        self.assertEqual(epoch9["calculationMode"], "known_epoch_snapshot_reset")
        self.assertEqual(epoch9["sourceLabel"], "Published epoch snapshot reset")
        self.assertEqual(epoch9["transactionHash"], KNOWN_RESET_TX_HASH)
        self.assertEqual(epoch9["resetMarketCount"], 2)
        self.assertEqual(epoch9["aggregateAdjustmentRaw"], -170)
        self.assertTrue(all(float(market["amount"]) > 0 for market in epoch9["markets"]))
        self.assertEqual(
            [
                {
                    "calculationMode": market["calculationMode"],
                    "transactionHash": market["transactionHash"],
                    "previousTotalRaw": market["previousTotalRaw"],
                    "publishedTotalRaw": market["publishedTotalRaw"],
                    "amount": market["amount"],
                }
                for market in epoch9["markets"]
            ],
            [
                {
                    "calculationMode": "known_epoch_snapshot_reset",
                    "transactionHash": KNOWN_RESET_TX_HASH,
                    "previousTotalRaw": 140,
                    "publishedTotalRaw": 40,
                    "amount": "4",
                },
                {
                    "calculationMode": "known_epoch_snapshot_reset",
                    "transactionHash": KNOWN_RESET_TX_HASH,
                    "previousTotalRaw": 85,
                    "publishedTotalRaw": 15,
                    "amount": "1.5",
                },
            ],
        )
        self.assertNotIn(10, epochs)
        self.assertEqual(chain["pricedEventCount"], 4)
        self.assertEqual(chain["totalRebateUSD"], 56)
        self.assertEqual(chain["unsupportedCorrections"], [])

    def test_official_epoch_audit_uses_per_market_revenue_factor(self):
        official_epoch = {
            "metadata": {
                "epoch": 1,
                "claimStartTimestamp": 100,
                "claimStartBlockNumber": 10,
                "claimEndTimestamp": 200,
                "claimEndBlockNumber": 20,
                "marketTotalBorrowInterest": {
                    "0": str(10**18),
                    "1": str(2 * 10**18),
                },
                "marketExpectedTotalRevenue": {"0": "100", "1": "100"},
                "marketFoundTotalRevenue": {"0": "90", "1": "96"},
                "marketPrices": {
                    "0": str(2 * 10**18),
                    "1": str(3 * 10**18),
                },
            },
            "users": {},
        }

        audit = revenue_module.official_borrow_fee_rebate_epoch_audit(
            official_epoch,
            Decimal("0.10"),
        )

        self.assertEqual(audit["epoch"], 1)
        self.assertEqual(audit["claimStartTimestamp"], 100)
        self.assertEqual(audit["claimEndTimestamp"], 200)
        self.assertEqual(audit["maxRebateUSD"], 0.78)
        self.assertEqual(audit["maxRebateEligibleMarketIds"], ["0", "1"])
        self.assertEqual(audit["marketRevenueFactors"], {"0": 0.9, "1": 1.0})

        missing_price = json.loads(json.dumps(official_epoch))
        missing_price["metadata"]["marketPrices"].pop("1")
        with self.assertRaisesRegex(ValueError, "missing market 1"):
            revenue_module.official_borrow_fee_rebate_epoch_audit(
                missing_price,
                Decimal("0.10"),
            )

    def test_official_aggregate_caps_published_epochs_and_flags_source_anomaly(self):
        aggregate = {"metadata": {"epoch": 1}, "users": {}}
        official_epoch = {
            "metadata": {
                "epoch": 1,
                "claimStartTimestamp": 100,
                "claimStartBlockNumber": 10,
                "claimEndTimestamp": 200,
                "claimEndBlockNumber": 20,
                "marketTotalBorrowInterest": {"0": str(10**18)},
                "marketExpectedTotalRevenue": {"0": "100"},
                "marketFoundTotalRevenue": {"0": "100"},
                "marketPrices": {"0": str(2 * 10**18)},
            },
            "users": {},
        }
        rebate_data = {
            "status": "ok",
            "chains": {
                "Berachain": {
                    "status": "ok",
                    "latestRebateDate": "1970-01-01",
                    "totalRebateUSD": 2.0,
                    "epochRebates": [
                        {
                            "epoch": 1,
                            "periodStartTimestamp": 1,
                            "periodEndTimestamp": 2,
                            "rebateUSD": 1.0,
                        },
                        {
                            "epoch": 2,
                            "periodStartTimestamp": 2,
                            "periodEndTimestamp": 3,
                            "rebateUSD": 1.0,
                        },
                    ],
                }
            },
        }

        class FakeResponse:
            def __init__(self, payload):
                self.payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        def response_for(url, **_kwargs):
            return FakeResponse(aggregate if "rebate-aggregated-output" in url else official_epoch)

        with (
            mock.patch("fetch_dolomite_revenue.requests.get", side_effect=response_for),
            mock.patch("fetch_dolomite_revenue.rpc_client.get_endpoints", return_value=[]),
        ):
            result = revenue_module.audit_borrow_fee_rebate_max_rebates(
                borrow_fee_rebate_metadata(),
                rebate_data,
            )

        chain = result["chains"]["Berachain"]
        self.assertEqual(chain["authoritativePublishedEpoch"], 1)
        self.assertEqual([row["epoch"] for row in chain["epochRebates"]], [1])
        self.assertEqual(chain["totalRebateUSD"], 1.0)
        epoch = chain["epochRebates"][0]
        self.assertEqual(epoch["claimStartTimestamp"], 100)
        self.assertEqual(epoch["claimEndTimestamp"], 200)
        self.assertEqual(epoch["maxRebateUSD"], 0.2)
        self.assertEqual(epoch["maxRebateMethod"], "official_finalized_borrow_interest_per_market")
        self.assertEqual(epoch["maxRebateAuditStatus"], "source_anomaly")
        self.assertEqual(epoch["maxRebateAuditReason"], "published_rebate_exceeds_official_max")

    def test_official_source_anomaly_is_refetched_until_the_source_reconciles(self):
        row = {
            "rebateUSD": 1,
            "maxRebateUSD": 2,
            "maxRebateMethod": "official_finalized_borrow_interest_per_market",
            "maxRebateSource": "dolomite-liquidity-mining-data",
            "claimStartTimestamp": 100,
            "claimEndTimestamp": 200,
            "maxRebateEligibleMarketIds": ["0"],
            "maxRebateAuditStatus": "verified",
        }
        self.assertTrue(revenue_module.borrow_fee_rebate_epoch_has_current_max_audit(row))
        row["maxRebateAuditStatus"] = "source_anomaly"
        self.assertFalse(revenue_module.borrow_fee_rebate_epoch_has_current_max_audit(row))

    def test_official_catchup_window_is_audited_as_one_contiguous_group(self):
        week = 7 * DAY_SECONDS
        rebate_data = {
            "status": "ok",
            "chains": {
                "Berachain": {
                    "status": "ok",
                    "latestRebateDate": "1970-01-22",
                    "totalRebateUSD": 90.0,
                    "epochRebates": [
                        {
                            "epoch": 5,
                            "periodStartTimestamp": 0,
                            "periodEndTimestamp": week,
                            "rebateUSD": 30.0,
                            "markets": [{"marketId": 0}],
                        },
                        {
                            "epoch": 6,
                            "periodStartTimestamp": week,
                            "periodEndTimestamp": 2 * week,
                            "rebateUSD": 30.0,
                            "markets": [{"marketId": 0}],
                        },
                        {
                            "epoch": 7,
                            "periodStartTimestamp": 2 * week,
                            "periodEndTimestamp": 3 * week,
                            "rebateUSD": 30.0,
                            "markets": [{"marketId": 0}],
                        },
                    ],
                }
            },
        }

        def official_epoch(epoch, claim_start, claim_end, max_rebate):
            return {
                "metadata": {
                    "epoch": epoch,
                    "claimStartTimestamp": claim_start,
                    "claimStartBlockNumber": claim_start,
                    "claimEndTimestamp": claim_end,
                    "claimEndBlockNumber": claim_end,
                    "totalUsers": 1,
                    "marketTotalBorrowInterest": {"0": str(max_rebate * 10 * 10**18)},
                    "marketExpectedTotalRevenue": {"0": "100"},
                    "marketFoundTotalRevenue": {"0": "100"},
                    "marketPrices": {"0": str(10**18)},
                },
                "users": {},
            }

        artifacts = {
            5: official_epoch(5, 3_600, 1_700_000, 100),
            6: official_epoch(6, 1_700_000, 1_710_000, 1),
            7: official_epoch(7, 1_710_000, 3 * week - 3_600, 2),
        }

        class FakeResponse:
            def __init__(self, payload):
                self.payload = payload

            def raise_for_status(self):
                return None

            def json(self):
                return self.payload

        def response_for(url, **_kwargs):
            if "rebate-aggregated-output" in url:
                return FakeResponse({"metadata": {"epoch": 7}, "users": {}})
            epoch = int(url.split("epoch-")[1].split("-")[0])
            return FakeResponse(artifacts[epoch])

        with mock.patch("fetch_dolomite_revenue.requests.get", side_effect=response_for):
            result = revenue_module.audit_borrow_fee_rebate_max_rebates(
                borrow_fee_rebate_metadata(),
                rebate_data,
            )

        chain = result["chains"]["Berachain"]
        self.assertEqual(
            chain.get("maxRebateAuditGroups", []),
            [{
                "id": "epochs-5-7",
                "startEpoch": 5,
                "endEpoch": 7,
                "periodStartTimestamp": 0,
                "periodEndTimestamp": 3 * week,
                "claimStartTimestamp": 3_600,
                "claimEndTimestamp": 3 * week - 3_600,
                "rebateUSD": 90.0,
                "maxRebateUSD": 103.0,
                "auditStatus": "verified",
                "auditReason": "official_catchup_window_grouped",
            }],
        )
        self.assertEqual(
            [row["maxRebateAuditStatus"] for row in chain["epochRebates"]],
            ["verified_grouped", "verified_grouped", "verified_grouped"],
        )
        self.assertEqual(
            [row["maxRebateAuditGroupId"] for row in chain["epochRebates"]],
            ["epochs-5-7", "epochs-5-7", "epochs-5-7"],
        )
        self.assertTrue(_dolomite_revenue_borrow_fee_rebate_max_audits_valid({
            "borrowFeeRebates": result,
        }))
        self.assertEqual(
            revenue_module.reconcile_borrow_fee_rebate_catchup_groups(chain["epochRebates"]),
            chain["maxRebateAuditGroups"],
        )

    def test_token_metadata_retries_and_fails_closed_without_canonical_values(self):
        token = "0x" + "01" * 20
        w3 = mock.MagicMock()
        contract = w3.eth.contract.return_value
        contract.functions.symbol.return_value.call.side_effect = RuntimeError("symbol unavailable")
        contract.functions.decimals.return_value.call.return_value = 6

        with mock.patch("fetch_dolomite_revenue.time.sleep"):
            with self.assertRaises(RuntimeError):
                token_metadata(w3, token)
        self.assertEqual(contract.functions.symbol.return_value.call.call_count, 3)

        contract.functions.symbol.return_value.call.side_effect = None
        contract.functions.symbol.return_value.call.return_value = "USDC.e"
        contract.functions.decimals.return_value.call.side_effect = RuntimeError("decimals unavailable")
        with mock.patch("fetch_dolomite_revenue.time.sleep"):
            with self.assertRaises(RuntimeError):
                token_metadata(w3, token)
        self.assertEqual(contract.functions.decimals.return_value.call.call_count, 3)

    def test_token_metadata_preserves_canonical_prior_values_on_rpc_failure(self):
        token = "0x" + "01" * 20
        canonical = {"token": token, "symbol": "USDC.e", "decimals": 6}
        w3 = mock.MagicMock()
        contract = w3.eth.contract.return_value
        contract.functions.symbol.return_value.call.side_effect = RuntimeError("symbol unavailable")
        contract.functions.decimals.return_value.call.side_effect = RuntimeError("decimals unavailable")

        with mock.patch("fetch_dolomite_revenue.time.sleep"):
            self.assertEqual(token_metadata(w3, token, canonical), ("USDC.e", 6))
        self.assertEqual(contract.functions.symbol.return_value.call.call_count, 3)
        self.assertEqual(contract.functions.decimals.return_value.call.call_count, 3)

    def test_token_metadata_rejects_canonical_address_prefix_on_rpc_failure(self):
        token = "0x" + "01" * 20
        canonical = {"token": token, "symbol": token[:10], "decimals": 6}
        w3 = mock.MagicMock()
        contract = w3.eth.contract.return_value
        contract.functions.symbol.return_value.call.side_effect = RuntimeError("symbol unavailable")
        contract.functions.decimals.return_value.call.return_value = 6

        with mock.patch("fetch_dolomite_revenue.time.sleep"):
            with self.assertRaises(RuntimeError):
                token_metadata(w3, token, canonical)
        self.assertEqual(contract.functions.symbol.return_value.call.call_count, 3)

    def test_market_metadata_uses_only_matching_canonical_prior_token(self):
        token = Web3.to_checksum_address("0x" + "01" * 20)
        w3 = mock.MagicMock()
        w3.eth.contract.return_value.functions.getMarketTokenAddress.return_value.call.return_value = token
        canonical = {1: {"token": token, "symbol": "USDC.e", "decimals": 6}}

        with mock.patch(
            "fetch_dolomite_revenue.token_metadata",
            side_effect=lambda _w3, _token, prior: (prior["symbol"], prior["decimals"]),
        ) as metadata_call:
            result = get_market_token_metadata(w3, 1, {}, canonical)

        self.assertEqual(result, canonical[1])
        metadata_call.assert_called_once_with(w3, token, canonical[1])

        mismatched = {1: {"token": "0x" + "02" * 20, "symbol": "WRONG", "decimals": 18}}
        with mock.patch(
            "fetch_dolomite_revenue.token_metadata",
            side_effect=RuntimeError("metadata unavailable"),
        ):
            with self.assertRaises(RuntimeError):
                get_market_token_metadata(w3, 1, {}, mismatched)

    def test_previous_artifact_exposes_canonical_market_metadata(self):
        token = Web3.to_checksum_address("0x" + "01" * 20)
        previous_output = {
            "borrowFeeRebates": {
                "chains": {
                    "Berachain": {
                        "epochRebates": [{
                            "epoch": 10,
                            "markets": [{
                                "marketId": 1,
                                "token": token,
                                "symbol": "USDC.e",
                                "publishedTotalRaw": 123_000_000,
                                "amount": "123",
                            }],
                        }],
                    }
                }
            }
        }

        expected = {1: {"token": token, "symbol": "USDC.e", "decimals": 6}}
        self.assertEqual(previous_borrow_fee_rebate_market_metadata(previous_output), expected)
        self.assertEqual(
            previous_borrow_fee_rebate_market_metadata(previous_output["borrowFeeRebates"]),
            expected,
        )

    def test_previous_artifact_drops_address_prefix_token_symbols(self):
        token = Web3.to_checksum_address("0x" + "01" * 20)
        previous_output = {
            "borrowFeeRebates": {
                "chains": {
                    "Berachain": {
                        "epochRebates": [{
                            "epoch": 10,
                            "markets": [{
                                "marketId": 1,
                                "token": token,
                                "symbol": token[:10],
                                "decimals": 6,
                            }],
                        }],
                    }
                }
            }
        }

        self.assertEqual(previous_borrow_fee_rebate_market_metadata(previous_output), {})

    def test_fetch_rebate_data_rejects_ordinary_duplicate_market_group(self):
        actual_w3 = Web3()
        handler = actual_w3.eth.contract(abi=FEE_REBATE_ROLLING_CLAIMS_ABI)
        initial_tx = "0x" + "31" * 32
        duplicate_tx = "0x" + "32" * 32
        next_tx = "0x" + "33" * 32

        def transaction_input(market_ids, totals, epoch):
            return handler.encode_abi(
                "handlerSetMerkleRoots",
                args=[
                    market_ids,
                    [b"\x44" * 32 for _market_id in market_ids],
                    totals,
                    epoch,
                    True,
                ],
            )

        transaction_inputs = {
            initial_tx: transaction_input([1], [100], 1),
            duplicate_tx: transaction_input([1, 1], [120, 110], 2),
            next_tx: transaction_input([1], [130], 3),
        }

        def rebate_log(tx_hash, block_number, log_index, total_raw):
            return {
                "transactionHash": HexBytes(tx_hash),
                "blockNumber": block_number,
                "transactionIndex": 0,
                "logIndex": log_index,
                "data": actual_w3.codec.encode(
                    ["uint256", "bytes32", "uint256"],
                    [1, b"\x55" * 32, total_raw],
                ),
            }

        logs = [
            rebate_log(initial_tx, 24_055_300, 0, 100),
            rebate_log(duplicate_tx, 24_055_301, 0, 120),
            rebate_log(duplicate_tx, 24_055_301, 1, 110),
            rebate_log(next_tx, 24_055_302, 0, 130),
        ]
        block_timestamps = {
            24_055_300: 1_784_159_900,
            24_055_301: 1_784_159_912,
            24_055_302: 1_784_159_924,
        }

        fake_w3 = mock.MagicMock()
        fake_w3.codec = actual_w3.codec
        fake_w3.eth.block_number = 24_055_302
        fake_w3.eth.contract.side_effect = actual_w3.eth.contract
        fake_w3.eth.get_transaction_receipt.return_value = {"blockNumber": 22_269_000}
        fake_w3.eth.get_block.side_effect = lambda block_number: {
            "timestamp": block_timestamps[block_number],
        }

        def get_transaction(tx_hash):
            normalized_hash = tx_hash.hex().lower()
            if not normalized_hash.startswith("0x"):
                normalized_hash = "0x" + normalized_hash
            return {"input": transaction_inputs[normalized_hash]}

        fake_w3.eth.get_transaction.side_effect = get_transaction

        with (
            mock.patch("fetch_dolomite_revenue.rpc_client.get_endpoints", return_value=["https://rpc.example"]),
            mock.patch("fetch_dolomite_revenue.get_logs_chunked", return_value=logs),
            mock.patch(
                "fetch_dolomite_revenue.get_market_token_metadata",
                return_value={
                    "token": "0x" + "01" * 20,
                    "symbol": "TOKEN1",
                    "decimals": 0,
                },
            ),
            mock.patch(
                "fetch_dolomite_revenue.fetch_historical_prices",
                side_effect=lambda _timestamp, coin_ids: {coin_id: 1 for coin_id in coin_ids},
            ),
            mock.patch("fetch_dolomite_revenue.Web3") as web3_class,
        ):
            web3_class.return_value = fake_w3
            web3_class.HTTPProvider.return_value = object()
            web3_class.keccak.side_effect = Web3.keccak
            web3_class.to_checksum_address.side_effect = Web3.to_checksum_address
            result = fetch_borrow_fee_rebate_data()

        chain = result["chains"]["Berachain"]
        epochs = {row["epoch"]: row for row in chain["epochRebates"]}
        self.assertEqual(set(epochs), {1, 3})
        self.assertEqual(epochs[1]["rebateUSD"], 100)
        self.assertEqual(epochs[3]["rebateUSD"], 20)
        self.assertEqual(epochs[3]["markets"][0]["amount"], "20")
        self.assertEqual(chain["pricedEventCount"], 2)
        self.assertEqual(chain["missingPriceCount"], 0)
        self.assertEqual(chain["priceFallbackCount"], 0)
        self.assertEqual(chain["totalRebateUSD"], 120)
        self.assertEqual(chain["unsupportedCorrections"], [{
            "transactionHash": duplicate_tx,
            "eventBlock": 24_055_301,
            "marketCount": 2,
            "reason": "unsupported_aggregate_correction",
        }])

    def test_daily_totals_follow_latest_series_when_total24h_lags(self):
        revenue_data = metric_payload(total24h=9_999, latest_value=100, step=2)
        fees_data = metric_payload(total24h=8_888, latest_value=500, step=10)

        output = build_output(revenue_data, fees_data, onchain_audit=None)

        expected_revenue_7d = 100 + sum((index + 1) * 2 for index in range(24, 30))
        expected_fees_7d = 500 + sum((index + 1) * 10 for index in range(24, 30))
        expected_revenue_30d = 100 + sum((index + 1) * 2 for index in range(1, 30))
        expected_fees_30d = 500 + sum((index + 1) * 10 for index in range(1, 30))

        self.assertEqual(output["latest"]["revenueUSD"], 100)
        self.assertEqual(output["latest"]["feesUSD"], 500)
        self.assertNotIn("liquidatorEarningsUSD", output["latest"])
        self.assertEqual(output["totals"]["dailyRevenueUSD"], 100)
        self.assertEqual(output["totals"]["dailyFeesUSD"], 500)
        self.assertNotIn("dailyLiquidatorEarningsUSD", output["totals"])
        self.assertEqual(output["totals"]["dailySupplySideRevenueUSD"], 400)
        self.assertEqual(output["totals"]["previousDailyRevenueUSD"], 60)
        self.assertEqual(output["totals"]["previousDailyFeesUSD"], 300)
        self.assertEqual(output["totals"]["revenue7dUSD"], expected_revenue_7d)
        self.assertEqual(output["totals"]["fees7dUSD"], expected_fees_7d)
        self.assertNotIn("liquidatorEarnings7dUSD", output["totals"])
        self.assertEqual(output["totals"]["revenue30dUSD"], expected_revenue_30d)
        self.assertEqual(output["totals"]["fees30dUSD"], expected_fees_30d)
        self.assertNotIn("liquidatorEarnings30dUSD", output["totals"])
        self.assertNotIn("liquidatorEarningsAllTimeUSD", output["totals"])
        self.assertEqual(output["assurance"]["classification"], "hybrid adapter/current-index protocol borrow-interest revenue")
        self.assertEqual(output["assurance"]["berachainRevenueSource"], "current-index onchain audit for audited daily rows; DeFiLlama adapter fallback outside audited coverage")
        self.assertEqual(output["assurance"]["onchainOverrideRevenueSource"], "current-index onchain audit for audited Ethereum/Berachain/Mantle daily rows; DeFiLlama adapter fallback outside audited coverage")
        self.assertTrue(any("Ethereum, Berachain, and Mantle use the independent current-index onchain audit" in item for item in output["methodology"]["sourceLimitations"]))
        self.assertTrue(any("Current unfinalized rebate epochs remain gross until the weekly claim data is published" in item for item in output["methodology"]["sourceLimitations"]))
        self.assertTrue(_dolomite_revenue_totals_valid(output))
        self.assertTrue(_dolomite_revenue_window_totals_valid(output))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(output))

    def test_onchain_audit_assurance_marks_stale_target_date(self):
        assurance = onchain_audit_assurance(
            {
                "status": "warn",
                "generatedAt": "2026-06-24T10:04:22Z",
                "targetDate": "2026-06-22",
                "summary": {"maxRevenueDiffPct": 0.031, "revenueDiffUnbounded": True},
            },
            now=datetime(2026, 6, 25, 12, tzinfo=timezone.utc),
        )

        self.assertEqual(assurance["onchainAuditStatus"], "stale")
        self.assertEqual(assurance["onchainAuditRawStatus"], "warn")
        self.assertEqual(assurance["onchainAuditTargetDate"], "2026-06-22")
        self.assertEqual(assurance["onchainAuditExpectedTargetDate"], "2026-06-23")
        self.assertTrue(assurance["onchainAuditStale"])

    def test_build_output_keeps_retired_chain_audit_coverage_separate_from_current_audit(self):
        row = {
            "chain": "Mantle", "date": "2026-09-17", "feesUSD": 1.675085,
            "revenueUSD": 0.251263, "source": "onchain-current-index-audit",
            "auditGeneratedAt": "2026-09-19T16:05:59Z",
        }
        output = build_output(
            metric_payload(total24h=100, latest_value=100, step=2),
            metric_payload(total24h=500, latest_value=500, step=10),
            onchain_audit={
                "status": "missing", "targetDate": "2026-10-26",
                "chains": {"Arbitrum": {"status": "missing", "error": "archive unavailable"}},
            },
            onchain_revenue_overrides={"overrides": [
                row, dict(row),
                dict(row, date="2026-09-18", feesUSD=1.800629, revenueUSD=0.270094,
                     auditGeneratedAt="2026-10-28T08:28:55Z"),
                dict(row, date="2026-09-19", source="unverified"),
                dict(row, chain="Arbitrum"),
            ]},
        )

        self.assertEqual(output["assurance"].get("onchainAuditHistoricalCoverage"), {
            "Mantle": {
                "firstDate": "2026-09-17", "lastDate": "2026-09-18", "dayCount": 2,
                "latestGeneratedAt": "2026-10-28T08:28:55Z",
                "source": "onchain-current-index-audit",
            },
        })
        self.assertEqual(output["assurance"]["onchainAuditTargetDate"], "2026-10-26")
        self.assertEqual(output["assurance"]["onchainAuditChains"]["Arbitrum"]["status"], "missing")
        self.assertNotIn("Mantle", output["assurance"]["onchainAuditChains"])

    def test_expected_onchain_audit_target_allows_morning_workflow_delay(self):
        self.assertEqual(
            expected_onchain_audit_target_date(datetime(2026, 6, 26, 8, 45, tzinfo=timezone.utc)),
            "2026-06-23",
        )
        self.assertEqual(
            expected_onchain_audit_target_date(datetime(2026, 6, 26, 12, 0, tzinfo=timezone.utc)),
            "2026-06-24",
        )

    def test_onchain_audit_assurance_keeps_yesterdays_audit_fresh_during_grace_window(self):
        assurance = onchain_audit_assurance(
            {
                "status": "warn",
                "generatedAt": "2026-06-25T15:31:35Z",
                "targetDate": "2026-06-23",
                "summary": {"maxRevenueDiffPct": 0.031, "revenueDiffUnbounded": True},
            },
            now=datetime(2026, 6, 26, 8, 45, tzinfo=timezone.utc),
        )

        self.assertEqual(assurance["onchainAuditStatus"], "warn")
        self.assertEqual(assurance["onchainAuditTargetDate"], "2026-06-23")
        self.assertEqual(assurance["onchainAuditExpectedTargetDate"], "2026-06-23")
        self.assertFalse(assurance["onchainAuditStale"])

    def test_build_output_embeds_latest_onchain_audit_status(self):
        revenue_data = metric_payload(total24h=100, latest_value=100, step=2)
        fees_data = metric_payload(total24h=500, latest_value=500, step=10)

        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={
                "status": "warn",
                "generatedAt": "2026-06-25T09:00:00Z",
                "targetDate": "2026-06-23",
                "summary": {"maxRevenueDiffPct": 0.031, "revenueDiffUnbounded": True},
                "chains": {
                    "Berachain": {
                        "status": "warn",
                        "feesUSD": 100.0,
                        "revenueUSD": 15.0,
                        "defillamaFeesUSD": 90.0,
                        "defillamaRevenueUSD": 13.5,
                        "revenueDiffPct": 0.11111111,
                        "feesDiffPct": 0.11111111,
                        "warnReasons": ["revenue_diff_exceeds_tolerance"],
                    }
                },
            },
            now=datetime(2026, 6, 25, 12, tzinfo=timezone.utc),
        )

        self.assertEqual(output["assurance"]["onchainAuditStatus"], "warn")
        self.assertEqual(output["assurance"]["onchainAuditTargetDate"], "2026-06-23")
        self.assertEqual(output["assurance"]["onchainAuditMaxRevenueDiffPct"], 0.031)
        self.assertTrue(output["assurance"]["onchainAuditRevenueDiffUnbounded"])
        self.assertEqual(output["assurance"]["onchainAuditChains"]["Berachain"]["status"], "warn")
        self.assertEqual(output["assurance"]["onchainAuditChains"]["Berachain"]["warnReasons"], ["revenue_diff_exceeds_tolerance"])

    def test_build_output_uses_berachain_current_index_audit_values(self):
        revenue_data = metric_payload_with_berachain(
            total24h=100,
            latest_value=100,
            step=2,
            latest_berachain_value=20,
        )
        fees_data = metric_payload_with_berachain(
            total24h=500,
            latest_value=500,
            step=10,
            latest_berachain_value=100,
        )
        target_timestamp = START_TS + 30 * DAY_SECONDS
        target_date = datetime.fromtimestamp(target_timestamp, tz=timezone.utc).strftime("%Y-%m-%d")

        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={
                "status": "warn",
                "generatedAt": "2026-06-25T09:00:00Z",
                "targetDate": target_date,
                "chains": {
                    "Berachain": {
                        "status": "warn",
                        "feesUSD": 80.0,
                        "revenueUSD": 16.0,
                        "defillamaFeesUSD": 100.0,
                        "defillamaRevenueUSD": 20.0,
                        "revenueDiffPct": 0.2,
                        "feesDiffPct": 0.2,
                        "warnReasons": ["fees_diff_exceeds_tolerance", "revenue_diff_exceeds_tolerance"],
                    }
                },
            },
        )

        bera = output["latest"]["chains"]["Berachain"]
        self.assertEqual(bera["feesUSD"], 80.0)
        self.assertEqual(bera["grossRevenueUSD"], 16.0)
        self.assertEqual(bera["revenueUSD"], 16.0)
        self.assertEqual(bera["defillamaFeesUSD"], 100.0)
        self.assertEqual(bera["defillamaGrossRevenueUSD"], 20.0)
        self.assertEqual(bera["source"], "onchain-current-index-audit")
        self.assertEqual(output["latest"]["feesUSD"], 480.0)
        self.assertEqual(output["latest"]["grossRevenueUSD"], 96.0)
        self.assertEqual(output["latest"]["revenueUSD"], 96.0)
        self.assertTrue(_dolomite_revenue_totals_valid(output))
        self.assertTrue(_dolomite_revenue_window_totals_valid(output))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(output))

    def test_build_output_uses_ethereum_current_index_audit_values(self):
        revenue_data = metric_payload_with_berachain(
            total24h=100,
            latest_value=100,
            step=2,
            latest_berachain_value=20,
        )
        fees_data = metric_payload_with_berachain(
            total24h=500,
            latest_value=500,
            step=10,
            latest_berachain_value=100,
        )
        target_timestamp = START_TS + 30 * DAY_SECONDS
        target_date = datetime.fromtimestamp(target_timestamp, tz=timezone.utc).strftime("%Y-%m-%d")

        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={
                "status": "warn",
                "generatedAt": "2026-06-25T09:00:00Z",
                "targetDate": target_date,
                "chains": {
                    "Ethereum": {
                        "status": "warn",
                        "feesUSD": 360.0,
                        "revenueUSD": 72.0,
                        "defillamaFeesUSD": 400.0,
                        "defillamaRevenueUSD": 80.0,
                        "revenueDiffPct": 0.1,
                        "feesDiffPct": 0.1,
                        "warnReasons": ["fees_diff_exceeds_tolerance", "revenue_diff_exceeds_tolerance"],
                    }
                },
            },
        )

        eth = output["latest"]["chains"]["Ethereum"]
        self.assertEqual(eth["feesUSD"], 360.0)
        self.assertEqual(eth["grossRevenueUSD"], 72.0)
        self.assertEqual(eth["revenueUSD"], 72.0)
        self.assertEqual(eth["defillamaFeesUSD"], 400.0)
        self.assertEqual(eth["defillamaGrossRevenueUSD"], 80.0)
        self.assertEqual(eth["source"], "onchain-current-index-audit")
        self.assertEqual(output["latest"]["feesUSD"], 460.0)
        self.assertEqual(output["latest"]["grossRevenueUSD"], 92.0)
        self.assertEqual(output["latest"]["revenueUSD"], 92.0)
        self.assertTrue(_dolomite_revenue_totals_valid(output))
        self.assertTrue(_dolomite_revenue_window_totals_valid(output))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(output))

    def test_build_output_uses_saved_berachain_onchain_override_history(self):
        revenue_data = metric_payload_with_berachain(
            total24h=100,
            latest_value=100,
            step=2,
            latest_berachain_value=20,
        )
        fees_data = metric_payload_with_berachain(
            total24h=500,
            latest_value=500,
            step=10,
            latest_berachain_value=100,
        )
        target_timestamp = START_TS + 29 * DAY_SECONDS
        target_date = datetime.fromtimestamp(target_timestamp, tz=timezone.utc).strftime("%Y-%m-%d")

        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={},
            onchain_revenue_overrides={
                "schemaVersion": 1,
                "overrides": [{
                    "chain": "Berachain",
                    "date": target_date,
                    "feesUSD": 70.0,
                    "revenueUSD": 14.0,
                    "defillamaFeesUSD": 100.0,
                    "defillamaGrossRevenueUSD": 20.0,
                    "source": "onchain-current-index-audit",
                }],
            },
        )

        bera = output["series"][29]["chains"]["Berachain"]
        self.assertEqual(bera["feesUSD"], 70.0)
        self.assertEqual(bera["grossRevenueUSD"], 14.0)
        self.assertEqual(bera["source"], "onchain-current-index-audit")
        self.assertTrue(_dolomite_revenue_totals_valid(output))
        self.assertTrue(_dolomite_revenue_window_totals_valid(output))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(output))

    def test_build_output_uses_saved_ethereum_onchain_override_history(self):
        revenue_data = metric_payload_with_berachain(
            total24h=100,
            latest_value=100,
            step=2,
            latest_berachain_value=20,
        )
        fees_data = metric_payload_with_berachain(
            total24h=500,
            latest_value=500,
            step=10,
            latest_berachain_value=100,
        )
        target_timestamp = START_TS + 29 * DAY_SECONDS
        target_date = datetime.fromtimestamp(target_timestamp, tz=timezone.utc).strftime("%Y-%m-%d")

        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={},
            onchain_revenue_overrides={
                "schemaVersion": 1,
                "overrides": [{
                    "chain": "Ethereum",
                    "date": target_date,
                    "feesUSD": 360.0,
                    "revenueUSD": 72.0,
                    "defillamaFeesUSD": 400.0,
                    "defillamaGrossRevenueUSD": 80.0,
                    "source": "onchain-current-index-audit",
                }],
            },
        )

        eth = output["series"][29]["chains"]["Ethereum"]
        self.assertEqual(eth["feesUSD"], 360.0)
        self.assertEqual(eth["grossRevenueUSD"], 72.0)
        self.assertEqual(eth["source"], "onchain-current-index-audit")
        self.assertTrue(_dolomite_revenue_totals_valid(output))
        self.assertTrue(_dolomite_revenue_window_totals_valid(output))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(output))


    def test_build_output_embeds_berachain_borrow_fee_rebate_metadata(self):
        revenue_data = metric_payload(total24h=100, latest_value=100, step=2)
        fees_data = metric_payload(total24h=500, latest_value=500, step=10)

        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={},
            borrow_fee_rebate_metadata=borrow_fee_rebate_metadata(),
        )

        self.assertEqual(output["borrowFeeRebates"]["status"], "active")
        self.assertEqual(output["borrowFeeRebates"]["chains"]["Berachain"]["rebatePercentage"], 0.1)
        self.assertEqual(output["borrowFeeRebates"]["chains"]["Berachain"]["marketCount"], 2)
        self.assertEqual(output["assurance"]["borrowFeeRebateStatus"], "active_no_closed_epoch_rebates")
        self.assertIn("borrowFeeRebates", output["sourceUrls"])

    def test_build_output_nets_berachain_borrow_fee_rebates_from_closed_epochs(self):
        revenue_data = metric_payload_with_berachain(
            total24h=100,
            latest_value=100,
            step=2,
            latest_berachain_value=20,
        )
        fees_data = metric_payload_with_berachain(
            total24h=500,
            latest_value=500,
            step=10,
            latest_berachain_value=100,
        )
        latest_ts = START_TS + 30 * DAY_SECONDS

        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={},
            borrow_fee_rebate_metadata=borrow_fee_rebate_metadata(),
            borrow_fee_rebate_data={
                "status": "ok",
                "chains": {
                    "Berachain": {
                        "status": "ok",
                        "source": "FeeRebateRollingClaims.MarketIdToMerkleRootSet",
                        "epochRebates": [{
                            "epoch": 1,
                            "periodStartTimestamp": latest_ts,
                            "periodEndTimestamp": latest_ts + DAY_SECONDS,
                            "rebateUSD": 5.0,
                            "marketCount": 2,
                        }],
                    }
                },
            },
        )

        self.assertEqual(output["latest"]["grossRevenueUSD"], 100)
        self.assertEqual(output["latest"]["borrowFeeRebateUSD"], 5)
        self.assertEqual(output["latest"]["revenueUSD"], 95)
        self.assertEqual(output["latest"]["supplySideRevenueUSD"], 400)
        self.assertEqual(output["latest"]["chains"]["Berachain"]["grossRevenueUSD"], 20)
        self.assertEqual(output["latest"]["chains"]["Berachain"]["borrowFeeRebateUSD"], 5)
        self.assertEqual(output["latest"]["chains"]["Berachain"]["revenueUSD"], 15)
        self.assertEqual(output["totals"]["dailyGrossRevenueUSD"], 100)
        self.assertEqual(output["totals"]["dailyBorrowFeeRebateUSD"], 5)
        self.assertEqual(output["totals"]["dailyRevenueUSD"], 95)
        self.assertEqual(output["totals"]["dailySupplySideRevenueUSD"], 400)
        self.assertEqual(output["borrowFeeRebates"]["netting"], "netted_closed_epochs")
        self.assertEqual(output["borrowFeeRebates"]["chains"]["Berachain"]["totalRebateUSD"], 5)
        self.assertEqual(output["assurance"]["borrowFeeRebateStatus"], "active_netted_closed_epochs")
        self.assertTrue(_dolomite_revenue_totals_valid(output))
        self.assertTrue(_dolomite_revenue_window_totals_valid(output))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(output))

    def test_borrow_fee_rebates_are_allocated_by_borrow_interest_share(self):
        revenue_data = metric_payload(total24h=100, latest_value=100, step=2)
        fees_data = metric_payload(total24h=500, latest_value=500, step=10)
        day_29_ts = START_TS + 29 * DAY_SECONDS
        day_30_ts = START_TS + 30 * DAY_SECONDS
        for payload, day_29_total, day_29_bera, day_30_total, day_30_bera in (
            (revenue_data, 140, 120, 160, 80),
            (fees_data, 1000, 300, 1000, 700),
        ):
            payload["totalDataChart"][29][1] = day_29_total
            payload["totalDataChart"][30][1] = day_30_total
            payload["totalDataChartBreakdown"][29][1] = {
                "Berachain": {"interest": day_29_bera},
                "Ethereum": {"interest": day_29_total - day_29_bera},
            }
            payload["totalDataChartBreakdown"][30][1] = {
                "Berachain": {"interest": day_30_bera},
                "Ethereum": {"interest": day_30_total - day_30_bera},
            }

        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={},
            borrow_fee_rebate_metadata=borrow_fee_rebate_metadata(),
            borrow_fee_rebate_data={
                "status": "ok",
                "chains": {
                    "Berachain": {
                        "status": "ok",
                        "source": "FeeRebateRollingClaims.MarketIdToMerkleRootSet",
                        "epochRebates": [{
                            "epoch": 1,
                            "periodStartTimestamp": day_29_ts,
                            "periodEndTimestamp": day_30_ts + DAY_SECONDS,
                            "rebateUSD": 100.0,
                            "marketCount": 2,
                        }],
                    }
                },
            },
        )

        day_29 = output["series"][29]["chains"]["Berachain"]
        day_30 = output["series"][30]["chains"]["Berachain"]
        self.assertAlmostEqual(day_29["borrowFeeRebateUSD"], 30.0, places=6)
        self.assertAlmostEqual(day_30["borrowFeeRebateUSD"], 70.0, places=6)
        self.assertAlmostEqual(day_29["revenueUSD"], 90.0, places=6)
        self.assertAlmostEqual(day_30["revenueUSD"], 10.0, places=6)
        self.assertTrue(_dolomite_revenue_totals_valid(output))
        self.assertTrue(_dolomite_revenue_window_totals_valid(output))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(output))

    def test_rebate_allocation_redistributes_capped_day_without_losing_value(self):
        series = rebate_allocation_series([(1000, 1), (100, 100)])

        output = apply_borrow_fee_rebates(
            series,
            rebate_allocation_metadata(50, day_count=2),
        )

        chain_rows = [row["chains"]["Berachain"] for row in output]
        self.assertEqual([row["borrowFeeRebateUSD"] for row in chain_rows], [1.0, 49.0])
        self.assertEqual([row["grossRevenueUSD"] for row in chain_rows], [1.0, 100.0])
        self.assertEqual([row["revenueUSD"] for row in chain_rows], [0.0, 51.0])
        self.assertEqual(sum(row["borrowFeeRebateUSD"] for row in chain_rows), 50.0)
        self.assertTrue(all(
            row["borrowFeeRebateUSD"] <= row["grossRevenueUSD"]
            for row in chain_rows
        ))

    def test_rebate_allocation_assigns_fractional_micro_unit_remainder_deterministically(self):
        series = rebate_allocation_series([(1, 1), (1, 1), (1, 1)])

        output = apply_borrow_fee_rebates(
            series,
            rebate_allocation_metadata(1, day_count=3),
        )

        rebates = [
            row["chains"]["Berachain"]["borrowFeeRebateUSD"]
            for row in output
        ]
        self.assertEqual(rebates, [0.333334, 0.333333, 0.333333])
        self.assertEqual(sum(rebates), 1.0)

    def test_rebate_allocation_rejects_insufficient_period_gross_capacity(self):
        series = rebate_allocation_series([(10, 1), (20, 2)])

        with self.assertRaisesRegex(ValueError, "exceeds gross revenue capacity"):
            apply_borrow_fee_rebates(
                series,
                rebate_allocation_metadata(4, day_count=2),
            )

        self.assertEqual(
            [row["chains"]["Berachain"]["borrowFeeRebateUSD"] for row in series],
            [0.0, 0.0],
        )

    def test_rebate_accounting_rejects_malformed_epoch_rows(self):
        valid_period = {
            "periodStartTimestamp": 1,
            "periodEndTimestamp": 2,
        }
        for metadata in (
            {"chains": []},
            {"chains": {"Berachain": []}},
        ):
            with self.subTest(metadata=metadata):
                with self.assertRaises(ValueError):
                    apply_borrow_fee_rebates(
                        rebate_allocation_series([(100, 100)]),
                        metadata,
                    )

        malformed_epoch_lists = (
            {},
            [None],
            [{**valid_period, "rebateUSD": "70"}],
            [{**valid_period, "rebateUSD": "70", "calculationMode": "unknown_mode"}],
            [{**valid_period, "rebateUSD": True}],
            [{**valid_period, "rebateUSD": float("nan")}],
            [{**valid_period, "rebateUSD": float("inf")}],
            [{**valid_period, "rebateUSD": 70, "calculationMode": "unknown_mode"}],
        )

        for epoch_rows in malformed_epoch_lists:
            with self.subTest(epoch_rows=epoch_rows):
                with self.assertRaises(ValueError):
                    apply_borrow_fee_rebates(
                        rebate_allocation_series([(100, 100)]),
                        {"chains": {"Berachain": {"epochRebates": epoch_rows}}},
                    )

        series = rebate_allocation_series([(100, 100)])
        with self.assertRaises(ValueError):
            apply_borrow_fee_rebates(
                series,
                {"chains": {"Berachain": {"epochRebates": [
                    {**valid_period, "rebateUSD": 70},
                    None,
                ]}}},
            )
        self.assertEqual(series[0]["chains"]["Berachain"]["revenueUSD"], 100)
        self.assertNotIn(
            "borrowFeeRebateUSD",
            series[0]["chains"]["Berachain"],
        )

    def test_rebate_accounting_requires_object_root_and_empty_object_means_no_rebate(self):
        for metadata in (None, [], "not-an-object"):
            with self.subTest(metadata=metadata):
                with self.assertRaisesRegex(ValueError, "root must be an object"):
                    apply_borrow_fee_rebates(
                        rebate_allocation_series([(100, 100)]),
                        metadata,
                    )

        output = apply_borrow_fee_rebates(
            rebate_allocation_series([(100, 100)]),
            {},
        )
        self.assertEqual(output[0]["grossRevenueUSD"], 100)
        self.assertEqual(output[0]["borrowFeeRebateUSD"], 0)
        self.assertEqual(output[0]["revenueUSD"], 100)

    def test_top_level_rebate_uses_exact_sum_of_chain_micro_units(self):
        chain_values = [("Berachain", 1_000_000_000.0)] + [
            (f"Chain-{index}", 0.000001)
            for index in range(1, 12)
        ]
        series = [{
            "timestamp": 1,
            "date": "day-1",
            "feesUSD": 1_000_000_001.0,
            "revenueUSD": 1_000_000_001.0,
            "supplySideRevenueUSD": 0,
            "chains": {
                chain: {
                    "feesUSD": gross,
                    "revenueUSD": gross,
                    "supplySideRevenueUSD": 0,
                }
                for chain, gross in chain_values
            },
        }]
        metadata = {
            "chains": {
                chain: {
                    "epochRebates": [{
                        "periodStartTimestamp": 1,
                        "periodEndTimestamp": 2,
                        "rebateUSD": gross,
                    }]
                }
                for chain, gross in chain_values
            }
        }

        output = apply_borrow_fee_rebates(series, metadata)

        expected_units = 1_000_000_000_000_011
        chain_units = sum(
            int(Decimal(str(payload["borrowFeeRebateUSD"])) * 1_000_000)
            for payload in output[0]["chains"].values()
        )
        top_units = int(
            Decimal(str(output[0]["borrowFeeRebateUSD"])) * 1_000_000
        )
        self.assertEqual(chain_units, expected_units)
        self.assertEqual(top_units, expected_units)
        self.assertEqual(output[0]["grossRevenueUSD"], 1_000_000_001.0)
        self.assertEqual(output[0]["revenueUSD"], 0.999989)

    def test_build_output_rejects_chain_rebate_above_top_level_gross(self):
        revenue_data = metric_payload_with_berachain(
            total24h=100,
            latest_value=100,
            step=2,
            latest_berachain_value=20,
        )
        fees_data = metric_payload_with_berachain(
            total24h=500,
            latest_value=500,
            step=10,
            latest_berachain_value=100,
        )
        revenue_data["totalDataChart"][0][1] = 5
        revenue_data["totalDataChartBreakdown"][0][1] = {
            "Berachain": {"interest": 10},
        }
        fees_data["totalDataChart"][0][1] = 100
        fees_data["totalDataChartBreakdown"][0][1] = {
            "Berachain": {"interest": 100},
        }

        with self.assertRaisesRegex(ValueError, "top-level gross revenue capacity"):
            build_output(
                revenue_data,
                fees_data,
                onchain_audit={},
                borrow_fee_rebate_metadata=borrow_fee_rebate_metadata(),
                borrow_fee_rebate_data={
                    "status": "ok",
                    "chains": {
                        "Berachain": {
                            "status": "ok",
                            "epochRebates": [{
                                "periodStartTimestamp": START_TS,
                                "periodEndTimestamp": START_TS + DAY_SECONDS,
                                "rebateUSD": 6,
                            }],
                        }
                    },
                },
            )

    def test_build_output_rejects_non_list_epoch_rebates(self):
        revenue_data = metric_payload(total24h=100, latest_value=100, step=2)
        fees_data = metric_payload(total24h=500, latest_value=500, step=10)

        with self.assertRaises(ValueError):
            build_output(
                revenue_data,
                fees_data,
                onchain_audit={},
                borrow_fee_rebate_metadata=borrow_fee_rebate_metadata(),
                borrow_fee_rebate_data={
                    "status": "ok",
                    "chains": {
                        "Berachain": {
                            "status": "ok",
                            "epochRebates": {},
                        }
                    },
                },
            )

    def test_known_reset_is_allocated_and_netted_exactly_once(self):
        revenue_data = metric_payload_with_berachain(
            total24h=140,
            latest_value=140,
            step=5,
            latest_berachain_value=100,
        )
        fees_data = metric_payload_with_berachain(
            total24h=500,
            latest_value=500,
            step=10,
            latest_berachain_value=500,
        )
        period_start = START_TS + 24 * DAY_SECONDS
        period_end = START_TS + 31 * DAY_SECONDS
        unsupported_correction = {
            "transactionHash": "0x" + "44" * 32,
            "eventBlock": 24_055_330,
            "marketCount": 2,
            "reason": "unsupported_aggregate_correction",
        }

        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={},
            borrow_fee_rebate_metadata=borrow_fee_rebate_metadata(),
            borrow_fee_rebate_data={
                "status": "ok",
                "chains": {
                    "Berachain": {
                        "status": "ok",
                        "source": "FeeRebateRollingClaims.MarketIdToMerkleRootSet",
                        "epochRebates": [{
                            "epoch": 9,
                            "periodStartTimestamp": period_start,
                            "periodEndTimestamp": period_end,
                            "eventBlock": 24_055_329,
                            "rebateUSD": 70,
                            "marketCount": 2,
                            "calculationMode": "known_epoch_snapshot_reset",
                            "sourceLabel": "Published epoch snapshot reset",
                            "transactionHash": KNOWN_RESET_TX_HASH,
                            "resetMarketCount": 2,
                            "aggregateAdjustmentRaw": -170,
                            "maxRebateUSD": 90,
                            "maxRebateMethod": "official_finalized_borrow_interest_per_market",
                            "maxRebateSource": "dolomite-liquidity-mining-data",
                            "maxRebateMarketCount": 2,
                            "maxRebateEligibleMarketIds": ["1", "2"],
                            "maxRebateDayCount": 7,
                            "claimStartTimestamp": 100,
                            "claimStartBlockNumber": 10,
                            "claimEndTimestamp": 200,
                            "claimEndBlockNumber": 20,
                            "maxRebatePeriodSeconds": 100,
                            "maxRebateCoverageStatus": "matched",
                            "maxRebatePublishedOnlyMarketIds": [],
                            "maxRebateOfficialOnlyMarketIds": [],
                            "maxRebateAuditStatus": "verified",
                        }],
                        "unsupportedCorrections": [unsupported_correction],
                        "authoritativePublishedEpoch": 9,
                    }
                },
            },
        )

        affected_rows = output["series"][24:31]
        self.assertAlmostEqual(
            sum(row["borrowFeeRebateUSD"] for row in affected_rows),
            70,
            places=6,
        )
        self.assertAlmostEqual(
            sum(row["chains"]["Berachain"]["borrowFeeRebateUSD"] for row in affected_rows),
            70,
            places=6,
        )
        for row in affected_rows:
            chain = row["chains"]["Berachain"]
            self.assertAlmostEqual(row["revenueUSD"], row["grossRevenueUSD"] - row["borrowFeeRebateUSD"], places=6)
            self.assertAlmostEqual(chain["revenueUSD"], chain["grossRevenueUSD"] - chain["borrowFeeRebateUSD"], places=6)
            self.assertEqual(row["borrowFeeRebateCalculationMode"], "known_epoch_snapshot_reset")
            self.assertEqual(chain["borrowFeeRebateCalculationMode"], "known_epoch_snapshot_reset")

        self.assertEqual(
            output["borrowFeeRebates"]["chains"]["Berachain"]["unsupportedCorrections"],
            [unsupported_correction],
        )
        self.assertTrue(_dolomite_revenue_totals_valid(output))
        self.assertTrue(_dolomite_revenue_window_totals_valid(output))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(output))
        self.assertTrue(_dolomite_revenue_borrow_fee_rebate_max_audits_valid(output))

    def test_known_reset_validator_enforces_exact_audited_contract(self):
        valid_epoch = {
            "epoch": 9,
            "eventBlock": 24_055_329,
            "rebateUSD": 70,
            "calculationMode": "known_epoch_snapshot_reset",
            "sourceLabel": "Published epoch snapshot reset",
            "transactionHash": KNOWN_RESET_TX_HASH,
            "resetMarketCount": 2,
            "aggregateAdjustmentRaw": -170,
            "maxRebateUSD": 90,
            "maxRebateMethod": "official_finalized_borrow_interest_per_market",
            "maxRebateSource": "dolomite-liquidity-mining-data",
            "maxRebateMarketCount": 2,
            "maxRebateEligibleMarketIds": ["1", "2"],
            "maxRebateDayCount": 7,
            "claimStartTimestamp": 100,
            "claimStartBlockNumber": 10,
            "claimEndTimestamp": 200,
            "claimEndBlockNumber": 20,
            "maxRebatePeriodSeconds": 100,
            "maxRebateCoverageStatus": "matched",
            "maxRebatePublishedOnlyMarketIds": [],
            "maxRebateOfficialOnlyMarketIds": [],
            "maxRebateAuditStatus": "verified",
        }

        def validator_payload(epoch=None, corrections=None):
            return {
                "borrowFeeRebates": {
                    "chains": {
                        "Berachain": {
                            "authoritativePublishedEpoch": 9,
                            "epochRebates": [dict(valid_epoch if epoch is None else epoch)],
                            "unsupportedCorrections": [] if corrections is None else corrections,
                        }
                    }
                }
            }

        self.assertTrue(_dolomite_revenue_borrow_fee_rebate_max_audits_valid(validator_payload()))
        for field, invalid_value in (
            ("epoch", 8),
            ("transactionHash", "0x" + "00" * 32),
            ("eventBlock", 24_055_328),
            ("resetMarketCount", 1),
            ("aggregateAdjustmentRaw", 0),
            ("sourceLabel", "Unpublished reset"),
            ("calculationMode", "unknown_snapshot_reset"),
        ):
            invalid_epoch = dict(valid_epoch, **{field: invalid_value})
            with self.subTest(field=field):
                self.assertFalse(
                    _dolomite_revenue_borrow_fee_rebate_max_audits_valid(
                        validator_payload(epoch=invalid_epoch)
                    )
                )

        cumulative_epoch = dict(valid_epoch, calculationMode="cumulative_delta")
        self.assertTrue(
            _dolomite_revenue_borrow_fee_rebate_max_audits_valid(
                validator_payload(epoch=cumulative_epoch)
            )
        )
        self.assertTrue(
            _dolomite_revenue_borrow_fee_rebate_max_audits_valid(
                validator_payload(corrections=[{"reason": "unsupported_aggregate_correction"}])
            )
        )
        self.assertFalse(
            _dolomite_revenue_borrow_fee_rebate_max_audits_valid(
                validator_payload(corrections=[{"reason": "cumulative_delta"}])
            )
        )

    def test_official_rebate_audit_validator_requires_cap_and_explicit_anomaly_status(self):
        epoch = {
            "epoch": 1,
            "eventBlock": 10,
            "rebateUSD": 1.0,
            "calculationMode": "same_epoch_snapshot_replacement",
            "maxRebateUSD": 0.2,
            "maxRebateMethod": "official_finalized_borrow_interest_per_market",
            "maxRebateSource": "dolomite-liquidity-mining-data",
            "maxRebateMarketCount": 1,
            "maxRebateEligibleMarketIds": ["0"],
            "maxRebateDayCount": 1,
            "claimStartTimestamp": 100,
            "claimStartBlockNumber": 10,
            "claimEndTimestamp": 200,
            "claimEndBlockNumber": 20,
            "maxRebatePeriodSeconds": 100,
            "maxRebateCoverageStatus": "matched",
            "maxRebatePublishedOnlyMarketIds": [],
            "maxRebateOfficialOnlyMarketIds": [],
            "maxRebateAuditStatus": "source_anomaly",
            "maxRebateAuditReason": "published_rebate_exceeds_official_max",
        }
        payload = {
            "borrowFeeRebates": {
                "chains": {
                    "Berachain": {
                        "authoritativePublishedEpoch": 1,
                        "epochRebates": [epoch],
                        "unsupportedCorrections": [],
                    }
                }
            }
        }

        self.assertTrue(_dolomite_revenue_borrow_fee_rebate_max_audits_valid(payload))
        invalid_status = json.loads(json.dumps(payload))
        invalid_status["borrowFeeRebates"]["chains"]["Berachain"]["epochRebates"][0].pop("maxRebateAuditStatus")
        self.assertFalse(_dolomite_revenue_borrow_fee_rebate_max_audits_valid(invalid_status))
        above_cap = json.loads(json.dumps(payload))
        above_cap["borrowFeeRebates"]["chains"]["Berachain"]["epochRebates"][0]["epoch"] = 2
        self.assertFalse(_dolomite_revenue_borrow_fee_rebate_max_audits_valid(above_cap))

    def test_rebate_validator_rejects_malformed_epoch_rows(self):
        for payload in (
            {"borrowFeeRebates": []},
            {"borrowFeeRebates": {"chains": []}},
        ):
            with self.subTest(payload=payload):
                self.assertFalse(
                    _dolomite_revenue_borrow_fee_rebate_max_audits_valid(payload)
                )

        malformed_chains = (
            {},
            {"epochRebates": None},
            {"epochRebates": {}},
            {"epochRebates": [None]},
            {"epochRebates": [[]]},
            {"epochRebates": [{"rebateUSD": "70"}]},
            {"epochRebates": [{"rebateUSD": "70", "calculationMode": "unknown_mode"}]},
            {"epochRebates": [{"rebateUSD": True}]},
            {"epochRebates": [{"rebateUSD": float("nan")}]},
            {"epochRebates": [{"rebateUSD": float("inf")}]},
            {"epochRebates": [{"rebateUSD": 0, "calculationMode": "unknown_mode"}]},
        )

        for chain in malformed_chains:
            with self.subTest(chain=chain):
                self.assertFalse(
                    _dolomite_revenue_borrow_fee_rebate_max_audits_valid({
                        "borrowFeeRebates": {
                            "chains": {"Berachain": chain},
                        }
                    })
                )

    def test_rebate_validator_distinguishes_absent_root_and_validates_all_chains(self):
        self.assertTrue(_dolomite_revenue_borrow_fee_rebate_max_audits_valid({}))
        self.assertFalse(
            _dolomite_revenue_borrow_fee_rebate_max_audits_valid({
                "borrowFeeRebates": None,
            })
        )

        for chain_payload in (
            None,
            [],
            {},
            {"epochRebates": None},
            {"epochRebates": [None]},
            {"epochRebates": [{"rebateUSD": 0, "calculationMode": "unknown"}]},
            {
                "epochRebates": [],
                "unsupportedCorrections": [{"reason": "unknown"}],
            },
        ):
            with self.subTest(chain_payload=chain_payload):
                self.assertFalse(
                    _dolomite_revenue_borrow_fee_rebate_max_audits_valid({
                        "borrowFeeRebates": {
                            "chains": {"Ethereum": chain_payload},
                        }
                    })
                )

        self.assertTrue(
            _dolomite_revenue_borrow_fee_rebate_max_audits_valid({
                "borrowFeeRebates": {
                    "chains": {"Ethereum": {"epochRebates": []}},
                }
            })
        )

        self.assertFalse(
            _dolomite_revenue_borrow_fee_rebate_max_audits_valid({
                "borrowFeeRebates": {
                    "status": "active",
                    "dataStatus": "missing",
                    "currentEpochIndex": 16,
                    "chains": {
                        "Berachain": {
                            "status": "active",
                            "startEpoch": 1,
                            "epochRebates": [],
                        },
                    },
                }
            })
        )
        self.assertFalse(
            _dolomite_revenue_borrow_fee_rebate_max_audits_valid({
                "borrowFeeRebates": {
                    "chains": {
                        "Ethereum": {"epochRebates": [{
                            "epoch": 9,
                            "eventBlock": 24_055_329,
                            "rebateUSD": 0,
                            "calculationMode": "known_epoch_snapshot_reset",
                            "sourceLabel": "Published epoch snapshot reset",
                            "transactionHash": KNOWN_RESET_TX_HASH,
                            "resetMarketCount": 2,
                            "aggregateAdjustmentRaw": -170,
                        }]},
                    },
                }
            })
        )

    def test_rebate_validator_requires_finite_real_audit_numbers(self):
        valid_epoch = {
            "epoch": 9,
            "eventBlock": 24_055_329,
            "rebateUSD": 70,
            "calculationMode": "known_epoch_snapshot_reset",
            "sourceLabel": "Published epoch snapshot reset",
            "transactionHash": KNOWN_RESET_TX_HASH,
            "resetMarketCount": 2,
            "aggregateAdjustmentRaw": -170,
            "maxRebateUSD": 90,
            "maxRebateMethod": "eligible_market_daily_current_index",
            "maxRebateSource": "onchain-current-index-audit",
            "maxRebateMarketCount": 2,
            "maxRebateEligibleMarketIds": ["1", "2"],
            "maxRebateDayCount": 7,
        }

        invalid_values = {
            "eventBlock": ("24055329", True, float("nan"), float("inf")),
            "resetMarketCount": ("2", True, float("nan"), float("inf")),
            "aggregateAdjustmentRaw": ("-170", True, float("nan"), float("inf"), float("-inf")),
            "maxRebateUSD": ("90", True, float("nan"), float("inf"), float("-inf")),
            "maxRebateMarketCount": ("2", True, float("nan"), float("inf")),
            "maxRebateDayCount": ("7", True, float("nan"), float("inf")),
        }
        for field, values in invalid_values.items():
            for value in values:
                with self.subTest(field=field, value=value):
                    invalid_epoch = dict(valid_epoch, **{field: value})
                    self.assertFalse(
                        _dolomite_revenue_borrow_fee_rebate_max_audits_valid({
                            "borrowFeeRebates": {
                                "chains": {
                                    "Berachain": {
                                        "epochRebates": [invalid_epoch],
                                    }
                                },
                            }
                        })
                    )

    def test_missing_rebate_fetch_preserves_previous_closed_epochs(self):
        revenue_data = metric_payload_with_berachain(
            total24h=100,
            latest_value=100,
            step=2,
            latest_berachain_value=20,
        )
        fees_data = metric_payload_with_berachain(
            total24h=500,
            latest_value=500,
            step=10,
            latest_berachain_value=100,
        )
        latest_ts = START_TS + 30 * DAY_SECONDS
        previous_output = {
            "generatedAt": "2026-06-20T12:00:00Z",
            "borrowFeeRebates": {
                "status": "active",
                "netting": "netted_closed_epochs",
                "dataGeneratedAt": "2026-06-20T11:59:00Z",
                "chains": {
                    "Berachain": {
                        "status": "active",
                        "source": "FeeRebateRollingClaims.MarketIdToMerkleRootSet",
                        "eventCount": 3,
                        "pricedEventCount": 3,
                        "missingPriceCount": 0,
                        "priceFallbackCount": 0,
                        "latestRebateDate": datetime.fromtimestamp(latest_ts + DAY_SECONDS, tz=timezone.utc).strftime("%Y-%m-%d"),
                        "epochRebates": [{
                            "epoch": 9,
                            "periodStartTimestamp": latest_ts,
                            "periodEndTimestamp": latest_ts + DAY_SECONDS,
                            "eventBlock": 24_055_329,
                            "rebateUSD": 5.0,
                            "marketCount": 2,
                            "calculationMode": "known_epoch_snapshot_reset",
                            "sourceLabel": "Published epoch snapshot reset",
                            "transactionHash": KNOWN_RESET_TX_HASH,
                            "resetMarketCount": 2,
                            "aggregateAdjustmentRaw": -170,
                        }],
                        "unsupportedCorrections": [{
                            "transactionHash": "0x" + "44" * 32,
                            "eventBlock": 24_055_330,
                            "marketCount": 2,
                            "reason": "unsupported_aggregate_correction",
                        }],
                    }
                },
            },
        }

        rebate_data = preserve_previous_borrow_fee_rebate_data(
            {
                "status": "missing",
                "error": "TimeoutError: RPC unavailable",
                "chains": {"Berachain": {"status": "missing", "error": "TimeoutError: RPC unavailable"}},
            },
            previous_output,
        )
        output = build_output(
            revenue_data,
            fees_data,
            onchain_audit={},
            borrow_fee_rebate_metadata=borrow_fee_rebate_metadata(),
            borrow_fee_rebate_data=rebate_data,
        )

        self.assertEqual(output["borrowFeeRebates"]["dataStatus"], "fallback_previous_closed_epochs")
        self.assertEqual(output["borrowFeeRebates"]["chains"]["Berachain"]["totalRebateUSD"], 5)
        self.assertEqual(output["latest"]["borrowFeeRebateUSD"], 5)
        self.assertEqual(output["latest"]["revenueUSD"], 95)
        fallback_chain = output["borrowFeeRebates"]["chains"]["Berachain"]
        fallback_epoch = fallback_chain["epochRebates"][0]
        self.assertEqual(fallback_epoch["calculationMode"], "known_epoch_snapshot_reset")
        self.assertEqual(fallback_epoch["sourceLabel"], "Published epoch snapshot reset")
        self.assertEqual(fallback_epoch["transactionHash"], KNOWN_RESET_TX_HASH)
        self.assertEqual(fallback_epoch["resetMarketCount"], 2)
        self.assertEqual(fallback_epoch["aggregateAdjustmentRaw"], -170)
        self.assertEqual(
            fallback_chain["unsupportedCorrections"],
            [{
                "transactionHash": "0x" + "44" * 32,
                "eventBlock": 24_055_330,
                "marketCount": 2,
                "reason": "unsupported_aggregate_correction",
            }],
        )
        self.assertEqual(output["assurance"]["borrowFeeRebateStatus"], "active_netted_closed_epochs")
        self.assertTrue(_dolomite_revenue_totals_valid(output))
        self.assertTrue(_dolomite_revenue_window_totals_valid(output))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(output))

    def test_current_rebate_fetch_preserves_previous_epoch_max_rebate_audit(self):
        latest_ts = START_TS + 30 * DAY_SECONDS
        current_rebate_data = {
            "status": "ok",
            "chains": {
                "Berachain": {
                    "status": "ok",
                    "source": "FeeRebateRollingClaims.MarketIdToMerkleRootSet",
                    "epochRebates": [{
                        "epoch": 1,
                        "periodStartTimestamp": latest_ts,
                        "periodEndTimestamp": latest_ts + DAY_SECONDS,
                        "rebateUSD": 5.0,
                        "marketCount": 2,
                        "sourceLabel": "Current authoritative source",
                    }],
                }
            },
        }
        previous_output = {
            "borrowFeeRebates": {
                "chains": {
                    "Berachain": {
                        "epochRebates": [{
                            "epoch": 1,
                            "periodStartTimestamp": latest_ts,
                            "periodEndTimestamp": latest_ts + DAY_SECONDS,
                            "rebateUSD": 5.0,
                            "marketCount": 2,
                            "maxRebateUSD": 9.75,
                            "maxRebateMethod": "eligible_market_daily_current_index",
                            "calculationMode": "known_epoch_snapshot_reset",
                            "sourceLabel": "Published epoch snapshot reset",
                            "transactionHash": KNOWN_RESET_TX_HASH,
                            "resetMarketCount": 2,
                            "aggregateAdjustmentRaw": -170,
                        }],
                    }
                },
            },
        }

        rebate_data = preserve_previous_borrow_fee_rebate_data(current_rebate_data, previous_output)

        epoch = rebate_data["chains"]["Berachain"]["epochRebates"][0]
        self.assertEqual(epoch["maxRebateUSD"], 9.75)
        self.assertEqual(epoch["maxRebateMethod"], "eligible_market_daily_current_index")
        self.assertEqual(epoch["calculationMode"], "known_epoch_snapshot_reset")
        self.assertEqual(epoch["sourceLabel"], "Current authoritative source")
        self.assertEqual(epoch["transactionHash"], KNOWN_RESET_TX_HASH)
        self.assertEqual(epoch["resetMarketCount"], 2)
        self.assertEqual(epoch["aggregateAdjustmentRaw"], -170)

    def test_partial_success_restores_missing_recovered_epoch_without_overwriting_current_rows(self):
        epoch8 = {
            "epoch": 8,
            "periodStartTimestamp": 1_783_555_200,
            "periodEndTimestamp": 1_784_160_000,
            "eventBlock": 23_572_770,
            "rebateUSD": 195.0,
            "markets": [],
        }
        epoch9 = {
            "epoch": 9,
            "periodStartTimestamp": 1_784_160_000,
            "periodEndTimestamp": 1_784_764_800,
            "eventBlock": 24_055_329,
            "rebateUSD": 211.0,
            "markets": [],
            "calculationMode": "known_epoch_snapshot_reset",
            "sourceLabel": "Published epoch snapshot reset",
            "transactionHash": KNOWN_RESET_TX_HASH,
            "resetMarketCount": 2,
            "aggregateAdjustmentRaw": -170,
            "maxRebateUSD": 250.0,
            "maxRebateMethod": "eligible_market_daily_current_index",
        }
        epoch10 = {
            "epoch": 10,
            "periodStartTimestamp": 1_784_764_800,
            "periodEndTimestamp": 1_785_369_600,
            "eventBlock": 24_177_572,
            "rebateUSD": 17.0,
            "markets": [{"marketId": 1, "amount": "1"}],
        }
        current = {
            "status": "ok",
            "chains": {
                "Berachain": {
                    "status": "ok",
                    "latestRebateDate": "2026-07-30",
                    "totalRebateUSD": 212.0,
                    "epochRebates": [epoch8, epoch10],
                }
            },
        }
        previous_output = {
            "borrowFeeRebates": {
                "chains": {
                    "Berachain": {
                        "epochRebates": [epoch8, epoch9],
                    }
                }
            }
        }

        merged = preserve_previous_borrow_fee_rebate_data(current, previous_output)
        chain = merged["chains"]["Berachain"]
        rows = chain["epochRebates"]

        self.assertEqual([row["epoch"] for row in rows], [8, 9, 10])
        self.assertEqual(sum(row["rebateUSD"] for row in rows), 423.0)
        self.assertEqual(chain["totalRebateUSD"], 423.0)
        self.assertEqual(chain["latestRebateDate"], "2026-07-30")
        self.assertEqual(rows[2], epoch10)
        self.assertEqual(rows[1]["transactionHash"], KNOWN_RESET_TX_HASH)
        self.assertEqual(rows[1]["maxRebateUSD"], 250.0)

    def test_partial_success_does_not_restore_future_epoch_with_forged_old_window(self):
        epoch8 = {
            "epoch": 8,
            "periodStartTimestamp": 1_783_555_200,
            "periodEndTimestamp": 1_784_160_000,
            "rebateUSD": 195.0,
        }
        epoch10 = {
            "epoch": 10,
            "periodStartTimestamp": 1_784_764_800,
            "periodEndTimestamp": 1_785_369_600,
            "rebateUSD": 17.0,
        }
        forged_epoch99 = {
            "epoch": 99,
            "periodStartTimestamp": 1_784_160_000,
            "periodEndTimestamp": 1_784_764_800,
            "rebateUSD": 999.0,
        }
        current = {
            "status": "ok",
            "chains": {
                "Berachain": {
                    "latestRebateDate": "2026-07-30",
                    "totalRebateUSD": 212.0,
                    "epochRebates": [epoch8, epoch10],
                }
            },
        }
        previous_output = {
            "borrowFeeRebates": {
                "chains": {"Berachain": {"epochRebates": [epoch8, forged_epoch99]}}
            }
        }

        merged = preserve_previous_borrow_fee_rebate_data(current, previous_output)
        chain = merged["chains"]["Berachain"]

        self.assertEqual([row["epoch"] for row in chain["epochRebates"]], [8, 10])
        self.assertEqual(chain["totalRebateUSD"], 212.0)

    def test_partial_success_rejects_duplicate_prior_rows_for_missing_epoch(self):
        epoch8 = {
            "epoch": 8,
            "periodStartTimestamp": 1_783_555_200,
            "periodEndTimestamp": 1_784_160_000,
            "rebateUSD": 195.0,
        }
        epoch10 = {
            "epoch": 10,
            "periodStartTimestamp": 1_784_764_800,
            "periodEndTimestamp": 1_785_369_600,
            "rebateUSD": 17.0,
        }
        epoch9 = {
            "epoch": 9,
            "periodStartTimestamp": 1_784_160_000,
            "periodEndTimestamp": 1_784_764_800,
            "rebateUSD": 211.0,
        }
        duplicate_epoch9 = dict(epoch9, rebateUSD=500.0)
        current = {
            "status": "ok",
            "chains": {
                "Berachain": {
                    "latestRebateDate": "2026-07-30",
                    "totalRebateUSD": 212.0,
                    "epochRebates": [epoch8, epoch10],
                }
            },
        }
        previous_output = {
            "borrowFeeRebates": {
                "chains": {
                    "Berachain": {"epochRebates": [epoch8, epoch9, duplicate_epoch9]}
                }
            }
        }

        merged = preserve_previous_borrow_fee_rebate_data(current, previous_output)
        chain = merged["chains"]["Berachain"]

        self.assertEqual([row["epoch"] for row in chain["epochRebates"]], [8, 10])
        self.assertEqual(chain["totalRebateUSD"], 212.0)

    def test_revenue_page_exposes_known_reset_provenance(self):
        html = (ROOT / "revenue-preview.html").read_text(encoding="utf-8")

        self.assertIn('row.borrowFeeRebateCalculationMode === "known_epoch_snapshot_reset"', html)
        self.assertIn("Published epoch snapshot reset", html)
        self.assertEqual(html.count("${rebateSourceRow}"), 2)
        self.assertIn("Published Berachain rebate totals, allocated to daily bars as an estimate.", html)
        self.assertIn("veBorrowSelectedAuditIssues", html)
        self.assertIn("Maximum uses complete official finalized eligible-market periods", html)
        self.assertIn("Estimated daily allocation", html)

    def test_current_revenue_file_has_audited_max_rebate_for_every_closed_epoch(self):
        data = json.loads((ROOT / "dolomite_revenue.json").read_text())
        rows = (
            (data.get("borrowFeeRebates") or {})
            .get("chains", {})
            .get("Berachain", {})
            .get("epochRebates", [])
        )
        missing = [
            row.get("epoch")
            for row in rows
            if row.get("rebateUSD", 0) > 0
            and (
                not isinstance(row.get("maxRebateUSD"), (int, float))
                or row.get("maxRebateUSD") <= 0
                or row.get("maxRebateMethod") != "official_finalized_borrow_interest_per_market"
                or row.get("maxRebateSource") != "dolomite-liquidity-mining-data"
            )
        ]

        self.assertEqual(missing, [])

    def test_current_revenue_file_uses_reconciled_canonical_signed_epoch_deltas(self):
        data = json.loads((ROOT / "dolomite_revenue.json").read_text())
        history = json.loads((ROOT / "veborrow_rebate_history.json").read_text())
        self.assertEqual(set(data["borrowFeeRebates"]["chains"]), {"Berachain", "Arbitrum"})
        for chain_name, canonical in history["chains"].items():
            chain = data["borrowFeeRebates"]["chains"][chain_name]
            epochs = chain["epochRebates"]
            self.assertTrue(chain["rawReconciled"])
            self.assertEqual(chain["totalsRaw"], canonical["totalsRaw"])
            self.assertEqual([row["epoch"] for row in epochs], list(range(canonical["startEpoch"], canonical["publishedEpoch"] + 1)))
            self.assertEqual(chain["authoritativePublishedEpoch"], canonical["publishedEpoch"])
            raw_totals = {}
            for row, original in zip(epochs, canonical["epochs"]):
                self.assertEqual(row["calculationMode"], "canonical_signed_delta")
                self.assertEqual(row["deltaRaw"], original["deltaRaw"])
                expected_usd = Decimal(0)
                for market in row["markets"]:
                    market_id = str(market["marketId"])
                    raw = int(market["deltaRaw"])
                    raw_totals[market_id] = raw_totals.get(market_id, 0) + raw
                    price = int(original["officialInterest"]["marketPrices"][market_id])
                    self.assertEqual(market["encodedPrice"], str(price))
                    expected_usd += Decimal(raw) * price / (Decimal(10) ** 36)
                self.assertLessEqual(abs(Decimal(str(row["rebateUSD"])) - expected_usd), Decimal("0.000001"))
                daily = [day["chains"][chain_name] for day in data["series"]
                         if row["periodStartTimestamp"] <= day["timestamp"] < row["periodEndTimestamp"]
                         and chain_name in day["chains"]]
                self.assertEqual(sum(Decimal(str(day["borrowFeeRebateUSD"])) for day in daily), Decimal(str(row["rebateUSD"])))
            self.assertEqual({key: str(value) for key, value in raw_totals.items()}, canonical["totalsRaw"])
            self.assertLessEqual(abs(Decimal(str(chain["totalRebateUSD"])) - sum(Decimal(str(row["rebateUSD"])) for row in epochs)), Decimal("0.000001"))
        for row in data["series"]:
            self.assertLessEqual(abs(Decimal(str(row["grossRevenueUSD"])) - Decimal(str(row["revenueUSD"])) - Decimal(str(row["borrowFeeRebateUSD"]))), Decimal("0.000001"))
        for field, key in (("grossRevenueUSD", "grossRevenueAllTimeUSD"), ("revenueUSD", "revenueAllTimeUSD"), ("feesUSD", "feesAllTimeUSD")):
            self.assertLessEqual(abs(sum(Decimal(str(row[field])) for row in data["series"]) - Decimal(str(data["totals"][key]))), Decimal("0.000001"))
        self.assertTrue(_dolomite_revenue_totals_valid(data))
        self.assertTrue(_dolomite_revenue_window_totals_valid(data))
        self.assertTrue(_dolomite_revenue_chain_windows_valid(data))
        self.assertTrue(_dolomite_revenue_borrow_fee_rebate_max_audits_valid(data))

    def test_validator_does_not_depend_on_liquidation_history_for_revenue(self):
        revenue_data = metric_payload(total24h=100, latest_value=100, step=2)
        fees_data = metric_payload(total24h=500, latest_value=500, step=10)
        output = build_output(revenue_data, fees_data, onchain_audit=None)

        with tempfile.TemporaryDirectory() as tmp:
            previous_cwd = os.getcwd()
            try:
                os.chdir(tmp)
                with open("dolomite_revenue.json", "w") as f:
                    json.dump(output, f)
                with open("liquidation_history.json", "w") as f:
                    json.dump({
                        "liquidationHistory": [{
                            "timestamp": START_TS + 30 * DAY_SECONDS,
                            "liquidationRewardUSD": 4.5,
                        }]
                    }, f)

                rules = {**RULES["dolomite_revenue.json"], "min_bytes": 0}
                result = ValidationResult()
                with contextlib.redirect_stdout(io.StringIO()):
                    validate_file("dolomite_revenue.json", rules, result)
            finally:
                os.chdir(previous_cwd)

        self.assertEqual(result.failed, 0)

    def test_liquidation_workflow_no_longer_refreshes_revenue(self):
        workflow = (ROOT / ".github/workflow-reference/update-liquidation-risk.yml").read_text()

        self.assertNotIn("python3 fetch_dolomite_revenue.py", workflow)
        self.assertNotIn("dolomite_revenue.json", workflow)

    def test_revenue_workflows_pass_berachain_rpc_for_rebate_netting(self):
        update_tvl = (ROOT / ".github/workflow-reference/update-tvl-data.yml").read_text()
        audit = (ROOT / ".github/workflow-reference/audit-dolomite-revenue-onchain.yml").read_text()

        for workflow in (update_tvl, audit):
            self.assertIn("python3 fetch_dolomite_revenue.py", workflow)
            self.assertIn("data/dolomite-revenue-onchain-overrides.json", workflow)
            self.assertIn("ALCHEMY_BERACHAIN_RPC", workflow)
            self.assertIn("QUICKNODE_BERACHAIN_RPC_2", workflow)
            self.assertIn("DRPC_BERACHAIN_RPC_ZEN", workflow)
            self.assertIn("ALCHEMY_BERACHAIN_RPC_2", workflow)
            self.assertIn("ALCHEMY_BERACHAIN_RPC_3", workflow)
            self.assertIn("group: dolomite-revenue-writer", workflow)
            self.assertIn("git pull --rebase -X ours origin master", workflow)
        self.assertIn("python3 fetch_veborrow_simulation.py", update_tvl)
        self.assertIn("veborrow_simulation.json", update_tvl)

    def test_metadata_outage_keeps_previous_normalized_rebate_history(self):
        previous_rebates = {
            "status": "active",
            "netting": "netted_closed_epochs",
            "source": "official-metadata",
            "dataStatus": "ok",
            "dataGeneratedAt": "2026-09-03T11:55:56Z",
            "veDoloStartTimestamp": 1779321600,
            "veDoloHoldingFactor": 5,
            "currentEpochIndex": 16,
            "currentEpochStartTimestamp": 1788393600,
            "chains": {
                "Berachain": {
                    "chainId": 80094,
                    "status": "active",
                    "startEpoch": 1,
                    "rebatePercentage": 0.1,
                    "nettingStatus": "netted_closed_epochs",
                    "totalRebateUSD": 3.5,
                    "epochRebates": [{
                        "epoch": 1,
                        "periodStartTimestamp": 1779321600,
                        "periodEndTimestamp": 1779926400,
                        "rebateUSD": 3.5,
                    }],
                },
            },
        }
        fallback_data = {
            "status": "fallback_previous_closed_epochs",
            "generatedAt": "2026-09-03T11:55:56Z",
            "chains": {
                "Berachain": {
                    "status": "fallback_previous_closed_epochs",
                    "totalRebateUSD": 3.5,
                    "epochRebates": previous_rebates["chains"]["Berachain"]["epochRebates"],
                },
            },
        }

        normalized = normalized_borrow_fee_rebate_metadata(
            None,
            fallback_data,
            previous_rebates,
        )

        self.assertEqual(normalized["status"], "active")
        self.assertEqual(normalized["dataStatus"], "fallback_previous_closed_epochs")
        self.assertEqual(normalized["chains"]["Berachain"]["totalRebateUSD"], 3.5)
        self.assertEqual(len(normalized["chains"]["Berachain"]["epochRebates"]), 1)

    def test_revenue_ui_surfaces_per_chain_audit_status(self):
        html = (ROOT / "revenue-preview.html").read_text(encoding="utf-8")

        self.assertIn("auditStatusForChain", html)
        self.assertIn("onchainAuditChains", html)
        self.assertIn('text.textContent = `Data updated · ${dataAgeLabel(revenueData.generatedAt)}`;', html)
        self.assertNotIn('text.textContent = "Updated " + dateLabel(revenueData.generatedAt);', html)
        self.assertNotIn("DeFiLlama gross + rebate netting", html)
        self.assertNotIn("onchain audit STALE", html)
        self.assertIn("Net Borrow Revenue", html)
        self.assertIn("7D Total Revenue", html)
        self.assertIn("All-Time Total Revenue", html)
        self.assertIn("net borrow + oDOLO exercised", html)
        self.assertIn("all-time net borrow + oDOLO exercised", html)
        self.assertIn("totalRevenueWindowUSD", html)
        self.assertIn("n(row.revenueUSD) + n(row.odoloUsdcUSD)", html)
        self.assertIn('id="revenueAllTime"', html)
        self.assertIn('setMetricText("revenueAllTime", usd(totalRevenueWindowUSD(0)));', html)
        self.assertNotIn("30D Total Revenue", html)
        self.assertNotIn('id="revenue30d"', html)
        self.assertNotIn('setText("revenue30d"', html)
        self.assertNotIn("rolling net protocol revenue", html)
        self.assertNotIn("net retained by protocol", html)
        self.assertIn('dolomite_revenue.json?v=revenue-20260903-official-rebate-audit', html)
        self.assertNotIn('dolomite_revenue.json?v=revenue-20260625-borrow-fee-weighted-rebate', html)
        route_html = (ROOT / "revenue/index.html").read_text(encoding="utf-8")
        self.assertIn("revenue-20261026-finalized-official-v31", route_html)
        self.assertIn("hero-value-chip-20260718-typography", route_html)
        self.assertIn("row-address-peers-20260809", route_html)
        self.assertIn('"target": "../revenue-preview.html"', route_html)
        self.assertIn("veborrow_simulation.json?v=revenue-20260903-annualized-v2", html)
        self.assertLess(
            html.index("Protocol Revenue by Chain"),
            html.index("Dolomite Revenue Over Time"),
        )
        self.assertNotIn("<th>Protocol cut</th>", html)
        self.assertNotIn("<th>% of protocol total</th>", html)
        self.assertIn("Supply payments", html)
        self.assertNotIn("Lender payments", html)
        self.assertIn('data-chain-sort="revenue"', html)
        self.assertIn('data-chain-sort="fees"', html)
        self.assertIn('data-chain-sort="supply"', html)
        self.assertIn('class="revenue-chain-sort active"', html)
        self.assertIn("function setChainSort(key)", html)
        self.assertIn("renderChainSortHeaders", html)
        self.assertIn("chainLifecycleMeta", html)
        self.assertIn("chainLifecycleStatusHtml", html)
        self.assertIn("Archived network", html)
        self.assertIn("Shutting down Jul 09", html)
        self.assertIn(".chain-status.archived", html)
        self.assertIn(".chain-status.shutting-down", html)
        self.assertIn('class="chain-status ${esc(lifecycle.className)}"', html)
        self.assertIn('${esc(audit.label)} · ${esc(target)}', html)
        self.assertIn('One-day ${esc(chain)} check only; full history not certified.', html)
        self.assertIn('<tr><td colspan="4" class="empty-state">Loading protocol revenue...</td></tr>', html)
        self.assertIn('No protocol revenue available for selected range.', html)
        self.assertIn('Protocol revenue data could not be loaded.', html)
        self.assertNotIn('<div class="num-sub">gross</div>', html)
        self.assertNotIn('<div class="num-sub">lender share</div>', html)
        self.assertNotIn('<div class="num-sub">net retained</div>', html)
        self.assertNotIn('<div class="num-sub">of protocol total</div>', html)
        self.assertNotIn('chainSub = `${abbr} · Dolomite revenue`', html)
        self.assertIn(".revenue-primary{font-family:var(--mono);font-size:14px;font-weight:900;color:#75b87b", html)
        self.assertIn('id="veBorrowPanel"', html)
        self.assertIn('id="veBorrowChart"', html)
        self.assertIn('id="veBorrowBrushWrap"', html)
        self.assertIn('data-brush-key="veBorrow"', html)
        self.assertIn('data-veborrow-mode="daily"', html)
        self.assertIn('data-veborrow-mode="cumulative"', html)
        self.assertNotIn('id="veBorrowRows"', html)
        self.assertNotIn("renderVeBorrowTable", html)
        self.assertNotIn("veborrow-table", html)
        self.assertIn("MIN_CHARTED_VEBORROW_REBATE_USD", html)
        self.assertIn("veBorrowRewardStartTimestamp", html)
        self.assertIn("veBorrowPublishedThroughTimestamp", html)
        self.assertIn("veBorrowPendingDataRow", html)
        self.assertIn("return publishedThrough <= 0 || n(row?.ts) >= publishedThrough;", html)
        self.assertIn("veborrow-chart-bar pending", html)
        self.assertIn("Pending rebate data", html)
        self.assertIn("Striped bars = pending veBorrow rebate data, not zero savings", html)
        self.assertIn("renderVeBorrowChart", html)
        self.assertIn("hasOnchainRevenueOverrideForChain", html)
        self.assertIn("isDustOnlyAuditWarn", html)
        self.assertNotIn("current-index onchain", html)
        self.assertIn("Dolomite revenue", html)
        self.assertIn("borrowFeeRebateCumulativeUSD", html)
        self.assertIn("borrowFeeRebateUSD", html)
        self.assertIn('<div class="tt-row active"><span>Borrow interest</span>', html)
        self.assertIn('<div class="tt-row"><span>Users saved</span>', html)
        self.assertIn('id="veBorrowSimToggle"', html)
        self.assertIn('id="veBorrowSimulation"', html)
        self.assertIn("renderVeBorrowSimulation", html)
        self.assertIn("veborrow_simulation.json", html)
        self.assertIn("Current veDOLO", html)
        self.assertIn("Current veDOLO saved", html)
        self.assertIn('data-veborrow-sim-mode="max"><span>Maximum rebate</span>', html)
        self.assertIn("Max rebate", html)
        self.assertIn("Utilization", html)
        self.assertIn("veBorrowMaxRebateForRows", html)
        self.assertIn("maxRebateUSD", html)
        self.assertIn("publishedSelected", html)
        self.assertIn("!veBorrowPendingDataRow(row)", html)
        self.assertIn("tooltipMaxRebate", html)
        self.assertIn("<span>Max rebate</span>", html)
        self.assertIn("pctFine(utilization)", html)
        self.assertNotIn("<span>All published</span>", html)
        self.assertIn("currentVeDoloSavedUSD", html)
        self.assertIn("renderVeBorrowSimulationMode", html)
        self.assertIn('const isVeBorrowCumulative = veBorrowChartMode === "cumulative"', html)
        self.assertIn('<div class="tt-row active"><span>Cumulative saved</span><b>${usdFull(row.borrowFeeRebateCumulativeUSD)}</b></div>', html)
        self.assertIn("isVeBorrowCumulative ? cumulativeRows", html)
        self.assertIn("Required veDOLO votes", html)
        self.assertIn("Simulation only", html)
        self.assertIn("simulate ETH + ARB + BERA", html)
        veborrow_panel = html[html.index('id="veBorrowPanel"'):html.index('id="veBorrowDiscountUsersPanel"')]
        self.assertLess(
            veborrow_panel.index('id="veBorrowSimToggle"'),
            veborrow_panel.index('class="revenue-mode-toggles veborrow-mode-toggles"'),
        )
        self.assertIn("Ethereum + Arbitrum + Berachain veBorrow Simulation", html)
        self.assertIn('const VEBORROW_SIM_CHAINS = ["Ethereum", "Arbitrum", "Berachain"]', html)
        self.assertIn("veBorrowDisplaySimulationChains", html)
        self.assertIn("activeRebateChains", html)
        self.assertIn("rebatePercentagesByChain", html)
        self.assertIn("veBorrowRebatePercentageForChain", html)
        self.assertIn("chainInterest * veBorrowRebatePercentageForChain(chain, config)", html)
        self.assertIn('displayChainLabel || "ETH + ARB + BERA"', html)
        self.assertIn("payout estimate", html)
        self.assertIn("rebate configured", html)
        self.assertIn("annualizationPeriods", html)
        self.assertIn("VEBORROW_ANNUALIZATION_PERIODS", html)
        self.assertNotIn("Berachain is active today", html)
        self.assertNotIn("Ethereum + Arbitrum veBorrow Simulation", html)
        self.assertIn("veBorrowSimulationRows", html)
        self.assertIn("requiredLockedDolo", html)
        self.assertIn("dolo_price.json", html)
        self.assertIn("veBorrowWalletPage", html)
        self.assertIn("veBorrowWalletPageSize = 10", html)
        self.assertIn('id="veBorrowDiscountUsersPanel"', html)
        self.assertIn('id="veBorrowDiscountUsersChart"', html)
        self.assertIn('id="veBorrowDiscountUsersChartTip"', html)
        self.assertIn('id="veBorrowDiscountUsersBrushWrap"', html)
        self.assertIn('id="veBorrowDiscountUsersBrushSvg"', html)
        self.assertIn('data-brush-key="veBorrowDiscountUsers"', html)
        self.assertIn("renderVeBorrowDiscountUsersChart", html)
        self.assertIn("renderVeBorrowDiscountUsersBrush", html)
        self.assertIn("veBorrowDiscountDailyRows", html)
        self.assertIn("discountUserVoteWeight", html)
        self.assertIn("Discount vote weight", html)
        self.assertNotIn('data-veborrow-discount-mode', html)
        self.assertNotIn("veBorrowDiscountUsersMode", html)
        self.assertNotIn("setVeBorrowDiscountUsersMode", html)
        self.assertNotIn("Cumulative wallet-days", html)
        self.assertNotIn("cumulative wallet-days", html)
        self.assertIn('document.querySelectorAll("[data-veborrow-mode]")', html)
        self.assertIn("discountUserCount", html)
        self.assertIn("Current discount", html)
        self.assertIn("Estimate from current debt and vote weight applied to historical daily interest; not historical recipients or claimable balances.", html)
        self.assertIn("Berachain rebate configuration", html)
        self.assertIn('id="veBorrowCurrentWalletsPanel"', html)
        self.assertIn("renderVeBorrowWalletPager", html)
        self.assertIn("goVeBorrowWalletPage", html)
        self.assertIn('id="veBorrowWalletPager"', html)
        self.assertIn('id="veBorrowWalletInfo"', html)
        self.assertIn('id="veBorrowWalletCount"', html)
        self.assertIn("renderVeBorrowCurrentWalletTable", html)
        self.assertIn("veborrow-wallet-card-head", html)
        self.assertIn("veborrow-wallet-foot", html)
        self.assertIn("veborrow-wallet-table-wrap", html)
        self.assertIn("veborrow-wallet-panel", html)
        self.assertIn("veborrow-wallet-table", html)
        self.assertIn("veborrow-wallet-spacer-row", html)
        self.assertIn('<section class="veborrow-wallet-panel" id="veBorrowCurrentWalletsPanel">', html)
        self.assertIn('</section>\n\n  <section class="veborrow-wallet-panel" id="veBorrowCurrentWalletsPanel">', html)
        self.assertIn('<table class="veborrow-wallet-table">', html)
        self.assertNotIn('<table class="revenue-table veborrow-wallet-table">', html)

        self.assertIn(".veborrow-wallet-table tbody tr:nth-child(even) td{background:transparent}", html)
        self.assertNotIn('id="veBorrowSimulationWallets"', html)
        simulation_start = html.index('id="veBorrowSimulation"')
        wallet_panel_start = html.index('id="veBorrowCurrentWalletsPanel"')
        self.assertLess(simulation_start, wallet_panel_start)
        self.assertLess(html.index("</section>", simulation_start), wallet_panel_start)
        simulation_markup = html[simulation_start:wallet_panel_start]
        self.assertNotIn("Top users saved with current veDOLO", simulation_markup)
        address_header_index = html.index('data-veborrow-wallet-sort="address"')
        borrow_header_index = html.index('data-veborrow-wallet-sort="borrowInterest"')
        self.assertLess(address_header_index, borrow_header_index)
        self.assertIn("veBorrowWalletSortKey", html)
        self.assertIn("sortVeBorrowWallets", html)
        self.assertNotIn('data-veborrow-wallet-sort="chain"', html)
        self.assertIn("data-veborrow-wallet-sort=\"address\"", html)
        self.assertIn("data-veborrow-wallet-sort=\"borrowInterest\"", html)
        self.assertIn("data-veborrow-wallet-sort=\"vedolo\"", html)
        self.assertIn("data-veborrow-wallet-sort=\"saved\"", html)
        self.assertIn("data-veborrow-wallet-sort=\"missing\"", html)
        self.assertIn('<td colspan="5" class="empty-state">No wallets match selected filters.</td>', html)
        self.assertNotIn('<span class="veborrow-metric-sub">selected range</span>', html)
        self.assertNotIn("ETH max", html)
        self.assertNotIn("all eligible chains", html)
        self.assertIn("https://debank.com/profile/", html)
        self.assertIn("copyVeBorrowAddress", html)
        self.assertIn("addr-cell", html)
        self.assertIn("addr-line top", html)
        self.assertIn("addr-mono addr-tooltip-wrap", html)
        self.assertIn("addr-copy", html)
        self.assertIn("addr-debank", html)
        self.assertIn("dolo-address-labels.js?v=dolo-labels-20260828-watch-audit", html)
        self.assertIn("VEBORROW_WALLET_LABELS", html)
        self.assertIn("veBorrowWalletDisplayName", html)
        self.assertIn("window.resolveDoloWalletIdentity", html)
        self.assertIn('identity.known ? String(identity.label) : "Wallet"', html)
        self.assertIn("generic: !identity.known", html)
        self.assertIn('displayName.generic ? " addr-generic" : ""', html)
        self.assertIn('display.generic ? String(row.address || "") : display.name', html)
        self.assertNotIn("VEBORROW_WALLET_TYPE_GENERIC", html)
        self.assertNotIn("type-tag ${tagClass}", html)
        self.assertNotIn(".veborrow-wallet-table .type-tag.type-veborrow", html)
        self.assertNotIn(".veborrow-wallet-table .type-tag.type-borrower", html)
        self.assertNotIn("copy-addr-icon", html)
        self.assertNotIn("debank-icon", html)
        self.assertIn("encodeURIComponent(address)", html)
        self.assertNotIn("veborrow-wallet-address-name", html)
        self.assertNotIn("Current veDOLO saver", html)
        self.assertIn('class="pg-btn" type="button" data-veborrow-wallet-page="first"', html)
        self.assertIn('<span class="pg-current">${veBorrowWalletPage} <span class="pg-sep">/</span> ${pages}</span>', html)
        self.assertIn('id="veBorrowWalletSearch"', html)
        self.assertIn("Search address...", html)
        self.assertIn('id="veBorrowWalletNetworkControl"', html)
        self.assertIn('id="veBorrowWalletNetworkButton"', html)
        self.assertIn('id="veBorrowWalletNetworkMenu"', html)
        self.assertIn('{ key: "all", name: "All Chains" }', html)
        self.assertIn('data-veborrow-wallet-chain="${esc(chain.key)}"', html)
        self.assertIn("veBorrowWalletDefaultChainKeys", html)
        self.assertIn("veBorrowWalletSelectedChains", html)
        self.assertIn("setVeBorrowWalletSelectedChains", html)
        self.assertIn("toggleVeBorrowWalletNetworkMenu", html)
        self.assertIn("syncVeBorrowWalletNetworkDropdown", html)
        self.assertIn('const VEBORROW_WALLET_CHAIN_ORDER = ["ethereum", "berachain", "arbitrum"]', html)
        self.assertNotIn('lifecycle: "archived"', html)
        self.assertNotIn('lifecycle: "shuttingDown"', html)
        self.assertNotIn("veBorrowWalletAvailableChainKeys", html)
        self.assertIn("veBorrowWalletSearchQuery", html)
        self.assertIn("filterVeBorrowWallets", html)
        self.assertIn("clearVeBorrowWalletSearch", html)
        self.assertIn("veBorrowWalletSearchQuery = input.value", html)
        self.assertIn("veBorrowWalletDisplayName(row).name", html)
        self.assertIn("rowChains.has(chainKey)", html)
        self.assertIn('event.target.closest(".veborrow-wallet-chain-dd")', html)
        self.assertIn("veBorrowWalletAriaSort", html)
        self.assertIn("veBorrowWalletThClass", html)
        self.assertNotIn('aria-sort="${veBorrowWalletAriaSort("chain")}"', html)
        borrow_interest_index = html.index('<div class="tt-row active"><span>Borrow interest</span>')
        user_saved_index = html.index('<div class="tt-row"><span>Users saved</span>')
        cumulative_index = html.index('<div class="tt-row"><span>Cumulative saved</span>')
        self.assertLess(borrow_interest_index, user_saved_index)
        self.assertLess(user_saved_index, cumulative_index)
        self.assertNotIn("Net Berachain revenue", html)

    def test_veborrow_threshold_annualizes_any_selected_range(self):
        script = r'''
const assert = require("assert");
const fs = require("fs");
const source = fs.readFileSync("revenue-preview.html", "utf8");
const start = source.indexOf("function veBorrowClaimPeriodScale");
const end = source.indexOf("function veBorrowSelectedBorrowInterestByChain", start);
if (start < 0 || end < 0) throw new Error("Missing veBorrowClaimPeriodScale source");
const fn = source.slice(start, end);
const result = new Function(`
  const VEBORROW_CLAIM_PERIOD_DAYS = 7;
  function n(value) { return Number(value) || 0; }
  ${fn}
  return [veBorrowClaimPeriodScale(1), veBorrowClaimPeriodScale(7), veBorrowClaimPeriodScale(14)];
`)();
assert.deepStrictEqual(result, [7, 1, 0.5]);
'''
        subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_current_vedolo_wallet_filter_uses_active_chains_and_opens_without_chart_render(self):
        script = r'''
const assert = require("assert");
const fs = require("fs");
const source = fs.readFileSync("revenue-preview.html", "utf8");

function between(start, end) {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  if (from < 0 || to < 0) throw new Error(`Missing production source boundary: ${start} -> ${end}`);
  return source.slice(from, to);
}

const chainConstants = between(
  "const VEBORROW_WALLET_CHAIN_ORDER",
  "const VEBORROW_WALLET_LABELS",
);
const chainFunctions = between(
  "function normalizeVeBorrowWalletChainKey",
  "function veBorrowWalletChainSelectionIsDefault",
);
const chainKeys = new Function(`
  ${chainConstants}
  ${chainFunctions}
  return veBorrowWalletFilterChains([]).map(chain => chain.key);
`)();
assert.deepStrictEqual(chainKeys, ["ethereum", "berachain", "arbitrum"]);

const toggleFunction = between(
  "function toggleVeBorrowWalletNetworkMenu",
  "window.toggleVeBorrowWalletNetworkMenu",
);
const toggleResult = new Function(`
  let veBorrowWalletNetworkOpen = false;
  let chartRenderCount = 0;
  let dropdownSyncCount = 0;
  function renderVeBorrowChart() { chartRenderCount += 1; }
  function syncVeBorrowWalletNetworkDropdown() { dropdownSyncCount += 1; }
  ${toggleFunction}
  toggleVeBorrowWalletNetworkMenu({ stopPropagation() {} });
  return { veBorrowWalletNetworkOpen, chartRenderCount, dropdownSyncCount };
`)();
assert.deepStrictEqual(toggleResult, {
  veBorrowWalletNetworkOpen: true,
  chartRenderCount: 0,
  dropdownSyncCount: 1,
});
'''
        subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_current_vedolo_wallet_sort_rerenders_only_cached_table_rows(self):
        script = r'''
const assert = require("assert");
const fs = require("fs");
const source = fs.readFileSync("revenue-preview.html", "utf8");

function between(start, end) {
  const from = source.indexOf(start);
  const to = source.indexOf(end, from);
  if (from < 0 || to < 0) throw new Error(`Missing production source boundary: ${start} -> ${end}`);
  return source.slice(from, to);
}

const sortFunctions = between(
  "const veBorrowWalletAddressCollator",
  "window.setVeBorrowWalletSort",
);
const result = new Function(`
  function n(value) { return Number(value) || 0; }
  let displayNameCalls = 0;
  function veBorrowWalletDisplayName(row) {
    displayNameCalls += 1;
    return { name: row.label || "Wallet" };
  }
  let veBorrowWalletSortKey = "saved";
  let veBorrowWalletSortDesc = true;
  let veBorrowWalletPage = 4;
  const veBorrowWalletRowsCache = [
    { address: "0xbbb", label: "Beta", currentVeDoloSavedUSD: 2 },
    { address: "0xaaa", label: "Alpha", currentVeDoloSavedUSD: 1 },
    { address: "0xccc", label: "Alpha", currentVeDoloSavedUSD: 3 },
  ];
  let chartRenderCount = 0;
  let tableRenderCount = 0;
  let renderedRows = null;
  function renderVeBorrowChart() { chartRenderCount += 1; }
  function renderVeBorrowCurrentWalletTable(rows) {
    tableRenderCount += 1;
    renderedRows = rows;
  }
  ${sortFunctions}
  setVeBorrowWalletSort("address");
  const firstOrder = sortVeBorrowWallets(veBorrowWalletRowsCache).map(row => row.address);
  sortVeBorrowWallets(veBorrowWalletRowsCache);
  return {
    chartRenderCount,
    tableRenderCount,
    renderedRows,
    firstOrder,
    displayNameCalls,
    page: veBorrowWalletPage,
  };
`)();

assert.strictEqual(result.chartRenderCount, 0);
assert.strictEqual(result.tableRenderCount, 1);
assert.strictEqual(result.renderedRows.length, 3);
assert.deepStrictEqual(result.firstOrder, ["0xaaa", "0xccc", "0xbbb"]);
assert.strictEqual(result.displayNameCalls, 3);
assert.strictEqual(result.page, 1);
'''
        subprocess.run(
            ["node", "-e", script],
            cwd=ROOT,
            check=True,
            capture_output=True,
            text=True,
        )

    def test_revenue_panel_headers_use_the_holders_table_divider(self):
        html = (ROOT / "revenue-preview.html").read_text(encoding="utf-8")

        self.assertEqual(html.count('class="panel-head revenue-section-head'), 5)
        self.assertEqual(html.count('class="revenue-section-primary"'), 5)
        self.assertEqual(html.count('class="revenue-section-copy"'), 5)
        self.assertEqual(html.count('class="revenue-section-title-line"'), 5)
        self.assertEqual(
            html.count('class="revenue-section-secondary revenue-section-tools"'),
            4,
        )
        self.assertEqual(html.count(" data-revenue-updated>"), 5)
        self.assertRegex(
            html,
            r'<div class="panel-title">Current discount · modeled</div>\s*<div class="veborrow-discount-meta" id="veBorrowDiscountUsersMeta">',
        )
        self.assertNotIn('<div class="panel-title">Current discount users</div>', html)
        self.assertIn(
            '${Math.round(latestDaily).toLocaleString("en-US")} Berachain wallets · ${model.length.toLocaleString("en-US")}D',
            html,
        )
        self.assertNotIn(
            '${Math.round(latestDaily).toLocaleString("en-US")} Berachain wallets · ${model.length.toLocaleString("en-US")}D range',
            html,
        )
        self.assertEqual(
            html.count(r'pattern="\d{1,2}(?:\.|/|-)\d{1,2}(?:\.|/|-)\d{4}"'),
            2,
        )
        self.assertNotIn(r'pattern="\d{1,2}[./-]\d{1,2}[./-]\d{4}"', html)
        self.assertIn(
            'document.querySelectorAll("[data-revenue-updated]")',
            html,
        )
        self.assertIn(
            "Data updated · ${dataAgeLabel(revenueData.generatedAt)}",
            html,
        )

    def test_protocol_revenue_chain_range_uses_borrow_interest_brush_only(self):
        html = (ROOT / "revenue-preview.html").read_text(encoding="utf-8")

        self.assertIn("let chainRangeBrushKey = BORROW_INTEREST_CHART_KEY;", html)
        self.assertNotIn("let chainRangeBrushKey = STREAMS_CHART_KEY;", html)
        self.assertIn("if (key === BORROW_INTEREST_CHART_KEY) chainRangeBrushKey = key;", html)
        self.assertNotIn("if (key !== VEBORROW_CHART_KEY) chainRangeBrushKey = key;", html)

    def test_protocol_revenue_column_has_no_inline_share_chart(self):
        html = (ROOT / "revenue-preview.html").read_text(encoding="utf-8")

        self.assertNotIn("revenue-share-track", html)
        self.assertNotIn("shareWidth", html)
        self.assertIn(
            '<td class="revenue-col"><div class="revenue-col-inner"><div class="revenue-primary">${usdFull(row.revenueUSD)}</div></div></td>',
            html,
        )


if __name__ == "__main__":
    unittest.main()


