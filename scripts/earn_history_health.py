"""Check the replay results and the data sources actually used by Earn."""
import json
import math
import os
from pathlib import Path


def failures(report, results):
    errors = []
    for chain in ('ethereum', 'arbitrum', 'berachain'):
        if chain != 'berachain' and results.get(chain) != 'success':
            errors.append(f'{chain}: replay did not complete')
        data = report['chains'][chain]
        for name in (('canonical', 'netflow') if chain == 'berachain' else ('canonical',)):
            source = data[name]
            lag = source.get('estimatedLagMinutes')
            if not isinstance(lag, (int, float)) or not math.isfinite(lag) or lag > 240:
                errors.append(f'{chain}: {name} has missing or stale block data ({lag} minutes)')
            if name == 'canonical':
                coverage = source.get('coverage') or {}
                if coverage.get('missingWalletCount'):
                    print(f"{chain}: {coverage['missingWalletCount']} wallets need historical backfill")
                oldest = coverage.get('maxWalletLagMinutes')
                if oldest is None or oldest > 240:
                    errors.append(f'{chain}: oldest indexed wallet is {oldest} minutes behind')
    return errors


if __name__ == '__main__':
    status = json.loads(Path('data/earn-freshness/status.json').read_bytes())
    issues = failures(status, {'ethereum': os.environ['ETH_RESULT'], 'arbitrum': os.environ['ARB_RESULT']})
    for issue in issues:
        print(f'::error::{issue}')
    raise SystemExit(1 if issues else 0)
