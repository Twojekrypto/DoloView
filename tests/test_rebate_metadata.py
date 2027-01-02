import hashlib
from io import BytesIO
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

import fetch_veborrow_rebate_history as history
import fetch_veborrow_simulation as simulation


RAW = b'{"metadata": {"currentEpochIndex":33,"allChainRebateInfo":{"42161":{},"80094":{}}}}'


def failed(code):
    return HTTPError(history.METADATA_URL, code, "temporary", {}, None)


class MetadataTests(unittest.TestCase):
    def test_history_recovers_after_three_http_500s_and_preserves_wire_hash(self):
        # A three-second outage exhausted the old retry window.
        with patch.object(time, "sleep"), patch("urllib.request.urlopen", side_effect=[
                failed(500), failed(500), failed(500), BytesIO(RAW)]):
            body, digest = history.read_json(history.METADATA_URL)
        self.assertEqual(body["metadata"]["currentEpochIndex"], 33)
        self.assertEqual(digest, hashlib.sha256(RAW).hexdigest())

    def test_simulation_recovers_from_a_sustained_outage(self):
        with patch.object(time, "sleep"), patch("urllib.request.urlopen", side_effect=[
                failed(503), failed(500), failed(429), TimeoutError(), BytesIO(RAW)]):
            self.assertEqual(simulation.fetch_rebate_metadata()["currentEpochIndex"], 33)

    def test_http_403_and_empty_metadata_cannot_become_default_rates(self):
        for response, error in [(failed(403), HTTPError), (BytesIO(b'{"metadata":{}}'), ValueError)]:
            with self.subTest(error=error), patch.object(time, "sleep"), \
                    patch("urllib.request.urlopen", side_effect=[response]), self.assertRaises(error):
                simulation.fetch_rebate_metadata()

    def test_outage_without_recovery_propagates_error(self):
        with patch.object(time, "sleep"), patch("urllib.request.urlopen", side_effect=[failed(500) for _ in range(10)]), \
                self.assertRaises(HTTPError):
            simulation.fetch_rebate_metadata()

    def test_revenue_uses_the_same_recovered_official_metadata(self):
        import fetch_dolomite_revenue as revenue
        with patch.object(time, "sleep"), \
                patch("urllib.request.urlopen", side_effect=[failed(500), BytesIO(RAW)]):
            self.assertEqual(revenue.fetch_borrow_fee_rebate_metadata()["currentEpochIndex"], 33)
