import unittest
from scripts.earn_history_health import failures


class HistoryHealthTests(unittest.TestCase):
    def setUp(self):
        self.results = dict(ethereum='success', arbitrum='success')
        self.report = {'chains': {c: {'canonical': {'estimatedLagMinutes': 23,
                'coverage': {'maxWalletLagMinutes': 23}},
                'netflow': {'estimatedLagMinutes': 18 if c == 'berachain' else 5000}}
                for c in ('ethereum', 'arbitrum', 'berachain')}}

    def test_only_berachain_uses_netflow(self):
        self.assertEqual(failures(self.report, self.results), [])
        self.report['chains']['berachain']['netflow']['estimatedLagMinutes'] = 250
        self.assertEqual(len(failures(self.report, self.results)), 1)

    def test_hidden_step_failure_and_stale_wallet_are_reported(self):
        self.results['ethereum'] = 'failure'
        self.report['chains']['arbitrum']['canonical']['coverage']['maxWalletLagMinutes'] = 241
        self.assertEqual(len(failures(self.report, self.results)), 2)
