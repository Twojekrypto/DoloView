"""Check the staged data and its published sizes, including HTTP 200 empty files."""
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import sys
import time
from urllib.request import Request, urlopen

BASE = 'https://twojekrypto.github.io/DoloView/'


def sizes(folder):
    expected = {}
    for path in folder.rglob('*'):
        if not path.is_file() or path.name == '.nojekyll':
            continue
        name = path.relative_to(folder).as_posix()
        size = path.stat().st_size
        if not size:
            raise ValueError(f'Empty staged file: {name}')
        if len(Path(name).parts) == 1 or name.startswith('data/supply-apr/') or name in (
            'data/earn-netflow/berachain.json', 'data/supply-activity/overview.json',
            'data/supply-health/latest.json', 'data/dolo-liquidity.json',
            'data/wlfi-markets/latest.json', 'data/reward-claim-events.json',
            'data/supply-history/manifest.json', 'data/vedolo-vote-power-history.json',
            'data/operating-income/latest.json', 'data/liquidation-risk/manifest.json',
        ):
            expected[name] = size
    for name in ('dolo_flows.json', 'vedolo_flows.json', 'liquidation_risk.json',
                 'dolomite_total_supply_history.json', 'data/earn-netflow/berachain.json'):
        if name not in expected:
            raise ValueError(f'Missing required public file: {name}')
    return expected


def check(expected, marker):
    def request(name, method):
        url = f'{BASE}{name}?check={time.time_ns()}'
        return urlopen(Request(url, method=method, headers={'Accept-Encoding': 'identity'}), timeout=10)

    def matches(name):
        try:
            with request(name, 'HEAD') as response:
                return response.status == 200 and int(response.headers.get('Content-Length', -1)) == expected[name]
        except (OSError, ValueError):
            return False

    missing = list(expected)
    for delay in (1, 3, 7, 15, 30):
        time.sleep(delay)
        try:
            with request('publisher.json', 'GET') as response:
                if json.load(response) != marker:
                    continue
        except (OSError, ValueError):
            continue
        with ThreadPoolExecutor(max_workers=6) as pool:
            missing = [name for name, ok in zip(missing, pool.map(matches, missing)) if not ok]
        if not missing:
            print(f'Confirmed public delivery of {len(expected)} data files.')
            return True
        print('Waiting for complete delivery:', ', '.join(missing))
    return False


if __name__ == '__main__':
    if sys.argv[1] == 'sizes':
        print(json.dumps(sizes(Path('_data')), separators=(',', ':')))
    elif sys.argv[1] == 'verify':
        if not check(json.loads(os.environ['EXPECTED_SIZES']), json.loads(os.environ['MARKER'])):
            raise SystemExit('Public files do not match the staged publication')
