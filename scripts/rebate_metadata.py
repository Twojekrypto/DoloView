"""Fetch the official rebate metadata without falling back to an old epoch."""
import hashlib
from http.client import IncompleteRead
import json
import time
from urllib.error import HTTPError
import urllib.request

METADATA_URL = "https://api.dolomite.io/liquidity-mining/ve-dolo-rebate/metadata"
RETRY_DELAYS = (2, 6, 15, 30, 60)


def fetch_metadata():
    request = urllib.request.Request(METADATA_URL, headers={
        "User-Agent": "DolomiteDashboard/veborrow", "Accept": "application/json",
        "Cache-Control": "no-cache",
    })
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                raw = response.read()
            payload = json.loads(raw)
            metadata = payload.get("metadata") if isinstance(payload, dict) else None
            if (not isinstance(metadata, dict) or metadata.get("currentEpochIndex") is None
                    or not isinstance(metadata.get("allChainRebateInfo"), dict)
                    or not metadata["allChainRebateInfo"]):
                raise ValueError("Incomplete official rebate metadata")
            return payload, hashlib.sha256(raw).hexdigest()
        except (OSError, IncompleteRead, json.JSONDecodeError) as error:
            if attempt == len(RETRY_DELAYS):
                raise
            delay = RETRY_DELAYS[attempt]
            reason = type(error).__name__
            if isinstance(error, HTTPError):
                if error.code not in (408, 429) and not 500 <= error.code < 600:
                    raise
                reason = f"HTTP {error.code}"
                wait = (error.headers or {}).get("Retry-After", "").strip()
                if wait.isdecimal():
                    if int(wait) > 120:
                        raise
                    delay = max(delay, int(wait))
            print(f"Rebate metadata: {reason}. Retrying in {delay}s.", flush=True)
            time.sleep(delay)
