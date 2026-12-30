import json
import tempfile
import unittest
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

import generate_dolo_liquidity as lp
import validate_data
from scripts.data_artifact_store import StorageError, validate_payload
from tests.test_validate_dolo_liquidity import valid_payload

ROOT = Path(__file__).resolve().parents[1]


class LiquidityCoverage(unittest.TestCase):
    def test_exact_migration_only(self):
        data = valid_payload()
        validate_payload(json.dumps(data).encode(), "current")
        data["pools"] = [pool for pool in data["pools"] if pool["priority"] < 13]
        data["sources"] = [r for r in data["sources"] if r["chainKey"] != "arbitrum"]
        legacy = json.dumps(data).encode()
        validate_payload(legacy, "resume")
        with self.assertRaises(StorageError):
            validate_payload(legacy, "current")
        data["pools"].pop()
        with self.assertRaises(StorageError):
            validate_payload(json.dumps(data).encode(), "resume")

    def test_arbitrum_registry_contains_factory_pool_from_creation(self):
        registry = lp.load_registry(ROOT / "data/dolo-liquidity-pools.json")
        arb = registry["chains"]["arbitrum"]
        self.assertEqual(lp.LP_CHAIN_KEYS[arb["chainId"]], "arbitrum")
        self.assertEqual(arb["discoveryStartBlock"], 533704263)
        self.assertIn(("arbitrum", "uniswap-v3", "0x40da0be585bc31c8a72b60463b91a271f9f4f351"),
                      validate_data.DOLO_LIQUIDITY_POOLS)

    def test_active_liquidity_rejects_missing_position(self):
        pool = {"chainKey":"arbitrum", "identifier":"pool", "checkActiveLiquidity":True}
        positions = {1:dict(tickLower=-10, tickUpper=0, liquidity=8),
                     2:dict(tickLower=0, tickUpper=10, liquidity=20)}
        with patch.object(lp, "_eth_call", return_value=(20,)):
            lp._verify_v3_active(pool, {"currentTick":0}, positions)
            positions.pop(2)
            with self.assertRaises(RuntimeError):
                lp._verify_v3_active(pool, {"currentTick":0}, positions)

    def test_quote_has_to_match_chain_and_contract_not_symbol_or_pool_tvl(self):
        now = datetime.now(timezone.utc)
        addr = "0x8d0d000ee44948fc98c9b98a4fa4921476f08b0d"
        src = dict(generatedAt=now.isoformat(), rows=[dict(addr=addr, chain="ethereum", price=0.998)])
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "assets_live.json"
            p.write_text(json.dumps(src))
            prices = lp._asset_prices(p, now)
            self.assertEqual(lp._asset_prices(p, now + timedelta(hours=5)), {})
        result = dict(token0=lp.DOLO_ADDRESS, token1=addr, activePositions=[{}])
        pool = dict(chainKey="ethereum", pair="DOLO/USD1", liquidityUsd=None, requireMarketPrice=True)
        meta = lp._apply_pool_prices(pool, result, prices, Decimal("0.015"))
        self.assertEqual(meta["pairedPriceUsd"], 0.998)
        self.assertIsNone(meta["liquidityUsd"])
        with self.assertRaises(ValueError):
            lp._apply_pool_prices(dict(pool,chainKey="arbitrum"),result,prices,Decimal("0.015"))
        with self.assertRaises(ValueError):
            lp._apply_pool_prices(dict(pool,pairedToken=lp.DOLO_ADDRESS),result,prices,Decimal("0.015"))
