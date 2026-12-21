from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import audit_dolo_cex_labels as audit

BYBIT = '0x4e19698c366f7dcd1cfad4d7f621b4d275bb1a6c'


def candidate(i, balance=10000, periods=None):
    return {'address': f'0x{i:040x}', 'currentBalance': balance, 'score': balance, 'periods': periods or []}


class DiscoveryTest(unittest.TestCase):
    def test_bybit_is_confirmed_and_prioritized_even_behind_many_recent_flows(self):
        label = audit.load_labels()[BYBIT]
        self.assertEqual((label['label'], label['evidenceStatus']), ('Bybit', 'public_label'))
        pool = [candidate(i, periods=['1d']) for i in range(50)]
        pool.append({**candidate(51, 9000090, ['7d']), 'address': BYBIT})
        selected = audit.discovery_batch(pool, {}, {}, 20)
        self.assertIn(BYBIT, [r['address'] for r in selected])
        self.assertEqual(len(selected), 20)
        self.assertNotIn(BYBIT, [r['address'] for r in audit.discovery_batch(pool, {}, {BYBIT:label}, 20)])

    def test_old_negatives_and_failed_checks_get_another_turn_even_with_a_backlog(self):
        rows = [candidate(i, 9000000-i, ['1d']) for i in range(60)]
        history = {rows[0]['address']: {'lastAttemptAt':'2026-12-10', 'outcome':'no_cex_badge'},
                   rows[-1]['address']: {'lastAttemptAt':'2026-10-10', 'outcome':'error'}}
        state = {'debank':{'addresses':history}}
        selected = audit.discovery_batch(rows, state, {rows[1]['address']:{'type':'watch'}}, 20)
        self.assertEqual(len({r['address'] for r in selected}), 20)
        self.assertIn(rows[0], selected)
        self.assertIn(rows[-1], selected)
        self.assertNotIn(rows[1], selected)

    def test_badge_and_address_cannot_come_from_different_profiles_or_bio(self):
        other = candidate(2)['address']
        header = '<div class="HeaderInfo_headerInfoWrap__x">'
        tag = '<div class="db-user-tag is-cex" title="Bybit"></div>'
        for doc in (header+other+tag+'</div>'+header+BYBIT+'</div>',
                    header+other+'<span>'+BYBIT+'</span>'+tag+'</div>',
                    header+BYBIT+'<div>Funded By Bybit</div></div>'):
            self.assertFalse(audit.extract_debank_cex_metadata(doc, BYBIT))
        self.assertEqual(audit.extract_debank_cex_metadata(header+BYBIT+tag+'</div>', BYBIT)['nametag'], 'Bybit')

    def test_failed_control_cannot_publish_or_cache_false_negatives(self):
        with TemporaryDirectory() as tmp, patch.object(audit, 'fetch_debank_cex_metadata', return_value=(None, None)), \
                patch.object(audit, 'find_chrome_binary', return_value='chrome'), patch.object(audit,'collect_candidates', return_value=[candidate(1)]), \
                patch.object(audit, 'apply_confirmed_cex_labels') as apply:
            state = Path(tmp)/'state.json'
            with self.assertRaisesRegex(RuntimeError,'control'):
                audit.discover_exchanges(Path(tmp), state, 20, 0)
            self.assertFalse(state.exists())
            apply.assert_not_called()
