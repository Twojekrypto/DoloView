import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import recovery_supply_apr as apr


class SupplyAprPublicationTests(unittest.TestCase):
    def setUp(self):
        self.payload = {
            'schemaVersion': 2, 'chain': 'ethereum', 'source': 'official-dolomite-subgraph',
            'points': [{'blockNumber': i, 'timestamp': i * 86400, 'sourceTimestamp': i * 86400 - 1,
                        'rates': {'token': '0'}, 'markets': {'token': {'supply':'1','debt':'0'}}}
                       for i in range(1, 201)]}

    def test_require_complete_daily_data_and_block_evidence(self):
        check = lambda: apr.last_day(json.dumps(self.payload).encode(), 'ethereum')
        self.assertEqual(check(), 200 * 86400)
        for key, invalid in [('blockNumber', 0), ('sourceTimestamp', 3*86400), ('rates', {}),
                             ('markets', {}), ('timestamp', 86400)]:
            with patch.dict(self.payload['points'][1], {key: invalid}), self.assertRaises(ValueError):
                check()
        self.payload['points'].pop(1)
        with self.assertRaises(ValueError):
            check()

    def test_reuses_complete_day_and_retains_prior_on_incomplete_refresh(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            data = json.dumps(self.payload).encode()
            with patch.object(apr, 'previous_file', return_value=data), patch.object(apr, 'generate_chain') as generate:
                self.assertTrue(apr.stage_chain('ethereum', root, 200*86400+30))
                generate.assert_not_called()
                generate.return_value = {'unresolved': [201*86400]}
                self.assertFalse(apr.stage_chain('ethereum', root, 201*86400+30))
                self.assertEqual((root/'data/supply-apr/ethereum.json').read_bytes(), data)
