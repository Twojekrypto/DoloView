"""Resolve snapshot-only owners against their actual vault subaccounts at the same block."""
from collections import defaultdict
import json
from pathlib import Path
import sys

from build_earn_subaccount_history import _empty_history, _finalize_history
from generate_earn_snapshots import CHAINS, _graphql_query
from scripts.earn_owner_index import ADDRESS, index_path, restore_indexes
from scan_earn_netflow import CHAINS as MARGIN, add_flow


def lookup(chain, block, owners):
    links = defaultdict(set)
    for offset in range(0, len(owners), 50):
        group = owners[offset:offset+50]
        if not all(ADDRESS.fullmatch(a) for a in group):
            raise ValueError('Malformed snapshot owner')
        query = ('{marginAccounts(first:1000,block:{number:' + str(int(block)) +
                 '},where:{effectiveUser_in:' + json.dumps(group) +
                 '}){id user{id} effectiveUser{id}}}')
        rows = _graphql_query(CHAINS[chain], query)['marginAccounts']
        if len(rows) >= 1000:
            raise ValueError('Incomplete vault ownership page')
        for row in rows:
            address = row['effectiveUser']['id'].lower()
            vault = row['user']['id'].lower()
            prefix, _, account = row['id'].lower().partition('-')
            if address not in group or not ADDRESS.fullmatch(vault) or prefix != vault or not account.isdecimal():
                raise ValueError('Inconsistent vault ownership record')
            links[address].add((vault, account))
    return links


def resolve(history, doc, day, owner, markets, links):
    chain, block = doc['chain'], doc['lastBlock']
    if owner in doc['netflows'] or not links:
        return None
    wallet = _empty_history(chain, MARGIN[chain]['margin'], owner, block, start_block=doc['fromBlock'],
                            source_snapshot_date=day, source_netflow_last_block=block)
    balances, flows = defaultdict(int), {}
    for vault, account in sorted(links):
        if vault == owner or vault not in doc['netflows']:
            return None
        raw = json.loads((history / chain / (vault + '.json')).read_bytes())
        if raw['lastScannedBlock'] != block or raw['chain'] != chain or raw['address'] != vault:
            return None
        state = raw['accounts'].get(account)
        if not state or not state['accountKnown']:
            return None
        # Identical account numbers on two different vault contracts are distinct.
        key = vault + '-' + account
        wallet['accounts'][key] = dict(state, account=key)
        for market, data in state['markets'].items():
            if data['latestPar'] is None:
                return None
            if int(data['latestPar']) > 0:
                balances[market] += int(data['latestPar'])
            for event in data['events']:
                add_flow(flows, owner, market, int(event['deltaWei']), event['flowType'])
    if not balances or balances != {m:int(v['par']) for m,v in markets.items()}:
        return None
    return _finalize_history(wallet), flows[owner]


def project(root, chain, day, snapshot):
    history = root / 'data/earn-subaccount-history'
    path = index_path(history, chain)
    if not path.exists():
        return
    doc = json.loads(path.read_bytes())
    block = int(snapshot['chainMetadata'][chain]['blockNumber'])
    if doc['lastBlock'] != block:
        return
    owners = snapshot['snapshots'][chain]
    candidates = sorted(owners.keys() - doc['netflows'].keys())
    links = lookup(chain, block, candidates)
    original = root / 'data/.earn-direct' / chain
    applied = 0
    for owner in candidates:
        result = resolve(history, doc, day, owner, owners[owner]['markets'], links.get(owner))
        if not result:
            continue
        target = history / chain / (owner + '.json')
        if target.exists() and json.loads(target.read_bytes())['accounts']:
            raise ValueError('A vault mapping cannot supersede a direct history')
        # Only the ledger builders see this projection. Never feed an indirect
        # history back into a subsequent direct wallet scan.
        original.mkdir(parents=True, exist_ok=True)
        (original / target.name).write_bytes(target.read_bytes() if target.exists() else b'')
        wallet, flows = result
        target.write_text(json.dumps(wallet, separators=(',', ':')))
        doc['netflows'][owner] = flows
        applied += 1
    if applied:
        doc['addressCount'] = len(doc['netflows'])
        (root / 'data/earn-netflow' / path.name).write_text(json.dumps(doc, separators=(',', ':')))
    print(f'{chain}: reconciled {applied}/{len(candidates)} snapshot-only owners via vault accounts.')


def restore(root):
    for backup in (root / 'data/.earn-direct').glob('*/0x*.json'):
        target = root / 'data/earn-subaccount-history' / backup.parent.name / backup.name
        if backup.stat().st_size:
            backup.replace(target)
        else:
            target.unlink()
            backup.unlink()
    restore_indexes(root)


if __name__ == '__main__':
    root = Path.cwd()
    if sys.argv[1:] == ['restore']:
        restore(root)
    else:
        folder = root / 'data/earn-snapshots'
        day = max(json.loads((folder / 'manifest.json').read_bytes())['dates'])
        snapshot = json.loads((folder / (day + '.json')).read_bytes())
        for chain in ('arbitrum', 'ethereum'):
            project(root, chain, day, snapshot)
