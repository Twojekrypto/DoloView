"""Rotate only DoloView's master DOLO Flows checkpoints after two exact restores."""
import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time

REPO = 'Twojekrypto/DoloView'
REF = 'refs/heads/master'
PREFIX = 'token-feed-v1-dolo-flows-'
KEY = re.compile(re.escape(PREFIX) + r'([0-9]+)-([0-9]+)')


def api(path):
    return json.loads(subprocess.check_output(
        ['gh', 'api', '--paginate', '--slurp', f'repos/{REPO}/actions/{path}']))


def inventory():
    pages = api(f'caches?ref=refs%2Fheads%2Fmaster&key={PREFIX}&per_page=100')
    return [row for page in pages for row in page['actions_caches']]


def successful(key):
    run, attempt = KEY.fullmatch(key).groups()
    pages = api(f'runs/{run}/attempts/{attempt}/jobs?per_page=100')
    for page in pages:
        for job in page['jobs']:
            if (job['name'] == 'Verify dolo-flows' and job['head_branch'] == 'master'
                    and job['workflow_name'] == 'Verify public DOLO, veDOLO and oDOLO data'
                    and job['run_attempt'] == int(attempt) and job['conclusion'] == 'success'):
                steps = {s['name'] for s in job['steps'] if s['conclusion'] == 'success'}
                return {'Collect and validate the public feed', 'Save incremental scan progress'} <= steps
    return False


def scoped(rows):
    return sorted((r for r in rows if r['ref'] == REF and KEY.fullmatch(r['key'])),
                  key=lambda r: (r['created_at'], r['id']), reverse=True)


def plan(rows, verify=successful):
    rows = scoped(rows)
    if len(rows) <= 2 or len({r['version'] for r in rows}) != 1:
        return [], []
    if len({r['key'] for r in rows}) != len(rows) or len({r['id'] for r in rows}) != len(rows):
        raise RuntimeError('Cache inventory changed during pagination')
    keep = []
    for row in rows:
        if row['size_in_bytes'] > 0 and verify(row['key']):
            keep.append(row)
            if len(keep) == 2:
                return keep, [r for r in rows if r not in keep]
        elif not keep:
            # A failed or still-running scan may have saved incremental progress.
            break
    return [], []


def verified_blocks(state):
    import generate_dolo_flows as flows

    if (not flows.has_complete_verified_baseline(state)
            or flows.completed_verified_backfill_chains(state) != set(flows.CHAINS)
            or any(not state[f'{k}_transfers'] or state.get(f'skipped_ranges_{k}') for k in flows.CHAINS)):
        raise RuntimeError('Incomplete DOLO Flows checkpoint')
    return {k: int(state[f'{k}_last_block']) for k in flows.CHAINS}


def read_blocks(path):
    with open(path) as source:
        return verified_blocks(json.load(source))


def check_pair(older, latest):
    previous = read_blocks(older)
    current = read_blocks(latest)
    if current.keys() != previous.keys() or any(current[k] < previous[k] for k in previous):
        raise RuntimeError('DOLO Flows coverage regressed')
    print(f'Restored and validated both checkpoints: {previous} -> {current}', flush=True)


def delete(cache_id):
    subprocess.run(['gh', 'api', '--method', 'DELETE',
                    f'repos/{REPO}/actions/caches/{int(cache_id)}'], check=True)


def prune(keep, remove):
    protected = {r['id'] for r in keep}
    expected = {r['id']: r['key'] for r in keep + remove}
    if len(protected) != 2 or len(expected) != 2 + len(remove):
        raise RuntimeError('Invalid retention plan')
    original = expected.copy()

    def confirm_inventory():
        # A GET may briefly include an ID whose DELETE just succeeded. Only retry
        # reads in that case. Any new entry or missing expected ID stops rotation.
        for delay in (0, 1, 3, 6):
            if delay:
                time.sleep(delay)
            current = {r['id']: r['key'] for r in scoped(inventory())}
            if current == expected:
                return
            if not expected.items() <= current.items() <= original.items():
                raise RuntimeError('Checkpoint inventory changed; leaving remaining copies intact')
        raise RuntimeError('GitHub still lists a removed checkpoint; stopping rotation')

    confirm_inventory()
    for row in reversed(remove):
        delete(row['id'])
        del expected[row['id']]
        confirm_inventory()
    print(f"Kept two verified checkpoints. Removed {len(remove)} copies, "
          f"{sum(r['size_in_bytes'] for r in remove):,} bytes.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    keep, remove = plan(inventory())
    if not remove:
        print('No safe rotation needed.')
        return
    print('Protected:', [r['key'] for r in keep], 'Older copies:', len(remove))
    if not args.apply:
        if 'GITHUB_OUTPUT' in os.environ:
            with open(os.environ['GITHUB_OUTPUT'], 'a') as out:
                for name, row in zip(('latest', 'older'), keep):
                    print(f"{name}={row['key']}", file=out)
                    print(f"{name}_id={row['id']}", file=out)
        return
    if os.environ.get('GITHUB_REPOSITORY') != REPO or os.environ.get('GITHUB_REF') != REF:
        raise RuntimeError('Run rotation on the trusted master branch')
    for name, row in zip(('LATEST', 'OLDER'), keep):
        if (os.environ[name + '_HIT'] != 'true' or os.environ[name + '_KEY'] != row['key']
                or int(os.environ[name + '_ID']) != row['id']):
            raise RuntimeError('Cache restore did not match the protected pair')
    check_pair(Path(os.environ['RUNNER_TEMP']) / 'older-flows.json', 'dolo_flows_state.json')
    prune(keep, remove)


if __name__ == '__main__':
    main()
