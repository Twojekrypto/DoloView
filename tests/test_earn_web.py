import gzip
from datetime import datetime, timezone
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import publish_earn_web as web
from tests.test_earn_recovery_store import Response
from scripts.recovery_data_packs import pack
from scripts.publish_earn_web import bundle, eligible, groups_to_read, validate_generation


class PublicEarnTests(unittest.TestCase):
    def test_publish_after_midnight_uses_complete_source_day_across_year_boundary(self):
        now = datetime(2027, 1, 1, 0, 29, tzinfo=timezone.utc)
        index = {"dates": ["2026-12-31"], "chains": {"2026-12-31": sorted(web.CHAINS)}}
        self.assertEqual(web.snapshot_day(index, now), "2026-12-31")
        web.check_capture_time("2026-12-31", "2026-12-31T23:57:04Z", now)
        index["dates"].append("2027-01-01")
        index["chains"]["2027-01-01"] = ["ethereum"]
        with self.assertRaises(ValueError):
            web.snapshot_day(index, now)

    def test_snapshot_time_rejects_stale_future_or_misdated_data(self):
        now = datetime(2027, 1, 2, 0, 29, tzinfo=timezone.utc)
        for day, timestamp in [("2027-01-01", "2027-01-01T20:28:59Z"),
                               ("2027-01-02", "2027-01-02T00:30:00Z"),
                               ("2027-01-02", "2027-01-01T23:58:00Z")]:
            with self.subTest(timestamp=timestamp), self.assertRaises(ValueError):
                web.check_capture_time(day, timestamp, now)

    def test_only_public_runtime_data(self):
        for name in ['earn-snapshots/2026-10', 'earn-subaccount-history/arbitrum/a', 'earn-resolved-interest-ledger/ethereum/e']:
            self.assertFalse(groups_to_read(name))
        self.assertFalse(eligible(Path('data/earn-snapshots/2026-11-24.json')))
        self.assertFalse(eligible(Path('data/earn-verified-ledger-shards/arbitrum/private.json')))
        self.assertTrue(eligible(Path('data/earn-snapshots/2026-11-25.json')))
        for path in ('data/earn-snapshots/hidden/2026-11-25.json',
                     'data/earn-verified-ledger-shards/other/ff.json',
                     'data/earn-verified-ledger-shards/ethereum/manifest.json',
                     'data/earn-snapshots/zzzzzzzzzz.json'):
            self.assertFalse(eligible(Path(path)),path)

    def test_byte_ranges_restore_individual_original_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            paths = [Path('01.json'), Path('02.json')]
            for i, p in enumerate(paths):
                (root/p).write_text('{"value":%d}' % i)
            blob, index = bundle(paths, root)
            for path in paths:
                start, size = index['/' + path.as_posix()]
                self.assertEqual(gzip.decompress(blob[start:start+size]), (root/path).read_bytes())

    def verified_records(self, day):
        chains = ['arbitrum', 'berachain', 'ethereum']
        records = {
            'earn-snapshots/manifest.json': {'dates': [day], 'chains': {day: chains}},
            f'earn-snapshots/{day}.json': {'date': day, 'timestamp': day+'T23:57:00Z',
                                          'snapshots': {c: {'wallet': {}} for c in chains},
                                          'chainMetadata': {c: {'blockNumber': 34} for c in chains}},
            'earn-verified-ledger-shards/manifest.json': {'chains': {}},
            'earn-freshness/status.json': {'chains': dict.fromkeys(chains)},
        }
        for chain in chains:
            path = f'{chain}/28.json'
            records['earn-verified-ledger-shards/manifest.json']['chains'][chain] = {
                'snapshotDate': day, 'shards': {'28': {'path': path, 'addressCount': 1}}}
            records['earn-verified-ledger-shards/' + path] = {
                'chain': chain, 'prefix': '28', 'snapshotDate': day, 'ledgers': {'0x28': {}}}
        return records

    def test_publisher_does_not_invent_new_day_at_midnight(self):
        day = '2027-01-01'
        blobs = {}
        def request(method, key, **options):
            return Response(blobs[key]) if key in blobs else None
        def put(key, value, tag):
            blobs[key] = value

        class AfterMidnight(datetime):
            @classmethod
            def now(cls, tz):
                return datetime(2027, 1, 2, 0, 29, tzinfo=tz)

        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            for path, data in self.verified_records(day).items():
                target = root / 'data' / path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(json.dumps(data))
            source = pack(root, root / 'packed', datasets={web.SNAPS, web.SHARDS, 'earn-freshness'},
                          open_month='2027-01')
            for name, item in source['chunks'].items():
                blobs[web.store.locator(name, item)] = (root/'packed'/'objects'/web.store.filename(item)).read_bytes()

        with patch.object(web, 'datetime', AfterMidnight), patch.object(web.store, 'request', request), \
                patch.object(web.store, 'read_current', return_value=(source, 'source1')), \
                patch.object(web.store, 'conditional_put', put), patch.object(web, 'check_web_response'):
            web.publish()
        files = json.loads(blobs['/web/state'])['files']
        self.assertIn('/data/earn-snapshots/2027-01-01.json', files)
        self.assertNotIn('/data/earn-snapshots/2027-01-02.json', files)

    def test_candidate_wallet_shard_must_match_its_chain_index(self):
        day = '2026-11-25'
        records = self.verified_records(day)
        validate_generation(day, records.__getitem__, now=datetime(2026, 11, 25, 23, 58, tzinfo=timezone.utc))
        records['earn-verified-ledger-shards/arbitrum/28.json']['snapshotDate'] = '2026-11-24'
        with self.assertRaisesRegex(ValueError, 'disagrees'):
            validate_generation(day, records.__getitem__, now=datetime(2026, 11, 25, 23, 58, tzinfo=timezone.utc))

    def test_day_rollover_keeps_final_day_once_and_reuses_live_pair(self):
        blobs = {}
        def request(method, key, **options):
            return Response(blobs[key]) if key in blobs else None
        def put(key, value, tag):
            self.assertEqual(tag, Response(blobs[key]).headers['ETag'] if key in blobs else None)
            blobs[key] = value

        with tempfile.TemporaryDirectory() as work, patch.object(web.store,'request',request), \
                patch.object(web.store,'conditional_put',put):
            root=Path(work)
            first=Path('data/earn-snapshots/2026-11-30.json')
            second=Path('data/earn-snapshots/2026-12-01.json')
            first_path=root/first
            first_path.parent.mkdir(parents=True)
            prior={'groups':{}, 'files':{}}
            def run(today, paths):
                result={'groups':{}, 'files':{}}
                for group,meta,files,size in web.daily_groups(root, paths, today, prior):
                    result['groups'][group]=meta
                    result['files'].update(files)
                    for path,(identifier,offset,length) in files.items():
                        value=blobs[f"/web/slots/{meta['slot']}/{identifier}"]
                        self.assertEqual(gzip.decompress(value[offset:offset+length]),(root/path[1:]).read_bytes())
                prior.update(result)
                return sum(meta['slot'] for meta in result['groups'].values())
            first_path.write_text('{"date":"2026-11-30","value":1}')
            self.assertEqual(run('2026-11-30',[first]),0)
            first_path.write_text('{"date":"2026-11-30","value":2}')
            self.assertEqual(run('2026-11-30',[first]),1)
            (root/second).write_text('{"date":"2026-12-01","value":1}')
            self.assertEqual(run('2026-12-01',[first,second]),0)
            (root/second).write_text('{"date":"2026-12-01","value":2}')
            self.assertEqual(run('2026-12-01',[first,second]),1)
            self.assertEqual(len(blobs),3)
            saved=blobs.copy()
            run('2026-12-01',[first,second])
            self.assertEqual(blobs,saved)
            first_path.write_text('{"date":"2026-11-30","value":3}')
            run('2026-12-01',[first,second])
            self.assertEqual(len(blobs),4)
