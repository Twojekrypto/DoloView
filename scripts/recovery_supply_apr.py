"""Publish the daily protocol-block history already used by Supply Activity."""
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
import tempfile
import time

from recovery_market_feeds import ROOT, previous_file

sys.path.insert(0, str(ROOT))
from generate_supply_apr_history import GRAPH_ENDPOINTS, SECONDS_PER_DAY, generate_chain

CHAINS = ('arbitrum', 'berachain', 'ethereum')
DAYS = 200


def last_day(raw, chain):
    payload = json.loads(raw)
    points = payload['points']
    if (payload['schemaVersion'] != 2 or payload['source'] != 'official-dolomite-subgraph'
            or payload['chain'] != chain or len(points) != DAYS):
        raise ValueError(f'Incomplete {chain} market history')
    day = points[0]['timestamp'] - SECONDS_PER_DAY
    for point in points:
        day += SECONDS_PER_DAY
        if (day % SECONDS_PER_DAY or point['timestamp'] != day or not 0 < point['sourceTimestamp'] <= day
                or point['blockNumber'] <= 0 or not point['markets'] or not point['rates']):
            raise ValueError(f'Missing {chain} daily market evidence')
    return day


def stage_chain(chain, output, now):
    name = f'data/supply-apr/{chain}.json'
    target = output / name
    target.parent.mkdir(parents=True, exist_ok=True)
    today = now - now % SECONDS_PER_DAY
    old = previous_file(name)
    if old is not None:
        day = last_day(old, chain)
        if day > today:
            raise ValueError(f'Future {chain} market history')
        target.write_bytes(old)
        if day == today:
            return True

    # Work in isolation. Never replace a complete window with partial results.
    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / target.name
        source.write_bytes(old if old is not None else (ROOT / name).read_bytes())
        result = generate_chain(chain, GRAPH_ENDPOINTS[chain], Path(work), now_timestamp=now,
                                days=DAYS, refresh_days=1, workers=3,
                                generated_at=datetime.fromtimestamp(now, timezone.utc).isoformat())
        if result['unresolved']:
            return False
        raw = source.read_bytes()
        if last_day(raw, chain) != today:
            return False
        target.write_bytes(raw)
        return True


if __name__ == '__main__':
    output, failures = map(Path, sys.argv[1:])
    failed = json.loads(failures.read_text())
    timestamp = int(time.time())
    for chain in CHAINS:
        try:
            if stage_chain(chain, output, timestamp):
                print(f'{chain}: verified {DAYS} days of supply, debt and lending APR')
                continue
        except (ValueError, KeyError, TypeError, OSError, RuntimeError) as exc:
            print(f'::warning::{chain} market history refresh failed: {type(exc).__name__}')
        failed.append(f'data/supply-apr/{chain}.json')
    failures.write_text(json.dumps(failed))
