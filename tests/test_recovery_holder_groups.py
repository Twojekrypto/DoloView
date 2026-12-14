import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from scripts import recovery_token_feeds as feeds


class HolderDetailsTests(unittest.TestCase):
    def setUp(self):
        self.stamp = '2026-12-14T07:00:00Z'
        self.flow = {'timestamp': self.stamp, 'holder_bucket_history': [{'key': 'now', 'timestamp': self.stamp}]}
        row = {'address': '0x' + 'a'*40, 'liquid': 200001, 'balance_bera': 200001,
               'label': 'not required', 'safe': True, 'type': 'unneeded'}
        view = {'holders': {'whales': [row]}}
        self.history = {'timestamp': self.stamp, 'holder_wallet_history': {
            'now': {'timestamp': self.stamp, 'liquid': view, 'total_exposure': view, 'total_exposure_with_vedolo': view},
        }}

    def test_only_chart_fields_are_included_and_rows_are_shared(self):
        result = json.loads(feeds.holder_groups(self.flow, self.history))
        self.assertEqual(len(result['rows']), 1)
        self.assertEqual(set(result['rows'][0]), {'address', 'liquid', 'balance_bera'})
        point = result['holder_wallet_history']['now']
        self.assertNotIn('liquid', point)
        self.assertEqual(point['total_exposure']['holders']['whales'], [0])

    def test_rejects_mismatched_days_and_revisions(self):
        self.history['timestamp'] = 'wrong'
        with self.assertRaises(ValueError):
            feeds.holder_groups(self.flow, self.history)
        self.history['timestamp'] = self.stamp
        self.history['holder_wallet_history']['now']['timestamp'] = 'wrong'
        with self.assertRaises(ValueError):
            feeds.holder_groups(self.flow, self.history)

    def test_publish_details_in_sync_and_do_not_mix_revisions(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, 'w') as archive:
            archive.writestr('dolo_flows.json', json.dumps(self.flow))
            archive.writestr(feeds.HOLDER_GROUPS, feeds.holder_groups(self.flow, self.history))
        with tempfile.TemporaryDirectory() as work:
            folder = Path(work)
            bundle = folder / 'bundle.zip'
            bundle.write_bytes(data.getvalue())
            with patch.object(feeds, 'get_previous', return_value={'dolo_flows.json': b'{}'}), patch.object(feeds, 'validate'):
                feeds.stage('dolo-flows', bundle, folder)
            group = (folder / feeds.HOLDER_GROUPS).read_bytes()
            self.assertEqual(json.loads(group)['timestamp'], self.stamp)
            with patch.object(feeds, 'get_previous', return_value={'dolo_flows.json': b'{"timestamp":"different"}'}), patch.object(feeds, 'previous_file', return_value=group):
                feeds.stage('dolo-flows', folder / 'none.zip', folder / 'second')
            self.assertFalse((folder/'second'/feeds.HOLDER_GROUPS).exists())
