import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts import earn_vault_history as vault
from scripts.earn_owner_index import HISTORY_START
from tests.test_refresh_earn_other_chains import DATE, OWNER, NEW_OWNER, CHAIN, TARGET, write


class VaultTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.history = self.root / 'data/earn-subaccount-history'
        self.netflows = self.root / 'data/earn-netflow' / (CHAIN + '.json')
        self.accounts = [NEW_OWNER, '0x' + '9'*40]
        self.rows = []
        self.doc = dict(chain=CHAIN, fromBlock=HISTORY_START[CHAIN], lastBlock=TARGET,
                        netflows={a: {'3':{'t':'10'}} for a in self.accounts})
        for owner in self.accounts:
            state = {'accountKnown': True, 'markets': {'3': {'latestPar':'11', 'eventCount':1,
                     'events':[{'deltaWei':'10', 'flowType':'d'}]}}}
            write(self.history/CHAIN/(owner+'.json'), {'address':owner, 'chain':CHAIN, 'lastScannedBlock':TARGET,
                                                       'accounts':{'0':state}})
            self.rows.append({'effectiveUser':{'id':OWNER}, 'user':{'id':owner}, 'id':owner+'-0'})
        self.market = {'3':{'par':'22'}}
        self.target = self.history/CHAIN/(OWNER+'.json')
        write(vault.index_path(self.history, CHAIN), self.doc)
        write(self.netflows,self.doc)

    def test_projects_each_subaccount_once_and_keeps_real_history_separate(self):
        snapshot = {'chainMetadata':{CHAIN:{'blockNumber':TARGET}},
                    'snapshots':{CHAIN:{OWNER:{'markets':self.market}}}}
        with patch.object(vault,'_graphql_query',return_value={'marginAccounts':self.rows+self.rows}):
            for existing in (False,True):
                if existing:
                    write(self.target,{'accounts':{}})
                vault.project(self.root,CHAIN,DATE,snapshot)
                derived = json.loads(self.target.read_bytes())
                self.assertEqual(len(derived['accounts']),2)
                self.assertEqual(derived['summary']['eventCount'],2)
                self.assertEqual(json.loads(self.netflows.read_bytes())['netflows'][OWNER]['3']['t'],'20')
                vault.restore(self.root)
                self.assertEqual(json.loads(self.netflows.read_bytes()),self.doc)
                self.assertEqual(self.target.exists(),existing)
                if existing:
                    self.assertEqual(json.loads(self.target.read_bytes()),{'accounts':{}})

    def test_missing_market_wrong_block_or_direct_owner_cannot_receive_an_alias(self):
        def resolve(doc):
            return vault.resolve(self.history,doc,DATE,OWNER,self.market,[(v,'0') for v in self.accounts])
        self.assertIsNone(resolve(dict(self.doc,lastBlock=TARGET+1)))
        self.assertIsNone(resolve(dict(self.doc,netflows={**self.doc['netflows'],OWNER:{}})))
        self.market['3']['par']='21'
        self.assertIsNone(resolve(self.doc))

    def test_mislabelled_vault_stops_ownership_lookup(self):
        self.rows[0]['user']['id']=OWNER
        with patch.object(vault,'_graphql_query',return_value={'marginAccounts':self.rows}):
            with self.assertRaisesRegex(ValueError,'ownership'):
                vault.lookup(CHAIN,TARGET,[OWNER])
