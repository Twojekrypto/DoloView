import os
import unittest
from unittest.mock import patch

from scripts import earn_berachain_rpc as rpc
from scripts.refresh_earn_berachain import ArchiveReader


class BerachainArchiveTest(unittest.TestCase):
    def test_retries_temporary_transaction_error_but_never_turns_it_into_empty_logs(self):
        with patch.object(rpc.connections, 'http', create=True) as http, patch.object(rpc.time, 'sleep'):
            response = http.post.return_value
            response.status_code = 200
            temporary = {'error': {'code': -32603, 'message': 'failed to initialize a transaction: unexpected internal error (-30779)'}}
            response.json.side_effect = [temporary, {'result': [{'blockNumber': '0x1'}]}]
            self.assertEqual(rpc.call('https://example.test', 'eth_getLogs', []), [{'blockNumber': '0x1'}])
            response.json.side_effect = [temporary] * 5
            with self.assertRaisesRegex(RuntimeError, 'internal error'):
                rpc.call('https://example.test', 'eth_getLogs', [])
            self.assertEqual(http.post.call_count, 4)
            self.assertEqual(http.close.call_count, 3)

    def test_alternate_uses_disjoint_100_block_reads_and_rejects_removed_events(self):
        requests = []
        def read(url, method, params):
            query = params[0]
            requests.append((int(query['fromBlock'],16), int(query['toBlock'],16)))
            return []
        with patch.object(rpc,'call',side_effect=read), patch.object(rpc.time,'sleep'):
            self.assertEqual(rpc.alternate_logs(101,301),[])
        self.assertEqual(requests,[(101,200),(201,300),(301,301)])
        invalid = dict(blockNumber=hex(101),address=rpc.CHAINS['berachain']['margin'],removed=True)
        with patch.object(rpc,'call',return_value=[invalid]), self.assertRaisesRegex(ValueError,'Invalid'):
            rpc.alternate_logs(101,101)

    def test_incomplete_archive_is_rejected_even_with_a_valid_chain_id(self):
        def read(url, method, params):
            if method == 'eth_chainId':
                return hex(80094)
            self.assertEqual(method, 'eth_getLogs')
            return []
        with patch.object(rpc,'call',side_effect=read), self.assertRaisesRegex(ValueError,'0/151'):
            rpc.verify('https://example.test')

    def test_private_rpc_checks_each_active_window_and_quiet_ranges(self):
        reader = object.__new__(ArchiveReader)
        reader.pool = type('Pool', (), {'map':staticmethod(map)})
        reader.url = 'private'
        rows = [dict(blockNumber=hex(111),blockHash='a',transactionIndex='0x0',
                     transactionHash='b',logIndex='0x1',topics=['c'],data='d')]
        private = []
        def read(source, lo, hi):
            if source == 'private':
                private.append((lo,hi))
            return [r for r in rows if lo<=int(r['blockNumber'],16)<=hi]
        reader.read = read
        with patch('scripts.refresh_earn_berachain.time.sleep'):
            self.assertEqual(reader.logs(101,1102),rows)
        self.assertEqual(private,[(101,110),(111,120),(1101,1102)])

    def test_mismatching_log_contents_are_rejected(self):
        from scripts.refresh_earn_berachain import log_signature
        row = dict(blockNumber='0x1',blockHash='a',transactionIndex='0x0',transactionHash='b',
                   logIndex='0x1',topics=['c'],data='0x00')
        self.assertNotEqual(log_signature([row]),log_signature([{**row,'data':'0x01'}]))

    def test_rate_limited_private_reader_uses_an_independent_verified_control(self):
        from scripts import refresh_earn_berachain as bera
        pool = type('Pool', (), {'map':staticmethod(map)})
        with patch.object(bera,'verify',side_effect=[rpc.RpcUnavailable(),10]) as check, \
                patch.object(bera,'call',return_value='0xff'), patch.object(bera.time,'sleep'):
            reader = ArchiveReader('https://primary.invalid', pool)
            self.assertEqual(reader.head, 255)
            self.assertEqual(reader.url, bera.CONTROL)
            self.assertEqual([x.args[0] for x in check.call_args_list], ['https://primary.invalid',bera.CONTROL])
            with patch.object(reader,'read',return_value=[]) as read:
                self.assertEqual(reader.logs(12,21),[])
                self.assertEqual(len({x.args[0] for x in read.call_args_list}),3)

    def test_invalid_fingerprint_must_not_trigger_fallback(self):
        from scripts import refresh_earn_berachain as bera
        with patch.object(bera,'verify',side_effect=ValueError('bad fingerprint')) as check:
            with self.assertRaisesRegex(ValueError,'fingerprint'):
                ArchiveReader('https://primary.invalid',None)
            self.assertEqual(check.call_count,1)

    def test_busy_while_reading_retries_the_same_control_window_and_detects_a_missing_log(self):
        from scripts import refresh_earn_berachain as bera
        pool = type('Pool', (), {'map':staticmethod(map)})
        with patch.object(bera,'verify'), patch.object(bera,'call',return_value='0xff'), patch.object(bera.time,'sleep'):
            reader = ArchiveReader('https://primary.invalid',pool)
            row = dict(blockNumber=hex(111),blockHash='a',transactionIndex='0x0',
                       transactionHash='b',logIndex='0x1',topics=['c'],data='d')
            with patch.object(reader,'read',side_effect=[[row],[row],[],rpc.RpcUnavailable(),[]]) as read:
                with self.assertRaisesRegex(ValueError,'disagrees'):
                    reader.logs(101,121)
                self.assertEqual(read.call_args.args,(bera.CONTROL,111,120))

    def test_supports_both_the_url_and_key_formats(self):
        key = 'x'*32
        url = 'https://berachain-mainnet.g.alchemy.com/v2/'+key
        for value in (url,key):
            with patch.dict(os.environ, {'ALCHEMY_BERACHAIN_RPC':value}):
                self.assertEqual(rpc.endpoint(),url)

    def test_wrong_chain_stops_before_reading_any_events(self):
        with patch.object(rpc,'call',return_value='0x1') as read, self.assertRaisesRegex(ValueError,'wrong chain'):
            rpc.verify('https://example.test')
        self.assertEqual(read.call_count,1)
