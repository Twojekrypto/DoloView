import unittest
from unittest.mock import patch

from scripts import retain_dolo_flows as retention


def item(number, **changes):
    return dict(dict(id=number, ref='refs/heads/master', version='A',
                     created_at=f'2026-12-01T10:{number:02}:00Z', size_in_bytes=180,
                     key=f'token-feed-v1-dolo-flows-{number}-1'), **changes)


class RetentionTests(unittest.TestCase):
    def test_strict_scope_and_newest_first(self):
        rows = [item(2), item(1), item(3), item(4, ref='refs/pull/42/merge'),
                item(5, key='token-feed-v1-dolo-holders-5-1'),
                item(6, key='token-feed-v1-dolo-flows-6-1-suffix'), item(7, version='B')]
        self.assertEqual(retention.plan(rows, lambda key: True), ([], []))
        keep, remove = retention.plan(rows[:-1], lambda key: True)
        self.assertEqual(keep, [item(3), item(2)])
        self.assertEqual(remove, [item(1)])

    def test_failed_attempt_cannot_displace_good_scan(self):
        rows = [item(i) for i in range(1, 5)]
        keep, remove = retention.plan(rows, lambda key: key != item(3)['key'])
        self.assertEqual(keep, [item(4), item(2)])
        self.assertEqual(remove, [item(3), item(1)])
        self.assertEqual(retention.plan(rows, lambda key: key != item(4)['key']), ([], []))
        self.assertEqual(retention.plan(rows, lambda key: key == item(4)['key']), ([], []))
        self.assertEqual(retention.plan(rows[:2], lambda key: True), ([], []))

    def test_successful_save_alone_is_insufficient(self):
        job = dict(name='Verify dolo-flows', head_branch='master', run_attempt=2,
                   workflow_name='Verify public DOLO, veDOLO and oDOLO data',
                   conclusion='success', steps=[
                       dict(name='Collect and validate the public feed', conclusion='success'),
                       dict(name='Save incremental scan progress', conclusion='success')])
        with patch.object(retention, 'api', return_value=[{'jobs': [job]}]) as api:
            key = 'token-feed-v1-dolo-flows-123-2'
            self.assertTrue(retention.successful(key))
            self.assertIn('runs/123/attempts/2/jobs', api.call_args.args[0])
            job['steps'][0]['conclusion'] = 'failure'
            self.assertFalse(retention.successful(key))

    def test_stop_if_pair_changes_or_new_scan_starts(self):
        keep = [item(3), item(2)]
        with patch.object(retention, 'inventory', return_value=[item(4), *keep, item(1)]), \
                patch.object(retention, 'delete') as delete:
            with self.assertRaises(RuntimeError):
                retention.prune(keep, [item(1)])
            delete.assert_not_called()

    def test_only_older_ids_can_be_deleted(self):
        keep = [item(3), item(2)]
        with patch.object(retention, 'inventory', side_effect=[[*keep, item(1)], keep]), \
                patch.object(retention, 'delete') as delete:
            retention.prune(keep, [item(1)])
            delete.assert_called_once_with(1)

    def test_incomplete_or_regressing_state_stops_cleanup(self):
        with patch.object(retention, 'read_blocks', side_effect=[{'eth': 9, 'bera': 12}, {'eth': 10, 'bera': 11}]):
            with self.assertRaises(RuntimeError):
                retention.check_pair('older', 'latest')
        with self.assertRaises(RuntimeError):
            retention.verified_blocks({'eth_transfers': [], 'bera_transfers': []})

    def test_scanner_can_resume_both_chains(self):
        import generate_dolo_flows as flows

        state = {}
        for chain, config in flows.CHAINS.items():
            first = config['deploy_block']
            state[f'{chain}_history_start_block'] = first
            state[f'{chain}_last_block'] = first + 1
            state[f'{chain}_transfers'] = [['a', 'b', 1, first]]
            flows.mark_verified_chain_coverage(state, chain, first, first + 1, full_baseline=True)
            state['flow_log_integrity']['chains'][chain]['lastVerificationProof'] = {
                'minimumMatchingProviderFamilies': flows.RPC_LOG_QUORUM}
        self.assertEqual(set(retention.verified_blocks(state)), {'eth', 'bera'})
        state['skipped_ranges_bera'] = [[1, 2]]
        with self.assertRaises(RuntimeError):
            retention.verified_blocks(state)

    def test_neither_partial_restore_nor_changed_id_can_authorize_deletion(self):
        env = dict(GITHUB_REPOSITORY=retention.REPO, GITHUB_REF=retention.REF,
                   RUNNER_TEMP='/tmp', LATEST_ID='3', LATEST_KEY=item(3)['key'], LATEST_HIT='true',
                   OLDER_ID='2', OLDER_KEY=item(2)['key'], OLDER_HIT='true')
        for change in (dict(OLDER_HIT='false'), dict(LATEST_ID='8'), dict(OLDER_KEY='other')):
            with patch.dict('os.environ', {**env, **change}), patch('sys.argv', ['rotate', '--apply']), \
                    patch.object(retention, 'inventory', return_value=[]), \
                    patch.object(retention, 'plan', return_value=([item(3), item(2)], [item(1)])), \
                    patch.object(retention, 'prune') as prune:
                with self.assertRaisesRegex(RuntimeError, 'restore did not match'):
                    retention.main()
                prune.assert_not_called()

    def test_delayed_delete_visibility_rechecks_but_never_deletes_twice(self):
        keep = [item(3), item(2)]
        before = [*keep, item(1)]
        with patch.object(retention, 'inventory', side_effect=[before, before, keep]), \
                patch('time.sleep') as wait, patch.object(retention, 'delete') as delete:
            retention.prune(keep, [item(1)])
            wait.assert_called_once()
            delete.assert_called_once_with(1)

    def test_never_retry_when_protected_checkpoint_disappears(self):
        keep = [item(3), item(2)]
        with patch.object(retention, 'inventory', return_value=[item(3), item(1)]), \
                patch('time.sleep') as wait, patch.object(retention, 'delete') as delete:
            with self.assertRaises(RuntimeError):
                retention.prune(keep, [item(1)])
            wait.assert_not_called()
            delete.assert_not_called()
