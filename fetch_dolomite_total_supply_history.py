#!/usr/bin/env python3
"""Build USD liquidity history using Dolomite market metrics and Berachain contract state."""

import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

import requests
from eth_abi import decode, encode
from eth_utils import keccak

from fetch_dolomite_tvl import (
    ACTIVE_ASSETS_CHAINS,
    DOLOMITE_TOKEN_API_CHAINS,
    clean_price_map_from_api_prices,
    fetch_token_api_json,
)
from rpc_client import RpcClient, rpc_single_request


DATA_DIR = os.path.dirname(os.path.abspath(__file__))
DEFILLAMA_FILE = os.path.join(DATA_DIR, "defillama_data.json")
OFFICIAL_SNAPSHOT_FILE = os.path.join(DATA_DIR, "dolomite_tvl.json")
OUTPUT_FILE = os.path.join(DATA_DIR, "dolomite_total_supply_history.json")
METRICS_RETRY_DELAYS = (1, 2, 4)
METRICS_TIMEOUT_SECONDS = 30
MAX_WORKERS = 16
MIN_ACTIVE_SUPPLY_USD = Decimal("1")
MIN_OFFICIAL_HISTORY_POINTS = 60
MIN_OFFICIAL_REFRESH_POINTS = 30
MAX_METRIC_STALENESS_SECONDS = 2 * 86400
MAX_STALE_MARKET_SHARE = Decimal("0.001")
BERACHAIN_MARGIN = "0x003Ca23Fd5F0ca87D01F6eC6CD14A8AE60c2b97D"
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
# The contract cannot quote these retired markets. Only the audited residual
# Wei balances are excludable. New supply or debt requires a working quote.
BERACHAIN_UNPRICED_RESIDUALS = {16: 4995, 24: 1726737911501940}  # ylpumpBTC, xSolvBTC


def _decimal(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return Decimal("0")
    return result if result.is_finite() else Decimal("0")


def _json_number(value):
    result = float(_decimal(value))
    return int(result) if result.is_integer() else result


def _history_rows(points):
    values = {}
    for row in points or []:
        if not isinstance(row, dict):
            continue
        timestamp = row.get("date")
        value = row.get("totalLiquidityUSD")
        if isinstance(timestamp, bool) or not isinstance(timestamp, (int, float)):
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            continue
        if not math.isfinite(timestamp) or not math.isfinite(value):
            continue
        timestamp = int(timestamp)
        if timestamp <= 0 or value < 0:
            continue
        values[timestamp] = _decimal(value)
    return values


def split_recent_market_histories(market_histories):
    latest_timestamp = max(
        (
            max((market.get("points") or {}).keys())
            for market in market_histories or []
            if market.get("points")
        ),
        default=0,
    )
    if latest_timestamp <= 0:
        raise ValueError("Official Dolomite market histories are empty")

    recent = []
    stale_active = []
    freshness_cutoff = latest_timestamp - MAX_METRIC_STALENESS_SECONDS
    for market in market_histories or []:
        points = market.get("points") or {}
        current_supply = _decimal(market.get("currentSupplyUsd"))
        latest_market_timestamp = max(points, default=0)
        if (
            current_supply > MIN_ACTIVE_SUPPLY_USD
            and latest_market_timestamp < freshness_cutoff
        ):
            stale_active.append(market)
        else:
            recent.append(market)
    return recent, stale_active


def aggregate_market_histories(
    market_histories,
    point_key="points",
    allow_negative_components=False,
):
    """Sum official histories without letting a newly listed market truncate them."""
    recent_histories, _ = split_recent_market_histories(market_histories)
    prepared = []
    for market in recent_histories:
        points = {
            int(timestamp): _decimal(value)
            for timestamp, value in (market.get(point_key) or {}).items()
            if int(timestamp) > 0
            and (allow_negative_components or _decimal(value) >= 0)
        }
        current_supply = _decimal(market.get("currentSupplyUsd"))
        prepared.append((market, points))
        if current_supply > MIN_ACTIVE_SUPPLY_USD:
            if not points:
                raise ValueError(
                    f"Active market has no official metrics: {market.get('marketKey')}"
                )

    active_histories = [
        points
        for market, points in prepared
        if _decimal(market.get("currentSupplyUsd")) > MIN_ACTIVE_SUPPLY_USD
    ]
    if not active_histories:
        raise ValueError("No active Dolomite markets found for Total Supply history")

    longest_history = max(len(points) for points in active_histories)
    established_timestamp_sets = [
        set(points)
        for points in active_histories
        if len(points) == longest_history
    ]
    complete_timestamps = set.intersection(*established_timestamp_sets)
    if not complete_timestamps:
        raise ValueError("Official market histories have no complete timestamps")

    result = []
    for timestamp in sorted(complete_timestamps):
        total = sum(
            (points.get(timestamp, Decimal("0")) for _, points in prepared),
            Decimal("0"),
        )
        if total < 0:
            raise ValueError(
                f"Official aggregate is negative at timestamp {timestamp}"
            )
        result.append(
            {
                "date": timestamp,
                "totalLiquidityUSD": _json_number(total),
            }
        )
    return result


def aggregate_net_tvl_histories(market_histories):
    """Aggregate Net TVL as exact per-market supply minus borrowed liquidity."""
    histories_with_net_tvl = []
    for market in market_histories or []:
        supply_points = market.get("points") or {}
        borrow_points = market.get("borrowPoints") or {}
        net_tvl_points = {}
        for timestamp, supply in supply_points.items():
            net_tvl = _decimal(supply) - _decimal(borrow_points.get(timestamp))
            net_tvl_points[timestamp] = net_tvl
        histories_with_net_tvl.append(
            {
                **market,
                "netTvlPoints": net_tvl_points,
            }
        )
    return aggregate_market_histories(
        histories_with_net_tvl,
        point_key="netTvlPoints",
        allow_negative_components=True,
    )


def _merge_histories(
    defillama_history,
    official_history,
    current_timestamp,
    current_value,
    metric_name,
):
    """Use DeFiLlama before the official window and exact Dolomite data after it."""
    llama_values = _history_rows(defillama_history)
    official_values = _history_rows(official_history)
    if not official_values:
        raise ValueError(f"Official {metric_name} history is empty")

    official_start = min(official_values)
    merged = {
        timestamp: value
        for timestamp, value in llama_values.items()
        if timestamp < official_start
    }
    merged.update(official_values)

    timestamp = int(current_timestamp)
    current = _decimal(current_value)
    if timestamp <= 0 or current <= 0:
        raise ValueError(f"Current {metric_name} snapshot is invalid")
    merged[timestamp] = current

    return [
        {
            "date": timestamp,
            "totalLiquidityUSD": _json_number(merged[timestamp]),
        }
        for timestamp in sorted(merged)
    ]


def merge_total_supply_histories(
    defillama_history,
    official_history,
    current_timestamp,
    current_supply,
):
    return _merge_histories(
        defillama_history,
        official_history,
        current_timestamp,
        current_supply,
        "Total Supply",
    )


def _liquidity(value):
    try:
        number = Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError("Missing or invalid liquidity") from exc
    if not number.is_finite() or number < 0:
        raise ValueError("Missing or invalid liquidity")
    return number


def _parse_metric_rows(rows):
    supply_points = {}
    borrow_points = {}
    for row in rows or []:
        try:
            timestamp = int(row.get("timestamp") or 0)
            supply = _liquidity(row.get("supplyLiquidityUSD"))
            borrowed = _liquidity(row.get("borrowLiquidityUSD"))
        except (AttributeError, TypeError, ValueError):
            continue
        if timestamp > 0:
            supply_points[timestamp] = supply
            borrow_points[timestamp] = borrowed
    return supply_points, borrow_points


def _fetch_metric_series(market, *, revalidate=False):
    url = (
        "https://api.dolomite.io/tokens/"
        f"{market['chainId']}/metrics/{market['tokenId']}/series"
    )
    attempts = len(METRICS_RETRY_DELAYS) + 1
    for attempt in range(attempts):
        try:
            params = {"recheck": int(time.time())} if revalidate else None
            response = requests.get(url, params=params, timeout=METRICS_TIMEOUT_SECONDS)
            response.raise_for_status()
            payload = response.json()
            rows = payload.get("data") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise ValueError("Dolomite metrics response has no data array")
            supply_points, borrow_points = _parse_metric_rows(rows)
            return {
                **market,
                "points": supply_points,
                "borrowPoints": borrow_points,
            }
        except (requests.RequestException, ValueError) as exc:
            if attempt == len(METRICS_RETRY_DELAYS):
                raise RuntimeError(
                    f"Official metrics failed for {market['marketKey']}: {exc}"
                ) from exc
            time.sleep(METRICS_RETRY_DELAYS[attempt])

    raise RuntimeError(f"Metrics retry loop exited for {market['marketKey']}")


def _load_market_definitions():
    markets = []
    for chain_name in ACTIVE_ASSETS_CHAINS:
        chain_id = DOLOMITE_TOKEN_API_CHAINS[chain_name]
        token_payload = fetch_token_api_json(
            f"https://api.dolomite.io/tokens/{chain_id}"
        )
        price_payload = fetch_token_api_json(
            f"https://api.dolomite.io/tokens/{chain_id}/prices"
        )
        prices = clean_price_map_from_api_prices(price_payload.get("prices", {}))
        for token in token_payload.get("tokens", []):
            token_id = str(token.get("id") or "").strip().lower()
            if not token_id:
                continue
            current_supply = _decimal(token.get("supplyLiquidity")) * _decimal(
                prices.get(token_id)
            )
            markets.append(
                {
                    "chain": chain_name,
                    "chainId": chain_id,
                    "tokenId": token_id,
                    "symbol": (
                        token.get("cleanSymbol")
                        or token.get("symbol")
                        or "UNKNOWN"
                    ),
                    "marketKey": f"{chain_name}:{token_id}",
                    "currentSupplyUsd": current_supply,
                }
            )
    return markets


def _fetch_all_market_histories(markets):
    histories = []
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        futures = {
            executor.submit(_fetch_metric_series, market): market
            for market in markets
        }
        for future in as_completed(futures):
            market = futures[future]
            try:
                histories.append(future.result())
            except RuntimeError as exc:
                histories.append(
                    {
                        **market,
                        "points": {},
                        "borrowPoints": {},
                        "fetchError": str(exc),
                    }
                )
    return histories


def retry_stale_market_histories(market_histories):
    """Retry only stale active markets once, without weakening coverage checks."""
    histories = list(market_histories or [])
    _, stale_histories = split_recent_market_histories(histories)
    if not stale_histories:
        return histories

    refreshed_by_key = {}
    with ThreadPoolExecutor(max_workers=min(MAX_WORKERS, len(stale_histories))) as executor:
        futures = {
            executor.submit(_fetch_metric_series, market, revalidate=True): market
            for market in stale_histories
        }
        for future in as_completed(futures):
            market = futures[future]
            try:
                refreshed_by_key[market["marketKey"]] = future.result()
            except RuntimeError:
                continue

    candidate_histories = [
        refreshed_by_key.get(market.get("marketKey"), market)
        for market in histories
    ]
    _, still_stale = split_recent_market_histories(candidate_histories)
    still_stale_keys = {market.get("marketKey") for market in still_stale}
    return [
        (
            refreshed_by_key.get(market.get("marketKey"), market)
            if market.get("marketKey") not in still_stale_keys
            else market
        )
        for market in histories
    ]


def refresh_market_coverage(histories, current_supply):
    histories = retry_stale_market_histories(histories)
    _, stale = split_recent_market_histories(histories)
    stale_supply = sum((_decimal(m.get("currentSupplyUsd")) for m in stale), Decimal("0"))
    if stale and current_supply > 0 and stale_supply > current_supply * MAX_STALE_MARKET_SHARE:
        print("Retrying material stale market histories:", ", ".join(sorted(m["marketKey"] for m in stale)))
        time.sleep(20)
        histories = retry_stale_market_histories(histories)
    return histories


def _read_json(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _snapshot_timestamp(value):
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def validate_official_snapshot_coverage(
    current_supply,
    current_tvl,
    stale_histories,
):
    current_supply = _decimal(current_supply)
    current_tvl = _decimal(current_tvl)
    stale_market_supply = sum(
        (
            _decimal(market.get("currentSupplyUsd"))
            for market in stale_histories
        ),
        Decimal("0"),
    )
    if (
        current_supply <= 0
        or current_tvl <= 0
        or current_tvl > current_supply
        or stale_market_supply > current_supply * MAX_STALE_MARKET_SHARE
    ):
        raise ValueError(
            "Official liquidity snapshot or stale market coverage is invalid: "
            f"Supply ${float(current_supply):,.2f}, "
            f"Net TVL ${float(current_tvl):,.2f}, "
            f"stale supply ${float(stale_market_supply):,.2f}"
        )
    return stale_market_supply


def preserve_archived_history(current_rows, previous_rows):
    """Do not rewrite pre-retirement aggregate values using the narrower scope."""
    cutoff = int(datetime(2026, 9, 19, tzinfo=timezone.utc).timestamp())
    archived = [row for row in previous_rows or [] if row.get("date", cutoff) < cutoff]
    if not archived:
        return current_rows
    return sorted(archived + [row for row in current_rows if row["date"] >= cutoff],
                  key=lambda row: row["date"])


def preserve_official_history(fresh_rows, previous, metric, current_timestamp):
    """Extend a verified archive with the API's complete rolling daily window."""
    fresh = _history_rows(fresh_rows)
    dates = sorted(fresh)
    if (len(fresh) != len(fresh_rows)
            or len(dates) < MIN_OFFICIAL_REFRESH_POINTS
            or any(timestamp % 86400 for timestamp in dates)
            or any(right - left != 86400 for left, right in zip(dates, dates[1:]))
            or dates[-1] > current_timestamp
            or current_timestamp - dates[-1] > MAX_METRIC_STALENESS_SECONDS):
        raise ValueError(f"Official {metric} refresh is incomplete or stale")

    archived = {}
    compatible = (
        previous.get("schemaVersion") == 2
        and previous.get("source") == "defillama_then_dolomite_official_market_metrics"
        and previous.get("activeChains") == sorted(ACTIVE_ASSETS_CHAINS)
        and type(previous.get("officialWindowStart")) is int
        and previous["officialWindowStart"] > 0
    )
    if compatible:
        old_rows = previous.get(metric) or []
        old_values = _history_rows(old_rows)
        if len(old_values) != len(old_rows) or max(old_values, default=0) > current_timestamp:
            raise ValueError(f"Previous official {metric} archive is invalid")
        archived = {
            timestamp: value for timestamp, value in old_values.items()
            if previous["officialWindowStart"] <= timestamp < dates[0]
            and timestamp % 86400 == 0
        }
        # An archive separated from the refreshed window is not proof of coverage.
        if archived and not set(old_values).intersection(fresh):
            raise ValueError(f"Official {metric} archive has no refresh overlap")

    merged = {**archived, **fresh}
    merged_dates = sorted(merged)
    if (len(merged_dates) < MIN_OFFICIAL_HISTORY_POINTS
            or any(right - left != 86400 for left, right in zip(merged_dates, merged_dates[1:]))):
        raise ValueError(f"Official {metric} history is too short or has gaps")
    return [{"date": timestamp, "totalLiquidityUSD": _json_number(merged[timestamp])}
            for timestamp in merged_dates]


def _calldata(signature, types=(), values=()):
    return keccak(text=signature)[:4] + encode(types, values)


def _day_block(rpc, timestamp):
    def block_info(tag):
        header = rpc.call("eth_getBlockByNumber", [tag, False])
        if not header:
            raise ValueError(f"Daily block {tag} is missing")
        return int(header["number"], 16), int(header["timestamp"], 16)

    high, high_time = block_info("latest")
    if high_time <= timestamp:
        raise ValueError("Chain has not reached the daily boundary")
    low, low_time = block_info(hex(max(0, high - 8 * (high_time - timestamp) - 120)))
    if low_time > timestamp:
        low, low_time = block_info("0x0")
    if low_time > timestamp:
        raise ValueError("Daily boundary precedes chain genesis")
    # Limit interpolation when many consecutive L2 blocks share a timestamp.
    attempts = 0
    while high - low > 1:
        mid = low + (timestamp - low_time) * (high - low) // (high_time - low_time)
        attempts += 1
        if attempts > 5:
            mid = (low + high) // 2
        mid = max(low + 1, min(high - 1, mid))
        number, mid_time = block_info(hex(mid))
        if number != mid or not low_time <= mid_time <= high_time:
            raise ValueError("Inconsistent block headers")
        if mid_time <= timestamp:
            low, low_time = mid, mid_time
        else:
            high, high_time = mid, mid_time
    return low


def subgraph_day_totals(data, block):
    """The historical market list and both liquidity metrics must describe one block."""
    if data["_meta"]["block"]["number"] != block:
        raise ValueError("Wrong block for historical liquidity")
    count = int(data["dolomiteMargins"][0]["numberOfMarkets"])
    tokens = data["tokens"]
    if count <= 0 or sorted(int(t["marketId"]) for t in tokens) != list(range(count)):
        raise ValueError("Incomplete historical market list")
    supply = borrowed = Decimal(0)
    for token in tokens:
        supply += _liquidity(token["supplyLiquidityUSD"])
        borrowed += _liquidity(token["borrowLiquidityUSD"])
    if not 0 <= borrowed <= supply > 0:
        raise ValueError("Invalid historical liquidity totals")
    return supply, borrowed


def fetch_subgraph_day(chain, timestamp):
    rpc = RpcClient(chain.lower(), timeout=6, retries_per_endpoint=1, quiet=True)
    block = _day_block(rpc, timestamp)
    query = """query HistoricalLiquidity($block:Int!) {
      _meta(block:{number:$block}) { block { number } }
      dolomiteMargins(first:1,block:{number:$block}) { numberOfMarkets }
      tokens(first:1000,block:{number:$block}) { marketId supplyLiquidityUSD borrowLiquidityUSD }
    }"""
    for attempt in range(3):
        try:
            response = requests.post(
                ACTIVE_ASSETS_CHAINS[chain],
                json={"query": query, "variables": {"block": block}}, timeout=12,
            )
            response.raise_for_status()
            payload = response.json()
            if payload.get("errors"):
                raise ValueError("Partial historical response")
            return block, *subgraph_day_totals(payload["data"], block)
        except (requests.RequestException, ValueError, TypeError, KeyError, IndexError):
            if attempt == 2:
                raise
            time.sleep(1 + attempt)


def verify_chain_days(chain_history, histories, dates, previous):
    """Recheck gaps and sharp falls at the UTC cutoff. Never smooth a real decline."""
    verified = {}
    for chain in ("Ethereum", "Arbitrum"):
        key = chain.lower()
        if key not in chain_history:
            continue
        proofs = previous.get("subgraphDayBlocks", {}).get(key, {})
        cached = {r[0]: r[1:] for r in previous.get("chainHistory", {}).get(key, [])}
        missing = set()
        for market in histories:
            points = market["points"]
            if market["chain"] == chain and points:
                first = min(points)
                missing.update(d for d in dates if d >= first and d not in points)
        last = None
        for row in chain_history[key]:
            stamp, supply, borrowed = row
            if stamp % 86400:
                continue
            block = proofs.get(str(stamp))
            if block is not None:
                supply, borrowed = cached[stamp]
            elif (stamp in missing or supply <= 0 or borrowed > supply or
                  (last and (2 * supply < last[0] or 2 * borrowed < last[1]))):
                block, supply, borrowed = fetch_subgraph_day(chain, stamp)
                print(f"Verified {chain} liquidity for {stamp} at block {block}")
            if block is not None:
                if type(block) is not int or block <= 0 or not 0 <= borrowed <= supply > 0:
                    raise ValueError("Invalid verified historical day")
                verified.setdefault(key, {})[str(stamp)] = block
                row[1:] = [_json_number(supply), _json_number(borrowed)]
            last = row[1:]
    return verified


def bera_liquidity_usd(results, count):
    if len(results) != 2 * count or any(not ok for ok, _ in results[::2]):
        raise ValueError("Incomplete Berachain market state")
    supply_raw = borrow_raw = 0
    for market in range(count):
        borrowed, supplied = decode(["uint128", "uint128"], results[2 * market][1])
        quoted, price_data = results[2 * market + 1]
        price = decode(["uint256"], price_data)[0] if quoted else 0
        if not price and (borrowed or supplied > BERACHAIN_UNPRICED_RESIDUALS.get(market, 0)):
            raise ValueError(f"Berachain market {market} has an unpriced balance")
        supply_raw += supplied * price
        borrow_raw += borrowed * price
    if not 0 <= borrow_raw <= supply_raw > 0:
        raise ValueError("Berachain supply and borrow totals do not reconcile")
    # Dolomite oracle prices have 36 - tokenDecimals places. Wei supplies
    # tokenDecimals, so the scale of their product is 10**36 for every token.
    return Decimal(supply_raw).scaleb(-36), Decimal(borrow_raw).scaleb(-36)


def fetch_berachain_day(timestamp):
    rpc = RpcClient("berachain", timeout=8, retries_per_endpoint=1, quiet=True)
    block = _day_block(rpc, timestamp)

    def read(target, data):
        response = rpc_single_request(
            rpc.endpoints,
            {"jsonrpc": "2.0", "id": 1, "method": "eth_call",
             "params": [{"to": target, "data": "0x" + data.hex()}, hex(block)]},
            timeout=10, retries_per_endpoint=1, quiet=True,
            describe=f"Berachain liquidity at block {block}",
        )
        return bytes.fromhex(response["result"][2:])

    count, = decode(["uint256"], read(BERACHAIN_MARGIN, _calldata("getNumMarkets()")))
    calls = [(BERACHAIN_MARGIN, allow_failure, _calldata(signature, ["uint256"], [market]))
             for market in range(count)
             for signature, allow_failure in (("getMarketTotalWei(uint256)", False),
                                              ("getMarketPrice(uint256)", True))]
    abi = "(address,bool,bytes)[]"
    results, = decode(["(bool,bytes)[]"], read(MULTICALL3, _calldata(
        f"aggregate3({abi})", [abi], [calls],
    )))
    return block, *bera_liquidity_usd(results, count)


def berachain_daily_history(dates, previous):
    """Keep priced block snapshots immutable after they have been published."""
    prior = {row[0]: tuple(row[1:]) for row in previous.get("chainHistory", {}).get("berachain", [])}
    blocks = dict(previous.get("berachainOnchainBlocks", {}))
    daily = {}
    for stamp, block in blocks.items():
        date = int(stamp)
        supply, borrow = prior[date]
        if (date % 86400 or type(block) is not int or block <= 0
                or not 0 <= _decimal(borrow) <= _decimal(supply) > 0):
            raise ValueError("Invalid previously verified Berachain archive")
        daily[date] = (supply, borrow)

    missing = [date for date in dates if date not in daily]
    with ThreadPoolExecutor(max_workers=4) as executor:
        for date, (block, supply, borrow) in zip(missing, executor.map(fetch_berachain_day, missing)):
            blocks[str(date)] = block
            daily[date] = (supply, borrow)
    print(f"Berachain daily liquidity: {len(missing)} new onchain blocks, {len(blocks)} verified days")
    return daily, blocks


def build_chain_history(histories, dates, current, previous, bera_daily=None):
    """Reuse complete official days; preserve each chain's verified daily archive."""
    by_chain = {}
    current_timestamp = _snapshot_timestamp(current["last_updated"])
    current_values = current.get("currentChainTvls", {})
    stale_chains = {str(chain).lower() for chain in current.get("staleChains", [])}
    for chain in sorted(ACTIVE_ASSETS_CHAINS):
        markets = [market for market in histories if market["chain"] == chain]
        onchain = chain == "Berachain" and bera_daily is not None
        if not onchain and not any(_decimal(market["currentSupplyUsd"]) > MIN_ACTIVE_SUPPLY_USD for market in markets):
            continue
        key = chain.lower()
        # The current intraday point is replaced on each run; only daily points
        # can become part of the archive.
        archived = [list(row) for row in previous.get(key, [])
                    if row[0] % 86400 == 0 and row[0] < dates[0]]
        fresh = []
        for stamp in dates:
            if onchain:
                supply, borrowed = bera_daily[stamp]
            else:
                supply = sum(_decimal(market["points"].get(stamp)) for market in markets)
                borrowed = sum(_decimal(market["borrowPoints"].get(stamp)) for market in markets)
            if onchain and not 0 <= borrowed <= supply:
                raise ValueError(f"{chain} history does not reconcile at {stamp}")
            fresh.append([stamp, _json_number(supply), _json_number(borrowed)])
        tvl = _decimal(current_values.get(chain))
        borrowed = _decimal(current_values.get(f"{chain}-borrowed"))
        if (key not in stale_chains and chain in current_values and f"{chain}-borrowed" in current_values
                and tvl >= 0 and borrowed >= 0 and current_timestamp > dates[-1]):
            fresh.append([current_timestamp, _json_number(tvl + borrowed), _json_number(borrowed)])
        by_chain[key] = archived + fresh
    return by_chain


def combine_chain_history(chain_history, dates):
    supply = dict.fromkeys(dates, Decimal(0))
    borrowed = dict.fromkeys(dates, Decimal(0))
    for rows in chain_history.values():
        for stamp, chain_supply, chain_borrowed in rows:
            if stamp in supply:
                supply[stamp] += _decimal(chain_supply)
                borrowed[stamp] += _decimal(chain_borrowed)
    return (
        [{"date": stamp, "totalLiquidityUSD": _json_number(supply[stamp])} for stamp in dates],
        [{"date": stamp, "totalLiquidityUSD": _json_number(supply[stamp] - borrowed[stamp])} for stamp in dates],
    )


def main():
    llama_data = _read_json(DEFILLAMA_FILE)
    official_snapshot = _read_json(OFFICIAL_SNAPSHOT_FILE)
    previous = _read_json(OUTPUT_FILE) if os.path.exists(OUTPUT_FILE) else {}
    markets = _load_market_definitions()
    histories = _fetch_all_market_histories([market for market in markets if market["chain"] != "Berachain"])
    current_supply = _decimal(official_snapshot.get("supplyLiquidity"))
    histories = refresh_market_coverage(histories, current_supply)
    recent_histories, stale_histories = split_recent_market_histories(histories)
    current_tvl = _decimal(official_snapshot.get("totalTvl"))
    stale_market_supply = validate_official_snapshot_coverage(
        current_supply,
        current_tvl,
        stale_histories,
    )

    dates = [row["date"] for row in aggregate_market_histories(histories)]
    current_timestamp = _snapshot_timestamp(official_snapshot["last_updated"])
    if (any(d % 86400 for d in dates) or dates[-1] > current_timestamp
            or current_timestamp - dates[-1] > MAX_METRIC_STALENESS_SECONDS
            or dates[-1] - dates[0] < (MIN_OFFICIAL_REFRESH_POINTS - 1) * 86400):
        raise ValueError("Incomplete or stale daily market window")
    # Keep every UTC day, including gaps shared by all established markets.
    dates = list(range(dates[0], dates[-1] + 1, 86400))
    bera_daily, bera_blocks = berachain_daily_history(dates, previous)
    chain_history = build_chain_history(
        recent_histories, dates, official_snapshot, previous.get("chainHistory") or {}, bera_daily,
    )
    if set(chain_history) != {chain.lower() for chain in ACTIVE_ASSETS_CHAINS}:
        raise ValueError("Missing a required network in the liquidity history")
    proofs = verify_chain_days(chain_history, recent_histories, dates, previous)
    # A corrected day may already be outside the rolling metrics window.
    # Rebuild both curves from the common daily archive as well as today's refresh.
    daily_sets = [{row[0] for row in rows if row[0] % 86400 == 0}
                  for rows in chain_history.values()]
    common = set.intersection(*daily_sets)
    repaired = {int(d) for proof in proofs.values() for d in proof}
    if not common.issuperset(set(dates) | repaired):
        raise ValueError("Incomplete daily network coverage")
    official_supply_history, official_tvl_history = combine_chain_history(chain_history, sorted(common))
    refresh_start = dates[0]
    refresh_points = len(dates)
    official_supply_history = preserve_official_history(
        official_supply_history, previous, "totalSupply", current_timestamp,
    )
    official_tvl_history = preserve_official_history(
        official_tvl_history, previous, "tvl", current_timestamp,
    )
    total_supply_history = merge_total_supply_histories(
        llama_data.get("totalSupply", []),
        official_supply_history,
        current_timestamp,
        current_supply,
    )
    tvl_history = _merge_histories(
        llama_data.get("tvl", []),
        official_tvl_history,
        current_timestamp,
        current_tvl,
        "Net TVL",
    )
    total_supply_history = preserve_archived_history(total_supply_history, previous.get("totalSupply"))
    tvl_history = preserve_archived_history(tvl_history, previous.get("tvl"))
    active_market_count = sum(
        1
        for market in markets
        if _decimal(market.get("currentSupplyUsd")) > MIN_ACTIVE_SUPPLY_USD
    )
    official_market_count = sum(
        1
        for market in recent_histories + [market for market in markets if market["chain"] == "Berachain"]
        if _decimal(market.get("currentSupplyUsd")) > MIN_ACTIVE_SUPPLY_USD
    )
    output = {
        "schemaVersion": 2,
        "activeChains": sorted(ACTIVE_ASSETS_CHAINS),
        "networkScopeChangedAt": "2026-09-19T00:00:00Z",
        "historyScopeNote": "Pre-19 Sep 2026 aggregates retain their original network scope; current values cover Ethereum, Berachain and Arbitrum.",
        "source": "defillama_then_dolomite_official_market_metrics",
        "totalSupply": total_supply_history,
        "currentSupply": _json_number(current_supply),
        "tvl": tvl_history,
        "currentTvl": _json_number(current_tvl),
        "chainHistory": chain_history,
        "berachainOnchainBlocks": bera_blocks,
        "subgraphDayBlocks": proofs,
        "officialWindowStart": official_supply_history[0]["date"],
        "officialRefreshWindowStart": refresh_start,
        "officialRefreshPointCount": refresh_points,
        "officialMarketCount": official_market_count,
        "activeMarketCount": active_market_count,
        "allMarketCount": len(markets),
        "staleOfficialMarketCount": len(stale_histories),
        "staleOfficialMarketSupply": _json_number(stale_market_supply),
        "staleOfficialMarkets": [
            {
                "marketKey": market.get("marketKey"),
                "symbol": market.get("symbol"),
                "currentSupplyUsd": _json_number(market.get("currentSupplyUsd")),
                "fetchError": market.get("fetchError"),
            }
            for market in sorted(
                stale_histories,
                key=lambda row: str(row.get("marketKey")),
            )
        ],
        "last_updated": official_snapshot.get("last_updated"),
    }

    temporary_file = f"{OUTPUT_FILE}.tmp"
    with open(temporary_file, "w", encoding="utf-8") as handle:
        json.dump(output, handle, separators=(",", ":"))
    os.replace(temporary_file, OUTPUT_FILE)

    print(
        "✅ Saved full liquidity history: "
        f"{len(total_supply_history)} Total Supply points, "
        f"{len(tvl_history)} Net TVL points, "
        f"{len(official_supply_history)} official daily points, "
        f"${float(current_supply):,.2f} current supply, "
        f"${float(current_tvl):,.2f} current Net TVL"
    )


if __name__ == "__main__":
    main()
