"""Verify the archive RPC against a finalized range with independently observed Dolomite events."""
import hashlib
import json
import os
import re
import time
import threading
from urllib.parse import urlsplit

import requests

from scan_earn_netflow import ALL_EVENTS, CHAINS

connections = threading.local()
REFERENCE = '34a549f7bc4c33cf188c8cd87f5581a4c24d9483e475ca9f8521b5a34dca3af1'


def endpoint():
    value = os.environ.get('ALCHEMY_BERACHAIN_RPC', '').strip()
    if re.fullmatch(r'[A-Za-z0-9_-]{16,128}', value):
        value = 'https://berachain-mainnet.g.alchemy.com/v2/' + value
    parsed = urlsplit(value)
    if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError('Expected the HTTPS RPC URL or Alchemy API key in the Actions secret')
    return value


class RpcUnavailable(RuntimeError):
    """Only transport and temporary capacity errors are eligible for failover."""


class SnapshotReadError(RpcUnavailable):
    pass


class RangeLimited(Exception):
    pass


def call(url, method, params):
    if not hasattr(connections, 'http'):
        connections.http = requests.Session()
    for attempt in range(5):
        try:
            response = connections.http.post(url, json={'jsonrpc':'2.0','id':1,'method':method,'params':params},
                                     timeout=(8, 30), allow_redirects=False)
        except requests.RequestException:
            if attempt == 4:
                raise RpcUnavailable('RPC connection timed out or failed') from None
        else:
            if response.status_code not in (429, 500, 502, 503, 504):
                try:
                    body = response.json()
                except ValueError:
                    raise RuntimeError(f'RPC returned HTTP {response.status_code} without JSON') from None
                error = body.get('error') or {}
                # Some providers use a generic 'invalid params' message and put the limit in data.
                message = f"{error.get('message', '')} {error.get('data', '')}".lower()
                if method == 'eth_getLogs' and any(x in message for x in ('block range','range limit','too many results','response size')):
                    raise RangeLimited()
                if response.ok and isinstance(body, dict) and 'result' in body:
                    return body['result']
                if error.get('code') == -32603 and 'failed to initialize a transaction' in message:
                    # The affected RPC can keep routing a persistent connection to the same failed backend.
                    connections.http.close()
                    if attempt >= (1 if method == 'eth_getLogs' else 4):
                        raise SnapshotReadError(f'RPC internal error persisted for {method}')
                elif error.get('code') != 429 and not (error.get('code') == -32005 and 'rate limit' in message):
                    raise RuntimeError(f"RPC rejected {method} (HTTP {response.status_code}, RPC {error.get('code')})")
        if attempt < 4:
            time.sleep(2**attempt)
    raise RpcUnavailable(f'RPC capacity or service errors persisted for {method}')


def alternate_logs(first, last):
    # The independent public fallback caps eth_getLogs at 100 blocks. Its
    # responses must still match the full primary archive, including log data.
    url = 'https://berachain.drpc.org'
    rows = []
    for lo in range(first, last+1, 100):
        hi = min(last,lo+99)
        query = {'fromBlock':hex(lo), 'toBlock':hex(hi), 'address':CHAINS['berachain']['margin'],
                 'topics':[list(ALL_EVENTS)]}
        events = call(url, 'eth_getLogs', [query])
        if not isinstance(events,list) or any(row['address'].lower() != query['address'].lower()
                or row.get('removed') is not False or not lo <= int(row['blockNumber'],16) <= hi for row in events):
            raise ValueError('Invalid alternate Berachain logs')
        rows.extend(events)
        time.sleep(0.12)
    return rows


def verify(url, *, compact=False):
    if int(call(url,'eth_chainId',[]),16) != 80094:
        raise ValueError('RPC is connected to the wrong chain')
    first, last = 7_003_001, 7_004_000
    expected, fingerprint = 151, REFERENCE
    if compact:
        first, last = 7_003_221, 7_003_230
        expected, fingerprint = 16, '212badf74bf10335b10cf6d107da858782ee7d2cb1ae346bf190deb6c4c562e0'
    items = []
    step = last-first+1
    while first <= last:
        end = min(first+step-1,last)
        query = {'fromBlock':hex(first),'toBlock':hex(end),'address':CHAINS['berachain']['margin'],'topics':[list(ALL_EVENTS)]}
        try:
            rows = call(url,'eth_getLogs',[query])
        except RangeLimited:
            if step == 1:
                raise ValueError('RPC does not serve historical Dolomite logs') from None
            step = 10 if step > 10 else 1
            continue
        items.extend((r['blockHash'],r['transactionHash'],int(r['logIndex'],16)) for r in rows)
        first = end + 1
    digest = hashlib.sha256(json.dumps(sorted(items)).encode()).hexdigest()
    if len(items) != expected or digest != fingerprint:
        raise ValueError(f'Historical logs differ from the finalized reference ({len(items)}/{expected} events)')
    print(f'Berachain Mainnet verified: {expected} historical Dolomite events, exact fingerprint, request span {step} blocks.', flush=True)
    return step


if __name__ == '__main__':
    verify(endpoint())
