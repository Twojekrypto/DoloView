import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from scripts import check_pages_delivery as delivery


class PagesDeliveryTests(unittest.TestCase):
    def test_refuses_empty_files_even_when_nested(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / '.nojekyll').touch()
            (root / 'data').mkdir()
            (root / 'data/empty.json').touch()
            with self.assertRaisesRegex(ValueError, 'Empty staged'):
                delivery.sizes(root)
            (root / 'data/empty.json').write_bytes(b'{}')
            with self.assertRaisesRegex(ValueError, 'Missing required'):
                delivery.sizes(root)

    @patch.object(delivery.time, 'sleep')
    def test_matching_marker_is_insufficient_for_zero_byte_success(self, sleep):
        def probe(req, **kwargs):
            if req.method == 'GET':
                return io.BytesIO(b'{"run":"1"}')
            response = io.BytesIO()
            response.status = 200
            response.headers = {'Content-Length': str(size)}
            return response
        with patch.object(delivery, 'urlopen', side_effect=probe):
            for size in (0, 7, 8):
                self.assertEqual(delivery.check({'sample.json':8}, {'run':'1'}), size == 8)
            self.assertFalse(delivery.check({'sample.json':8}, {'run':'2'}))

    @patch.object(delivery.time, 'sleep')
    def test_delayed_marker_must_be_current_both_before_and_after_the_file_checks(self, sleep):
        def probe(req, **kwargs):
            if req.method == 'GET':
                return io.BytesIO(next(markers))
            response = io.BytesIO()
            response.status = 200
            response.headers = {'Content-Length': '8'}
            return response
        old, expected = b'{"run":"0"}', b'{"run":"1"}'
        with patch.object(delivery, 'urlopen', side_effect=probe):
            markers = iter([old] * 5 + [expected] * 10)
            self.assertTrue(delivery.check({'sample.json': 8}, {'run':'1'}))
            markers = iter([expected] + [old] * 20)
            self.assertFalse(delivery.check({'sample.json': 8}, {'run':'1'}))
