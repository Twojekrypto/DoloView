"""Extend a complete, dual-RPC owner index together with its private Earn histories."""
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import lzma
from pathlib import Path
import re

from build_earn_subaccount_history import _empty_history, _append_event, _finalize_history, _sort_logs
from scan_earn_netflow import CHAINS, add_flow, decode_log_entries, flow_category

ADDRESS = re.compile('0x[a-f0-9]{40}')
# First blocks with deployed DolomiteMargin code, including early Arbitrum trades.
HISTORY_START = {'arbitrum': 28_220_369, 'ethereum': 22_753_940}


def index_path(history, chain):
    return history / 'owner-index' / (chain + '.json')


def restore_indexes(root):
    # Balances-only runs also need the netflows paired with the archived histories.
    for chain in ('arbitrum', 'ethereum'):
        path = index_path(root / 'data/earn-subaccount-history', chain)
        if path.is_file():
            (root / 'data/earn-netflow' / path.name).write_bytes(path.read_bytes())


def fetch_seed(chain, digest, directory):
    from scripts.earn_recovery_store import request
    if chain not in ('arbitrum', 'ethereum') or not re.fullmatch('[a-f0-9]{64}', digest):
        raise ValueError('Invalid private bootstrap identifier')
    data = request('GET', '/slots/0/' + digest).content
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError('Incorrect private bootstrap checksum')
    (directory / (chain + '.xz')).write_bytes(data)


def check_wallet(wallet, doc):
    chain, cutoff = doc['chain'], doc['lastBlock']
    address = wallet['address']
    if (wallet['chain'] != chain or wallet['marginContract'] != CHAINS[chain]['margin'].lower()
            or wallet['scanRange'] != dict(fromBlock=doc['fromBlock'], toBlock=cutoff)
            or wallet['lastScannedBlock'] != cutoff or not ADDRESS.fullmatch(address)):
        raise ValueError('Invalid wallet or incomplete history range')
    balances = {}
    for account in wallet['accounts'].values():
        for market, state in account['markets'].items():
            events = state['events']
            if (not events or len(events) != state['eventCount']
                    or any(not doc['fromBlock'] <= e['blockNumber'] <= cutoff for e in events)):
                raise ValueError('Incomplete wallet events')
            amount = sum(int(e['deltaWei']) for e in events)
            if amount != int(state['totalDeltaWei']):
                raise ValueError('Wallet event total mismatch')
            balances[market] = balances.get(market, 0) + amount
    if not balances or balances != {k: int(v['t']) for k,v in doc['netflows'][address].items()}:
        raise ValueError('Wallet history does not reconcile with checkpoint flows')


def load_index(history, chain, known, seed=None):
    path = index_path(history, chain)
    wallets = {}
    if path.exists():
        doc = json.loads(path.read_bytes())
    elif seed is not None:
        with lzma.open(seed, 'rb') as stream:
            doc = json.loads(stream.readline())
            for line in stream:
                wallet = json.loads(line)
                owner = wallet['address']
                if owner in wallets:
                    raise ValueError('Repeated wallet in private bootstrap')
                check_wallet(wallet, doc)
                wallets[owner] = wallet
    else:
        return None, {}
    if (doc['chain'] != chain or doc['fromBlock'] != HISTORY_START[chain]
            or not isinstance(doc['lastBlock'], int) or doc['lastBlock'] < doc['fromBlock']
            or not re.fullmatch('0x[a-f0-9]{64}',doc['lastBlockHash'])
            or doc['scanComplete'] is not True or doc['scanStatus'] != 'complete'
            or doc['addressCount'] != len(doc['netflows']) or not doc['netflows']
            or not all(ADDRESS.fullmatch(a) for a in doc['netflows'])
            or doc['netflows'].keys() - known.keys() - wallets.keys()):
        raise ValueError(f'{chain}: incomplete initial owner coverage')
    return doc, wallets


def event_counts(history):
    return Counter((account, market, event['blockNumber'], event['transactionHash'], event['event'],
                    event['deltaWei'], event['newPar'], event['logIndex'])
                   for account, sub in history['accounts'].items()
                   for market, state in sub['markets'].items() for event in state['events'])


def preserves_events(current, replacement, chain):
    old, fresh = event_counts(current), event_counts(replacement)
    if not old - fresh:
        return True
    if chain != 'ethereum':
        return False
    # Some early exports have different log numbers. Compare the
    # economics inside the transaction, preserving multiplicity. A duplicate
    # pair can shrink only if the independent replay contains one of the two
    # original log identities and exactly one corresponding event.
    before = Counter(key[:-1] for key in old.elements())
    after = Counter(key[:-1] for key in fresh.elements())
    matched = {key[:-1] for key in old.keys() & fresh.keys()}
    return all(before[key] == 2 and after[key] == 1 and key in matched
               for key in before - after)


def reconcile_existing(path, replacement, doc):
    current = json.loads(path.read_bytes())
    if replacement is not None:
        if not preserves_events(current, replacement, doc['chain']):
            raise ValueError('Historical correction would discard an existing event')
        return
    if current['address'] not in doc['netflows'] and not current['accounts']:
        return
    current['scanRange']['fromBlock'] = doc['fromBlock']
    check_wallet(current, doc)
    path.write_text(json.dumps(current, separators=(',', ':')))


def advance_index(doc, wallets, known, logs, cutoff, anchor, day):
    chain = doc['chain']
    previous = doc['lastBlock']
    if previous > cutoff:
        raise ValueError('Owner checkpoint ahead of scanned interval')
    flows = doc['netflows']
    for row in _sort_logs(logs):
        block = int(row['blockNumber'],16)
        if block <= previous:
            continue
        if block > cutoff:
            raise ValueError('Event outside verified range')
        entries = decode_log_entries(row)
        if not entries:
            raise ValueError('Cannot account for an undecodable event')
        for entry in entries:
            owner = entry['owner'].lower()
            if owner not in flows and owner not in known:
                if not ADDRESS.fullmatch(owner):
                    raise ValueError('Invalid new owner')
                # Only a complete protocol-start scan can prove prior absence.
                wallets[owner] = _empty_history(chain, CHAINS[chain]['margin'], owner, cutoff,
                    start_block=doc['fromBlock'], source_snapshot_date=day, source_netflow_last_block=cutoff)
            if owner in wallets:
                _append_event(wallets[owner], entry, row)
            add_flow(flows, owner, entry['market'], int(entry['delta']), flow_category(row['topics'][0].lower()))
    doc.update(lastBlock=cutoff, lastBlockHash=anchor[0], addressCount=len(flows),
               updatedAt=datetime.fromtimestamp(anchor[1], timezone.utc).isoformat(timespec='seconds'))
    for wallet in wallets.values():
        wallet['generatedAt'] = datetime.now(timezone.utc).isoformat()
        wallet['lastScannedBlock'] = wallet['scanRange']['toBlock'] = cutoff
        wallet['sourceMetadata'].update(latestSnapshotDate=day, lastNetflowBlock=cutoff)
        _finalize_history(wallet)
        check_wallet(wallet, doc)


if __name__ == '__main__':
    import os
    for network in ('ethereum','arbitrum'):
        digest = os.environ.get(network.upper() + '_HISTORY_SEED', '')
        if digest:
            fetch_seed(network, digest, Path(os.environ['RUNNER_TEMP']))
