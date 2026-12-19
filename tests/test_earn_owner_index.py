from contextlib import redirect_stdout
import hashlib
from io import StringIO
import json
import lzma
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from build_earn_subaccount_history import _empty_history
from scan_earn_netflow import CHAINS
from scripts import earn_owner_index as index
from scripts import refresh_earn_other_chains as refresh
from tests.test_refresh_earn_other_chains import CHAIN, TARGET, BASELINE, OWNER, NEW_OWNER, DATE, log, rpc, write


START = index.HISTORY_START[CHAIN]


class OwnerIndexTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.history = self.root / 'data/earn-subaccount-history'
        self.current = self.root / 'data/earn-netflow/ethereum.json'
        write(self.current, {'lastBlock': BASELINE})
        self.seed = self.root/'bootstrap.xz'
        self.block_hash = f'0x{BASELINE:064x}'
        self.margin = CHAINS[CHAIN]['margin'].lower()
        snapshots = self.root / 'data/earn-snapshots'
        write(snapshots/'manifest.json', {'dates': [DATE], 'chains': {DATE:[CHAIN]}})
        write(snapshots/f'{DATE}.json', {'date': DATE,
              'chainMetadata': {CHAIN:{'blockNumber':TARGET,'interestIndexes':{'3':{}}}},
              'snapshots': {CHAIN:{OWNER:{}, NEW_OWNER:{}}}})
        write(self.history/'manifest.json', {'chains':{CHAIN:{'lastBlock':BASELINE, 'fromBlock':START,
              'addressCount':1, 'selectionAddressCount':1}}})
        write(self.history/CHAIN/f'{OWNER}.json', _empty_history(CHAIN, self.margin, OWNER, BASELINE,
              start_block=START, source_snapshot_date=DATE, source_netflow_last_block=BASELINE))
        self.doc = dict(chain=CHAIN, fromBlock=START, lastBlock=START, scanComplete=True,
                        scanStatus='complete', netflows={}, addressCount=0)
        self.wallets = {}
        row = log(BASELINE)
        row['topics'][1]='0x'+'0'*24+NEW_OWNER[2:]
        index.advance_index(self.doc, self.wallets, {}, [row], BASELINE, (self.block_hash, 1795773000), DATE)

    def save_seed(self):
        with lzma.open(self.seed,'wb') as stream:
            for obj in [self.doc,*self.wallets.values()]:
                stream.write(json.dumps(obj).encode()+b'\n')

    def test_import_advance_restore_and_first_time_wallet(self):
        self.save_seed()
        with patch.object(refresh,'call',side_effect=rpc), redirect_stdout(StringIO()):
            refresh.refresh(self.root,CHAIN,seed=self.seed)
        doc=json.loads(self.current.read_bytes())
        self.assertEqual(doc['lastBlock'],TARGET)
        self.assertEqual(doc['addressCount'],2)
        for owner in [OWNER,NEW_OWNER]:
            wallet=json.loads((self.history/CHAIN/(owner+'.json')).read_bytes())
            self.assertEqual(wallet['sourceMetadata']['lastNetflowBlock'],TARGET)
            index.check_wallet(wallet,doc)
        self.current.unlink()
        index.restore_indexes(self.root)
        self.assertEqual(json.loads(self.current.read_bytes()),doc)
        newer = '0x'+'f'*40
        row=log(TARGET+1)
        row['topics'][1]='0x'+'0'*24+newer[2:]
        later = {}
        index.advance_index(doc,later, {OWNER:TARGET, NEW_OWNER:TARGET}, [row], TARGET+1,
                            ('0x'+'2'*64,1795773100), DATE)
        self.assertEqual(doc['addressCount'],3)
        self.assertEqual(set(later), {newer})
        self.assertEqual(later[newer]['summary']['eventCount'],1)
        self.assertEqual(later[newer]['scanRange'], dict(fromBlock=START,toBlock=TARGET+1))
        index.check_wallet(later[newer], doc)

    def test_partial_or_malformed_wallet_cannot_claim_verified_history(self):
        for fault in ('amount','event','start'):
            with self.subTest(fault=fault):
                bad = json.loads(json.dumps(self.wallets[NEW_OWNER]))
                market = next(iter(next(iter(bad['accounts'].values()))['markets'].values()))
                if fault == 'amount': market['totalDeltaWei']='0'
                if fault == 'event': market['events'][0]['blockNumber']=TARGET+5
                if fault == 'start': bad['scanRange']['fromBlock']+=1
                with self.assertRaises(ValueError):
                    index.check_wallet(bad, self.doc)


    def test_invalid_archive_never_changes_previous_history(self):
        for fault in ('hash','total','coverage'):
            with self.subTest(fault=fault):
                valid=json.loads(json.dumps(self.doc))
                if fault=='hash': self.doc['lastBlockHash']='0x'+'3'*64
                if fault=='total': self.doc['netflows'][NEW_OWNER]['3']['t']='9999'
                if fault=='coverage': self.doc['addressCount']=999
                self.save_seed()
                with patch.object(refresh,'call',side_effect=rpc), self.assertRaises(ValueError):
                    refresh.refresh(self.root,CHAIN,seed=self.seed)
                self.assertFalse((self.history/CHAIN/(NEW_OWNER+'.json')).exists())
                self.assertEqual(json.loads(self.current.read_bytes()),{'lastBlock':BASELINE})
                self.doc=valid

    def test_repair_cannot_drop_prior_events(self):
        previous = self.root/'previous.json'
        write(previous, self.wallets[NEW_OWNER])
        with self.assertRaisesRegex(ValueError,'discard'):
            index.reconcile_existing(previous, {'accounts':{}}, self.doc)

    def test_ethereum_import_preserves_real_repeats_and_rejects_lost_distinct_deltas(self):
        path = self.root/'previous.json'
        wallet = self.wallets[NEW_OWNER]
        old = json.loads(json.dumps(wallet))
        events = next(iter(next(iter(old['accounts'].values()))['markets'].values()))['events']
        events.append({**events[0],'logIndex':999})
        write(path, old)
        index.reconcile_existing(path, wallet, self.doc)
        events[1]['deltaWei'] = '999'
        write(path, old)
        with self.assertRaisesRegex(ValueError,'discard'):
            index.reconcile_existing(path, wallet, self.doc)
        events[1] = {**events[0], 'logIndex':999}
        events[0]['logIndex'] = 998
        write(path, old)
        with self.assertRaisesRegex(ValueError,'discard'):
            index.reconcile_existing(path, wallet, self.doc)

    def test_wrong_digest_aborts_before_extraction(self):
        with patch('scripts.earn_recovery_store.request') as req:
            req.return_value.content=b'unexpected'
            with self.assertRaisesRegex(ValueError, 'checksum'):
                index.fetch_seed(CHAIN,hashlib.sha256(b'expected').hexdigest(),self.root)
            self.assertFalse((self.root/(CHAIN+'.xz')).exists())
