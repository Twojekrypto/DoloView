import os
import tempfile
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

from fetch_borrow_position_pnl import Source, RpcRevert


class ArbitrumReads(unittest.TestCase):
    def setUp(self):
        cache = tempfile.TemporaryDirectory()
        self.addCleanup(cache.cleanup)
        self.source = Source('arbitrum', cache.name)
        self.header = {'number': 42, 'hash': '0xpin'}

    def test_bulk_logs_and_historical_state_have_separate_verified_sources(self):
        requests = []
        def read(url, data, anchor=None):
            method = data['method']
            requests.append((url, method, anchor))
            if method == 'eth_getBlockByNumber':
                return {'result': {'number': '0x2a', 'hash': '0xpin'}}
            if method == 'eth_chainId':
                return {'result': hex(42161)}
            return {'result': [] if method == 'eth_getLogs' else '0x1234'}
        with patch.object(self.source, 'request', side_effect=read):
            self.source.rpc('eth_getLogs', [{}], '0xpin')
            for _ in range(2):
                self.assertEqual(self.source.call('00', self.header), '0x1234')
            self.assertEqual(self.source.rpc('eth_getCode', ['0x0', '0x2a'], '0xpin'), '0x1234')
        self.assertEqual(requests[0][0], 'https://arb1.arbitrum.io/rpc')
        self.assertNotEqual(requests[0][0], requests[-1][0])
        self.assertEqual([x[1] for x in requests[1:]], ['eth_chainId', 'eth_getBlockByNumber', 'eth_call', 'eth_call', 'eth_getCode'])
        self.assertEqual(requests[-1][-1], '0xpin')

    def test_wrong_chain_or_wrong_hash_aborts_before_state_read(self):
        for responses in [[{'result':'0x1'}], [{'result':hex(42161)}, {'result':{'number':'0x2a','hash':'0xwrong'}}]]:
            with patch.object(self.source, 'request', side_effect=responses) as read:
                with self.assertRaises(ValueError):
                    self.source.call('00', self.header)
                self.assertEqual(read.call_count, len(responses))

    def test_switch_on_transport_failure_but_keep_the_original_revert(self):
        busy = HTTPError('',429,'Busy',{},None)
        responses = [busy, {'result':hex(42161)}, {'result':{'number':'0x2a','hash':'0xpin'}},
                     {'error':{'code':3, 'message':'execution reverted: expired'}}]
        with patch.object(self.source, 'request', side_effect=responses) as read:
            with self.assertRaises(RpcRevert):
                self.source.call('00', self.header)
            self.assertNotEqual(read.call_args_list[0].args[0], read.call_args_list[1].args[0])
            self.assertEqual(read.call_count, 4)

    def test_configured_endpoint_is_respected(self):
        with patch.dict(os.environ, BORROW_PNL_ARBITRUM_RPC='https://configured.invalid'), tempfile.TemporaryDirectory() as root:
            source = Source('arbitrum', root)
            with patch.object(source,'request',return_value={'result':'0x1234'}) as read:
                self.assertEqual(source.call('00', self.header), '0x1234')
                self.assertEqual(read.call_args.args[0], 'https://configured.invalid')
