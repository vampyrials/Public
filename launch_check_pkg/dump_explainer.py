"""Bounded price-drop seller and liquidity-removal explanation."""
import collections
import http.client
import time
import urllib.parse

import creator_network


DROP_WINDOW_DAYS = 7
DROP_THRESHOLD = 0.30
DUMP_SECONDS = 90
DUMP_CALL_CAP = 1_200
DUMP_LOG_CAP = 150_000
STEEP_HOUR_CAP = 12
STEEP_FALL_TARGET = 0.60

FALLBACK_ERRORS = (
    RuntimeError, OSError, ValueError, KeyError, TypeError, AttributeError,
    http.client.HTTPException, ArithmeticError, IndexError,
)


def _blank():
    return {
        "status": "unavailable",
        "calls": 0,
        "retries": 0,
        "seconds": 0.0,
        "capped": False,
        "cant_check": [],
    }


def _point(row):
    if isinstance(row, (list, tuple)):
        return {
            "timestamp": float(row[0]), "high": float(row[1]), "low": float(row[1]),
            "close": float(row[1]), "trough_timestamp": float(row[0]),
        }
    timestamp = row.get("timestamp", row.get("ts"))
    peak = row.get("high", row.get("price", row.get("close")))
    trough = row.get("low", row.get("price", row.get("close")))
    return {
        **row,
        "timestamp": float(row.get("peak_timestamp", timestamp)),
        "high": float(peak),
        "low": float(trough),
        "close": float(row.get("close", trough)),
        "trough_timestamp": float(row.get("trough_timestamp", timestamp)),
    }


def largest_drop(points, threshold=DROP_THRESHOLD):
    rows = sorted((_point(row) for row in points), key=lambda row: row["timestamp"])
    best = None
    peak_price = 0.0
    peak = None
    for row in rows:
        new_peak = row["high"] > peak_price
        if new_peak:
            peak_price = row["high"]
            peak = row
        trough_price = row["close"] if new_peak else row["low"]
        trough_timestamp = row["trough_timestamp"]
        if peak_price <= 0 or trough_price < 0 or trough_timestamp <= peak["timestamp"]:
            continue
        share = (peak_price - trough_price) / peak_price
        if best is None or share > best["drop_share"]:
            best = {
                "drop_share": share,
                "peak_ts": peak["timestamp"],
                "trough_ts": trough_timestamp,
                "peak_price": peak_price,
                "trough_price": trough_price,
            }
            for source, target in (
                ("block", "peak_block"), ("coin_reserve", "coin_reserve_at_peak"),
            ):
                if peak.get(source) is not None:
                    best[target] = peak[source]
            if row.get("block") is not None:
                best["trough_block"] = row["block"]
    if best is None or best["drop_share"] + 1e-12 < threshold:
        return None
    return best


def _address(topic):
    return "0x" + topic[-40:].lower()


def _log_order(log):
    return (
        int(log.get("blockNumber", "0x0"), 16),
        int(log.get("transactionIndex", "0x0"), 16),
        int(log.get("logIndex", "0x0"), 16),
    )


def aggregate_sellers(logs, pools, routers, swap_transactions, unit, excluded_transactions=None):
    pools = {address.lower() for address in pools}
    routers = {address.lower() for address in routers}
    swap_transactions = set(swap_transactions) - set(excluded_transactions or ())
    by_tx = collections.defaultdict(list)
    for log in sorted(logs or [], key=_log_order):
        topics = log.get("topics") or []
        tx = log.get("transactionHash")
        if len(topics) < 3 or tx not in swap_transactions:
            continue
        by_tx[tx].append((_address(topics[1]), _address(topics[2]), int(log.get("data") or "0x0", 16) / unit))

    sold = collections.Counter()
    targets = pools | routers
    for transfers in by_tx.values():
        routed = collections.defaultdict(list)
        for sender, receiver, amount in transfers:
            if receiver in routers and sender not in targets and amount > 0:
                routed[receiver].append((sender, amount))
        used_routers = {
            sender for sender, receiver, _ in transfers
            if sender in routers and receiver in pools
        }
        for router in used_routers:
            for sender, amount in routed.get(router, []):
                sold[sender] += amount
        for sender, receiver, amount in transfers:
            if receiver not in pools or sender in targets or amount <= 0:
                continue
            sold[sender] += amount
    return dict(sold)


def _class_checks(report):
    launch = report.get("launch") or {}
    funding_timing = launch.get("funding_timing") or {}
    funding = report.get("creator_funding") or {}
    related = (report.get("creator_network") or {}).get("related_contracts") or []
    creator_known = any((
        report.get("creator"), funding.get("funder"), funding.get("funder_of_funder"),
        next((row.get("address") for row in related if row.get("address")), None),
    ))
    return {
        "creator_network": creator_known,
        "early_buyers": (
            "launch" in report and "early_buyer_wallets" in launch
            and launch.get("early_buyers", 0) is not None
        ),
        "funded_clusters": "clusters" in report and not funding_timing.get("capped"),
    }


def _wallet_sets(report, excluded_upstream=None):
    checks = _class_checks(report)
    excluded_upstream = {address.lower() for address in excluded_upstream or ()}
    creator = (report.get("creator") or "").lower()
    funding = report.get("creator_funding") or {}
    upstream = {address.lower() for address in (
        funding.get("funder"), funding.get("funder_of_funder"),
    ) if address and address.lower() not in excluded_upstream}
    creator_wallets = ({creator} | upstream) - {""}
    for row in (report.get("creator_network") or {}).get("related_contracts") or []:
        if row.get("address"):
            creator_wallets.add(row["address"].lower())
    checks["creator_network"] = bool(creator_wallets)

    launch = report.get("launch") or {}
    early = ({address.lower() for address in launch.get("early_buyer_wallets") or []}
             if checks["early_buyers"] else set())
    busy = {
        address.lower()
        for cluster in report.get("clusters") or [] if cluster.get("busy")
        for address in cluster.get("wallets") or []
    } if checks["funded_clusters"] else set()
    funded = {
        address.lower()
        for cluster in report.get("clusters") or [] if not cluster.get("busy")
        for address in cluster.get("wallets") or []
    } if checks["funded_clusters"] else set()
    if checks["funded_clusters"]:
        funded.update(
            wallet.lower()
            for wallet, detail in (launch.get("funding_details") or {}).items()
            if (detail.get("funder") or "").lower() in upstream
        )
    return creator_wallets, early, funded, busy, checks


def _excluded_upstream(cc, budget, report):
    funding = report.get("creator_funding") or {}
    upstream = {
        address.lower() for address in (
            funding.get("funder"), funding.get("funder_of_funder"),
        ) if isinstance(address, str) and address.startswith("0x")
    }
    known = getattr(cc, "KNOWN_INFRA", {}).get(report.get("chain"), {})
    excluded = upstream & {address.lower() for address in known}
    profiles = {
        (row.get("to") or "").lower(): row
        for row in (report.get("creator_network") or {}).get("sends") or []
    }
    network_wallets = {
        row["address"].lower()
        for row in (report.get("creator_network") or {}).get("related_contracts") or []
        if row.get("address")
    }
    for address in upstream:
        labels = [
            str(profiles.get(address, {}).get("label") or ""),
            str(funding.get("funder_label") if address == (funding.get("funder") or "").lower()
                else funding.get("funder_of_funder_label") or ""),
        ]
        if any(any(word in label.lower() for word in ("exchange", "bridge", "relay", "infra"))
               for label in labels):
            excluded.add(address)
    unchecked = sorted(upstream - excluded)
    nonces = {
        address: profiles.get(address, {}).get("nonce")
        for address in unchecked
    }
    codes = {
        address: profiles.get(address, {}).get("code")
        for address in unchecked
    }
    calls = []
    keys = []
    for address in unchecked:
        if nonces[address] is None:
            calls.append(("eth_getTransactionCount", [address, "latest"]))
            keys.append((address, "nonce"))
        if codes[address] is None:
            calls.append(("eth_getCode", [address, "latest"]))
            keys.append((address, "code"))
    values = budget.batch(calls) if calls else []
    for (address, kind), value in zip(keys, values):
        if kind == "nonce":
            nonces[address] = int(value, 16) if value is not None else None
        else:
            codes[address] = value
    excluded.update(
        address for address in unchecked
        if nonces[address] is None or nonces[address] >= cc.BUSY_NONCE
        or address not in network_wallets and creator_network._has_code(codes[address])
    )
    return excluded


def classify_sellers(sellers, report, excluded_upstream=None):
    creator_wallets, early, funded, busy, checks = _wallet_sets(report, excluded_upstream)
    totals = {
        name: {"sold": 0.0, "seller_count": 0, "share": 0.0, "checked": checks.get(name, True)}
        for name in (
            "creator_network", "early_buyers", "funded_clusters", "busy_clusters",
            "token_contract_tax", "other",
        )
    }
    token = (report.get("address") or "").lower()
    for wallet, amount in sellers.items():
        wallet = wallet.lower()
        if token and wallet == token:
            name = "token_contract_tax"
        elif wallet in creator_wallets:
            name = "creator_network"
        elif wallet in busy:
            name = "busy_clusters"
        elif wallet in funded:
            name = "funded_clusters"
        elif wallet in early:
            name = "early_buyers"
        else:
            name = "other"
        totals[name]["sold"] += amount
        totals[name]["seller_count"] += 1
    total = sum(row["sold"] for row in totals.values())
    for row in totals.values():
        row["share"] = row["sold"] / total if total else 0.0
    return totals


def concentration(sellers):
    amounts = sorted((float(amount) for amount in sellers.values() if amount > 0), reverse=True)
    total = sum(amounts)
    top = amounts[0] / total if total else 0.0
    top5 = sum(amounts[:5]) / total if total else 0.0
    label = ("no sellers" if not amounts else "one seller" if top >= 0.50 else
             "a few" if top5 >= 0.80 else "many sellers")
    return {"top_seller_share": top, "top5_share": top5, "label": label}


def _v4_token_amounts(liquidity, sqrt_price_x96, tick_lower, tick_upper):
    if liquidity <= 0 or sqrt_price_x96 <= 0 or tick_lower >= tick_upper:
        raise ValueError("invalid v4 liquidity position")
    current = sqrt_price_x96 / 2**96
    lower = 1.0001 ** (tick_lower / 2)
    upper = 1.0001 ** (tick_upper / 2)
    if current <= lower:
        return liquidity * (upper - lower) / (lower * upper), 0.0
    if current < upper:
        return (
            liquidity * (upper - current) / (current * upper),
            liquidity * (current - lower),
        )
    return 0.0, liquidity * (upper - lower)


def attribute_liquidity_removals(events, creator_wallets):
    creator_wallets = {wallet.lower() for wallet in creator_wallets}
    out = []
    for event in events:
        row = dict(event)
        row["creator_network"] = (row.get("remover") or "").lower() in creator_wallets
        out.append(row)
    return out


def explain_from_data(drop, sellers, report, liquidity_removals, coin_reserve_at_peak=None,
                      implied_volume=None, excluded_upstream=None, scan_hours=None):
    classes = classify_sellers(sellers, report, excluded_upstream)
    concentrated = concentration(sellers)
    creator_wallets, _, _, _, _ = _wallet_sets(report, excluded_upstream)
    liquidity_removals = attribute_liquidity_removals(liquidity_removals, creator_wallets)
    insider_share = sum(classes[name]["share"] for name in (
        "creator_network", "early_buyers", "funded_clusters",
    ))
    insider_sellers = sum(classes[name]["seller_count"] for name in (
        "creator_network", "early_buyers", "funded_clusters",
    ))
    sold_total = sum(max(float(amount), 0.0) for amount in sellers.values())
    benchmark = coin_reserve_at_peak if coin_reserve_at_peak and coin_reserve_at_peak > 0 else implied_volume
    meaningful = benchmark is not None and benchmark > 0 and sold_total >= 0.20 * benchmark
    notes = []
    flag = None
    if insider_share >= 0.50 and insider_sellers >= 3 and meaningful:
        scanned = (
            f"in the {scan_hours} steepest hour{'s' if scan_hours != 1 else ''} of "
            if scan_hours is not None else "during "
        )
        flag = (
            f"Dump by insiders: creator-network, early-buyer and funded-cluster wallets accounted for "
            f"{insider_share:.1%} of gross token sold {scanned}the largest 7-day drop."
        )
    elif insider_share >= 0.50 and sold_total > 0:
        notes.append(
            "no volume benchmark to judge the sells" if benchmark is None
            else "too few insider sells to attribute the drop"
        )
    unchecked = [name for name in ("early_buyers", "creator_network", "funded_clusters")
                 if not classes[name]["checked"]]
    cant_check = []
    if unchecked:
        labels = {"early_buyers": "early buyers", "creator_network": "creator network",
                  "funded_clusters": "funded clusters"}
        cant_check.append(
            "couldn't check dump seller classes: " + ", ".join(labels[name] for name in unchecked)
        )
    seller_count = len([amount for amount in sellers.values() if amount > 0])
    if not seller_count:
        cant_check = ["couldn't check dump sellers: no sells seen in the listed pools"]
    return {
        "status": "explained" if seller_count else "unavailable",
        "drop": drop,
        "sellers": dict(sellers),
        "seller_count": seller_count,
        "sold_total": sold_total,
        "classes": classes,
        "concentration": concentrated,
        "liquidity_removals": liquidity_removals,
        "insider_share": insider_share,
        "flag": flag,
        "notes": notes,
        "cant_check": cant_check,
    }


def _load_price_history(cc, budget, report, token, head_ts):
    market = report.get("market") or {}
    pool = market.get("main_pool")
    if not pool:
        pool = next(iter(market.get("pairs_any") or []), None)
    network = (cc.CHAINS.get(report.get("chain")) or {}).get("gt")
    if not network or not pool:
        raise RuntimeError("price history is unavailable for the listed pools")
    budget._take(1)
    url = (
        f"https://api.geckoterminal.com/api/v2/networks/{urllib.parse.quote(network)}/pools/"
        f"{urllib.parse.quote(pool)}/ohlcv/hour?aggregate=1&before_timestamp={int(head_ts) + 1}&limit=168"
        f"&token={urllib.parse.quote(token)}"
    )
    data = cc.http_json(url, deadline=budget.deadline, retry_hook=budget._retry)
    rows = (((data or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list") or []
    cutoff = head_ts - DROP_WINDOW_DAYS * 86400
    return [
        {
            "timestamp": row[0], "peak_timestamp": row[0],
            "trough_timestamp": min(float(row[0]) + 3599, head_ts),
            "open": row[1], "high": row[2], "low": row[3], "close": row[4],
            "volume": row[5] if len(row) > 5 else None,
        }
        for row in rows if len(row) >= 5 and cutoff <= float(row[0]) <= head_ts
    ]


def _block_timestamp(budget, block):
    value = budget.call("eth_getBlockByNumber", [hex(block), False])
    if not value:
        raise RuntimeError(f"block {block} was unavailable")
    return int(value["timestamp"], 16)


def _block_at(budget, timestamp, head, head_ts, block_time):
    if timestamp >= head_ts:
        return head
    lo = max(int(head - (head_ts - timestamp) / block_time * 1.5) - 1000, 0)
    hi = head
    while lo < hi:
        middle = (lo + hi + 1) // 2
        if _block_timestamp(budget, middle) <= timestamp:
            lo = middle
        else:
            hi = middle - 1
    return lo


def _v4_coin_side(token, currency_quote, raw_ratio, listed, unit, quote_unit):
    coin_is_token0 = None if currency_quote == token else int(token, 16) < int(currency_quote, 16)
    if listed is not None and listed > 0 and raw_ratio > 0:
        token0_price = raw_ratio * unit / quote_unit
        token1_price = (1 / raw_ratio) * unit / quote_unit
        coin_is_token0 = abs(token0_price - listed) <= abs(token1_price - listed)
    return coin_is_token0


def _decode_pool_sample(kind, value, coin_is_token0, unit):
    words = [int(value[i:i + 64], 16) for i in range(2, len(value), 64)] if value else []
    if kind == "v2":
        if len(words) < 2 or not words[0] or not words[1]:
            raise ValueError("empty v2 reserves")
        ratio = words[1] / words[0]
        reserve = words[0] if coin_is_token0 else words[1]
        return {"price": ratio if coin_is_token0 else 1 / ratio, "coin_reserve": reserve / unit}
    if not words:
        raise ValueError(f"empty {kind} pool state")
    sqrt_price = words[0] & ((1 << 160) - 1)
    if not sqrt_price:
        raise ValueError(f"empty {kind} sqrt price")
    ratio = (sqrt_price / 2**96) ** 2
    return {"price": ratio if coin_is_token0 else 1 / ratio}


def _hourly_blocks(budget, head, head_ts, block_time):
    timestamps = [head_ts - hour * 3600 for hour in range(167, -1, -1)]
    blocks = [max(min(round(head - (head_ts - timestamp) / block_time), head), 0)
              for timestamp in timestamps]
    rows = budget.batch([("eth_getBlockByNumber", [hex(block), False]) for block in blocks])
    blocks = [
        max(min(block + round((timestamp - int(row["timestamp"], 16)) / block_time), head), 0)
        for timestamp, block, row in zip(timestamps, blocks, rows) if row
    ]
    if len(blocks) != len(timestamps):
        raise RuntimeError("hourly sample blocks were unavailable")
    rows = budget.batch([("eth_getBlockByNumber", [hex(block), False]) for block in blocks])
    if any(not row for row in rows):
        raise RuntimeError("refined hourly sample blocks were unavailable")
    return [(block, int(row["timestamp"], 16)) for block, row in zip(blocks, rows)]


def _v4_state_slot(pool):
    import contract_traps

    encoded = bytes.fromhex(pool[2:]) + (6).to_bytes(32, "big")
    return contract_traps.keccak256(encoded).hex()


def _load_onchain_price_history(cc, budget, report, token, head, head_ts, block_time, unit):
    market = report.get("market") or {}
    pool = (market.get("main_pool") or "").lower()
    if not pool:
        raise RuntimeError("no listed pool was available for on-chain price history")
    chain = report.get("chain")
    manager = cc.V4_POOL_MANAGERS.get(chain)
    if len(pool) == 66 and manager not in getattr(cc, "V4_EXTSLOAD_MANAGERS", set()):
        raise RuntimeError("the v4 pool manager layout is not verified for on-chain price history")
    samples = _hourly_blocks(budget, head, head_ts, block_time)
    if len(pool) == 42:
        sample_block = hex(samples[-1][0])
        reserves, slot0, token0_value = budget.batch([
            ("eth_call", [{"to": pool, "data": "0x0902f1ac"}, sample_block]),
            ("eth_call", [{"to": pool, "data": "0x3850c7bd"}, sample_block]),
            ("eth_call", [{"to": pool, "data": "0x0dfe1681"}, sample_block]),
        ])
        kind = None
        for candidate, value in (("v2", reserves), ("v3", slot0)):
            try:
                _decode_pool_sample(candidate, value, True, unit)
                kind = candidate
                break
            except (TypeError, ValueError, ArithmeticError):
                continue
        if not kind or not token0_value:
            raise RuntimeError("the main pool was not a supported v2 or v3 pool")
        token0 = "0x" + token0_value[-40:].lower()
        selector = "0x0902f1ac" if kind == "v2" else "0x3850c7bd"
        values = budget.batch([
            ("eth_call", [{"to": pool, "data": selector}, hex(block)]) for block, _ in samples
        ])
        coin_is_token0 = token0 == token
    elif len(pool) == 66:
        import contract_traps

        quote = ((market.get("pair_quote_tokens") or {}).get(pool) or "").lower()
        if not manager or not quote.startswith("0x"):
            raise RuntimeError("the v4 pool currencies were unavailable for on-chain price history")
        zero = contract_traps.ZERO
        wrapped = contract_traps.WRAPPED_BY_CHAIN.get(chain)
        native_quote = quote in {"0x0", zero, wrapped}
        currency_quote = zero if native_quote else quote
        kind = "v4"
        data = "0x1e2eaeaf" + _v4_state_slot(pool)
        values = budget.batch([
            ("eth_call", [{"to": manager, "data": data}, hex(block)]) for block, _ in samples
        ])
        current = None
        for value in reversed(values):
            try:
                current = _decode_pool_sample(kind, value, True, unit)["price"]
                break
            except (TypeError, ValueError, ArithmeticError):
                continue
        if current is None:
            raise RuntimeError("on-chain hourly prices were unavailable for the last 7 days")
        listed = (market.get("pair_price_native") or {}).get(pool)
        quote_unit = unit
        if listed is not None and listed > 0:
            if native_quote:
                quote_unit = 10**18
            elif currency_quote != token:
                decimals_value = budget.batch([
                    ("eth_call", [{"to": currency_quote, "data": "0x313ce567"},
                                  hex(samples[-1][0])]),
                ])[0]
                if not decimals_value or decimals_value == "0x":
                    raise RuntimeError("the v4 quote-token decimals were unavailable")
                quote_unit = 10 ** int(decimals_value, 16)
        coin_is_token0 = _v4_coin_side(
            token, currency_quote, current, listed, unit, quote_unit,
        )
        if coin_is_token0 is None:
            raise RuntimeError("the v4 coin side couldn't be determined without a listed price")
    else:
        raise RuntimeError("the main pool identifier was not an EVM pool")
    points = []
    for (block, timestamp), value in zip(samples, values):
        try:
            decoded = _decode_pool_sample(kind, value, coin_is_token0, unit)
        except (TypeError, ValueError, ArithmeticError):
            continue
        points.append({"timestamp": timestamp, "block": block, **decoded})
    if not points:
        raise RuntimeError("on-chain hourly prices were unavailable for the last 7 days")
    return points


def _swap_transactions(cc, budget, report, start, end, chunk=None):
    market = report.get("market") or {}
    pools = {address.lower() for address in market.get("pairs") or []}
    v4_ids = {address.lower() for address in market.get("pairs_any") or [] if len(address) == 66}
    hashes = set()
    if pools:
        kwargs = {"cap": DUMP_LOG_CAP}
        if chunk is not None:
            kwargs["chunk"] = chunk
        logs, complete = budget.logs(
            {"address": sorted(pools), "topics": [[cc.POOL_TRADE[1], cc.POOL_TRADE[2], cc.POOL_TRADE[3]]]},
            start, end, **kwargs,
        )
        if not complete:
            raise RuntimeError("swap log cap reached")
        hashes.update(log.get("transactionHash") for log in logs if log.get("transactionHash"))
    manager = cc.V4_POOL_MANAGERS.get(report.get("chain"))
    if manager and v4_ids:
        kwargs = {"cap": DUMP_LOG_CAP}
        if chunk is not None:
            kwargs["chunk"] = chunk
        logs, complete = budget.logs(
            {"address": manager, "topics": [cc.SWAP_V4, sorted(v4_ids)]},
            start, end, **kwargs,
        )
        if not complete:
            raise RuntimeError("swap log cap reached")
        hashes.update(log.get("transactionHash") for log in logs if log.get("transactionHash"))
    return hashes, pools, v4_ids, manager


def _liquidity_add_transactions(cc, budget, pools, start, end, chunk=None):
    if not pools:
        return set()
    kwargs = {"cap": DUMP_LOG_CAP}
    if chunk is not None:
        kwargs["chunk"] = chunk
    logs, complete = budget.logs(
        {"address": sorted(pools), "topics": [[cc.MINT_V2, cc.MINT_V3]]},
        start, end, **kwargs,
    )
    if not complete:
        raise RuntimeError("liquidity-addition log cap reached")
    return {log.get("transactionHash") for log in logs if log.get("transactionHash")}


def _tx_senders(budget, hashes):
    hashes = sorted(set(hashes))
    txs = budget.batch([("eth_getTransactionByHash", [tx]) for tx in hashes]) if hashes else []
    return {tx: ((row or {}).get("from") or "").lower() for tx, row in zip(hashes, txs)}


def _optional_batch(budget, calls, reserve=2):
    if not calls:
        return []
    state = getattr(budget, "state", None)
    cap = getattr(budget, "call_cap", None)
    if isinstance(state, dict) and isinstance(cap, (int, float)):
        if len(calls) > max(cap - state.get("calls", 0) - reserve, 0):
            return None
    try:
        return budget.batch(calls)
    except FALLBACK_ERRORS + (TimeoutError,):
        return None


def _quote_metadata(budget, report, pools, block="latest"):
    market = report.get("market") or {}
    quote_tokens = {
        pool.lower(): address.lower()
        for pool, address in (market.get("pair_quote_tokens") or {}).items()
        if isinstance(address, str)
    }
    quote_symbols = {
        pool.lower(): symbol
        for pool, symbol in (market.get("pair_quote_symbols") or {}).items()
        if symbol
    }
    tokens = sorted({
        address for pool, address in quote_tokens.items()
        if pool in pools and address.startswith("0x") and int(address, 16) != 0
    })
    values = _optional_batch(budget, [
        ("eth_call", [{"to": address, "data": "0x313ce567"}, block])
        for address in tokens
    ])
    if values is None:
        return {}
    units = {
        address: 10 ** int(value, 16)
        for address, value in zip(tokens, values) if value not in (None, "", "0x")
    }
    out = {}
    for pool in pools:
        quote = quote_tokens.get(pool)
        if not quote:
            continue
        if int(quote, 16) == 0:
            quote_unit = 10**18
        else:
            quote_unit = units.get(quote)
        if quote_unit:
            out[pool] = {
                "address": quote,
                "unit": quote_unit,
                "symbol": quote_symbols.get(pool) or "quote token",
            }
    return out


def _human_amounts(amount0, amount1, coin_is_token0, unit, coin_symbol, quote):
    if coin_is_token0 is None or not quote:
        return None
    symbols = ((coin_symbol, quote["symbol"]) if coin_is_token0
               else (quote["symbol"], coin_symbol))
    units = ((unit, quote["unit"]) if coin_is_token0 else (quote["unit"], unit))
    return [
        {"amount": amount / amount_unit, "symbol": symbol}
        for amount, amount_unit, symbol in zip((amount0, amount1), units, symbols)
        if amount > 0
    ]


def _coin_equivalent(amount0, amount1, coin_is_token0, unit, quote, coin_price):
    if coin_is_token0 is None or not quote:
        return None
    coin_raw, quote_raw = (amount0, amount1) if coin_is_token0 else (amount1, amount0)
    coin_amount = coin_raw / unit
    quote_amount = quote_raw / quote["unit"]
    return coin_amount + quote_amount / coin_price if coin_price and coin_price > 0 else coin_amount


def _liquidity_removals(cc, budget, report, token, start, end, unit, pools, v4_ids, manager,
                        chunk=None):
    events = []
    additions = set()
    if pools:
        kwargs = {"cap": DUMP_LOG_CAP}
        if chunk is not None:
            kwargs["chunk"] = chunk
        logs, complete = budget.logs(
            {"address": sorted(pools), "topics": [[cc.BURN_V2, cc.BURN_V3, cc.COLLECT_V3]]},
            start, end, **kwargs,
        )
        if not complete:
            raise RuntimeError("liquidity-removal log cap reached")
        senders = _tx_senders(budget, [log.get("transactionHash") for log in logs])
        token0_values = budget.batch([
            ("eth_call", [{"to": pool, "data": "0x0dfe1681"}, "latest"])
            for pool in sorted(pools)
        ]) if pools else []
        token0 = {
            pool: "0x" + value[-40:].lower()
            for pool, value in zip(sorted(pools), token0_values) if value
        }
        quote = _quote_metadata(budget, report, pools)
        pair_prices = {
            pool.lower(): price
            for pool, price in ((report.get("market") or {}).get("pair_price_native") or {}).items()
        }
        collects = collections.defaultdict(list)
        for log in logs:
            topics = log.get("topics") or []
            values = cc.words(log.get("data") or "0x")
            if topics and topics[0] == cc.COLLECT_V3 and len(topics) >= 4 and len(values) >= 2:
                key = (log.get("transactionHash"), log.get("address", "").lower(), tuple(topics[1:4]))
                collects[key].append(values[-2:])
        for log in logs:
            kind = (log.get("topics") or [None])[0]
            if kind == cc.COLLECT_V3:
                continue
            values = cc.words(log.get("data") or "0x")
            if len(values) < 2:
                continue
            pool = log["address"].lower()
            amount0, amount1 = values[-2:] if kind == cc.BURN_V3 else values[:2]
            if kind == cc.BURN_V3 and (values[0] == 0 or amount0 <= 0 and amount1 <= 0):
                continue
            collect_key = (log.get("transactionHash"), pool, tuple((log.get("topics") or [])[1:4]))
            if kind == cc.BURN_V3 and collects.get(collect_key):
                amount0, amount1 = collects[collect_key].pop(0)
            coin_is_token0 = token0.get(pool) == token if pool in token0 else None
            coin_amount = amount0 if coin_is_token0 else amount1 if coin_is_token0 is False else 0
            if amount0 <= 0 and amount1 <= 0:
                continue
            tx = log.get("transactionHash")
            event = {
                "pool": pool, "remover": senders.get(tx, ""),
                "size": coin_amount / unit, "transaction": tx,
            }
            value = _coin_equivalent(
                amount0, amount1, coin_is_token0, unit, quote.get(pool), pair_prices.get(pool),
            )
            if value is not None:
                event["value"] = value
            amounts = _human_amounts(
                amount0, amount1, coin_is_token0, unit,
                report.get("symbol") or "tokens", quote.get(pool),
            )
            if amounts:
                event["amounts"] = amounts
            events.append(event)
    if manager and v4_ids:
        kwargs = {"cap": DUMP_LOG_CAP}
        if chunk is not None:
            kwargs["chunk"] = chunk
        logs, complete = budget.logs(
            {"address": manager, "topics": [cc.MODIFY_V4, sorted(v4_ids)]},
            start, end, **kwargs,
        )
        if not complete:
            raise RuntimeError("liquidity-removal log cap reached")
        deltas = [
            (log, cc.i256("0x" + cc.word_u256(cc.words(log["data"])[2])))
            for log in logs if len(cc.words(log.get("data") or "0x")) >= 3
        ]
        additions.update(
            log.get("transactionHash") for log, delta in deltas
            if delta > 0 and log.get("transactionHash")
        )
        removed = [log for log, delta in deltas if delta < 0]
        senders = _tx_senders(budget, [log.get("transactionHash") for log in removed])
        pool_ids = {log["topics"][1].lower() for log in removed}
        quote = _quote_metadata(budget, report, pool_ids)
        state_values = _optional_batch(budget, [
            ("eth_call", [{"to": manager, "data": "0x1e2eaeaf" + _v4_state_slot(log["topics"][1].lower())},
                          log.get("blockNumber") or "latest"])
            for log in removed
        ]) if manager.lower() in getattr(cc, "V4_EXTSLOAD_MANAGERS", set()) else None
        state_values = state_values if state_values is not None else [None] * len(removed)
        import contract_traps
        wrapped = contract_traps.WRAPPED_BY_CHAIN.get(report.get("chain"))
        for log, state_value in zip(removed, state_values):
            delta = cc.i256("0x" + cc.word_u256(cc.words(log["data"])[2]))
            tx = log.get("transactionHash")
            pool = log["topics"][1].lower()
            event = {"pool": pool, "remover": senders.get(tx, ""), "transaction": tx}
            words = cc.words(log.get("data") or "0x")
            quote_row = quote.get(pool)
            try:
                sqrt_price = cc.words(state_value)[0] & ((1 << 160) - 1)
                tick_lower = cc.signed(words[0], 256)
                tick_upper = cc.signed(words[1], 256)
                amount0, amount1 = _v4_token_amounts(-delta, sqrt_price, tick_lower, tick_upper)
                quote_address = quote_row["address"]
                currency_quote = contract_traps.ZERO if quote_address in {
                    "0x0", contract_traps.ZERO, wrapped,
                } else quote_address
                raw_ratio = (sqrt_price / 2**96) ** 2
                coin_is_token0 = _v4_coin_side(
                    token, currency_quote, raw_ratio,
                    ((report.get("market") or {}).get("pair_price_native") or {}).get(pool),
                    unit, quote_row["unit"],
                )
                if coin_is_token0 is None:
                    raise ValueError("v4 coin side is unknown")
                coin_amount = amount0 if coin_is_token0 else amount1
                event["size"] = coin_amount / unit
                coin_price = ((raw_ratio if coin_is_token0 else 1 / raw_ratio)
                              * unit / quote_row["unit"])
                event["value"] = _coin_equivalent(
                    amount0, amount1, coin_is_token0, unit, quote_row, coin_price,
                )
                amounts = _human_amounts(
                    amount0, amount1, coin_is_token0, unit,
                    report.get("symbol") or "tokens", quote_row,
                )
                if amounts:
                    event["amounts"] = amounts
            except (AttributeError, IndexError, TypeError, ValueError, ArithmeticError):
                pass
            events.append(event)
    return events, additions


def _estimated_scan_calls(cc, report, start, end, chunk=None):
    market = report.get("market") or {}
    pools = {address.lower() for address in market.get("pairs") or []}
    v4_ids = {address.lower() for address in market.get("pairs_any") or [] if len(address) == 66}
    manager = cc.V4_POOL_MANAGERS.get(report.get("chain"))
    chunk = max(int(chunk or (cc.CHAINS.get(report.get("chain")) or {}).get("chunk") or 1), 1)
    spans = max((max(end - start, 0) + 1 + chunk - 1) // chunk, 1)
    scans = 1 + (3 if pools else 0) + (2 if manager and v4_ids else 0)
    return spans * scans


def _implied_drop_volume(history, drop):
    total = 0.0
    seen = False
    for raw in history:
        row = _point(raw)
        if not (drop["peak_ts"] <= row["timestamp"] <= drop["trough_ts"]):
            continue
        volume = row.get("volume")
        price = row.get("close")
        if volume is None or not price or price <= 0:
            continue
        total += max(float(volume), 0.0) / price
        seen = True
    return total if seen and total > 0 else None


def _positive_fall_windows(history, drop):
    rows = sorted((_point(raw) for raw in history), key=lambda row: row["timestamp"])
    candidates = []
    for index, row in enumerate(rows):
        if "open" in row:
            start_ts = max(row["timestamp"], drop["peak_ts"])
            end_ts = min(row["trough_timestamp"], drop["trough_ts"])
            if end_ts <= start_ts:
                continue
            start_price = (drop.get("peak_price") if start_ts == drop["peak_ts"]
                           else rows[index - 1].get("close") if index else row.get("open"))
            end_price = (drop.get("trough_price") if end_ts == drop["trough_ts"]
                         else row.get("close"))
            start_block = row.get("block") if start_ts == row["timestamp"] else None
            end_block = row.get("block") if end_ts == row["trough_timestamp"] else None
        elif index:
            previous = rows[index - 1]
            start_ts = max(previous["timestamp"], drop["peak_ts"])
            end_ts = min(row["timestamp"], drop["trough_ts"])
            if end_ts <= start_ts:
                continue
            start_price = (drop.get("peak_price") if start_ts == drop["peak_ts"]
                           else previous["close"])
            end_price = (drop.get("trough_price") if end_ts == drop["trough_ts"]
                         else row["close"])
            start_block = previous.get("block") if start_ts == previous["timestamp"] else None
            end_block = row.get("block") if end_ts == row["timestamp"] else None
        else:
            continue
        if start_price is None or end_price is None:
            continue
        fall = max(float(start_price) - float(end_price), 0.0)
        if fall <= 0:
            continue
        candidates.append({
            "index": index, "start_ts": start_ts, "end_ts": end_ts,
            "start_block": start_block, "end_block": end_block, "fall": fall,
        })
    return candidates


def _steepest_windows(history, drop, target=STEEP_FALL_TARGET, limit=STEEP_HOUR_CAP):
    candidates = _positive_fall_windows(history, drop)
    total_fall = sum(row["fall"] for row in candidates)
    selected = []
    covered = 0.0
    remaining = list(candidates)
    while remaining and len(selected) < limit and (total_fall <= 0 or covered < target * total_fall):
        indexes = {row["index"] for row in selected}
        best = max(
            remaining,
            key=lambda row: (
                row["fall"], row["index"] - 1 in indexes or row["index"] + 1 in indexes,
                -row["index"],
            ),
        )
        remaining.remove(best)
        selected.append(best)
        covered += best["fall"]
    selected.sort(key=lambda row: row["index"])
    share = min(covered / total_fall, 1.0) if total_fall > 0 else 0.0
    return selected, share


def _merge_scan_windows(windows):
    merged = []
    for row in sorted(windows, key=lambda item: item["index"]):
        if merged and row["index"] == merged[-1]["last_index"] + 1:
            merged[-1].update({
                "end_block": row["end_block"], "end_ts": row["end_ts"],
                "last_index": row["index"], "fall": merged[-1]["fall"] + row["fall"],
            })
        else:
            merged.append({**row, "last_index": row["index"]})
    return merged


def _run_evm(cc, report, token, head, unit, budget):
    head_ts = _block_timestamp(budget, head)
    reference = max(head - 1000, 0)
    reference_ts = _block_timestamp(budget, reference) if reference < head else head_ts
    block_time = (head_ts - reference_ts) / max(head - reference, 1)
    block_time = block_time if block_time > 0 else 1.0
    history = []
    price_source = "GeckoTerminal hourly"
    try:
        history = _load_price_history(cc, budget, report, token, head_ts)
        if not history:
            raise RuntimeError("GeckoTerminal returned no hourly prices")
    except FALLBACK_ERRORS:
        history = _load_onchain_price_history(
            cc, budget, report, token, head, head_ts, block_time, unit,
        )
        price_source = "on-chain hourly samples"
    if not history:
        raise RuntimeError("price history returned no prices for the last 7 days")
    drop = largest_drop(history)
    if drop is None:
        return {"status": "no_drop", "cant_check": [], "price_source": price_source}

    windows, _ = _steepest_windows(history, drop)
    whole_drop_window = not windows
    if whole_drop_window:
        windows = [{
            "index": 0, "start_ts": drop["peak_ts"], "end_ts": drop["trough_ts"],
            "start_block": drop.get("peak_block"), "end_block": drop.get("trough_block"),
            "fall": max(float(drop.get("peak_price") or 1) -
                        float(drop.get("trough_price") or 0), 1.0),
        }]
    base_chunk = getattr(getattr(budget, "rpc", None), "chunk", None)
    if not isinstance(base_chunk, (int, float)):
        base_chunk = (cc.CHAINS.get(report.get("chain")) or {}).get("chunk") or 1
    filtered_chunk = max(int(base_chunk) * 4, 1)

    def scan_estimate(rows):
        merged = _merge_scan_windows(rows)
        lookup_timestamps = {
            row[key.replace("block", "ts")]
            for row in merged for key in ("start_block", "end_block")
            if row.get(key) is None
        }
        scans = 0
        for row in merged:
            start = row.get("start_block")
            end = row.get("end_block")
            if start is None:
                start = max(min(round(head - (head_ts - row["start_ts"]) / block_time), head), 0)
            if end is None:
                end = max(min(round(head - (head_ts - row["end_ts"]) / block_time), head), 0)
            scans += _estimated_scan_calls(
                cc, report, start, max(end, start), chunk=filtered_chunk,
            )
        return scans + len(lookup_timestamps)

    estimated = scan_estimate(windows)
    remaining = max(budget.call_cap - budget.state.get("calls", 0), 0)
    while len(windows) > 1 and estimated > 0.8 * remaining:
        remove = min(windows, key=lambda row: (row["fall"], -row["index"]))
        windows.remove(remove)
        estimated = scan_estimate(windows)
    if estimated > 0.8 * remaining:
        return {
            "status": "unavailable", "drop": drop, "price_source": price_source,
            "cant_check": [
                "couldn't check dump sellers: drop window too long to scan on this RPC "
                f"(~{estimated} calls)"
            ],
        }
    scan_windows = _merge_scan_windows(windows)
    block_cache = {}

    def block_for(timestamp, known):
        if known is not None:
            return known
        if timestamp not in block_cache:
            block_cache[timestamp] = _block_at(budget, timestamp, head, head_ts, block_time)
        return block_cache[timestamp]

    for row in scan_windows:
        row["start_block"] = block_for(row["start_ts"], row.get("start_block"))
        row["end_block"] = max(
            block_for(row["end_ts"], row.get("end_block")), row["start_block"],
        )
        if row["start_ts"] == drop["peak_ts"] and drop.get("peak_block") is None:
            drop["peak_block"] = row["start_block"]
        if row["end_ts"] == drop["trough_ts"] and drop.get("trough_block") is None:
            drop["trough_block"] = row["end_block"]
    swaps = set()
    pools = set()
    v4_ids = set()
    manager = None
    token_logs = []
    additions = set()
    removals = []
    v4_additions = set()
    for window in scan_windows:
        start, end = window["start_block"], window["end_block"]
        window_swaps, window_pools, window_v4_ids, window_manager = _swap_transactions(
            cc, budget, report, start, end, chunk=filtered_chunk,
        )
        swaps.update(window_swaps)
        pools.update(window_pools)
        v4_ids.update(window_v4_ids)
        manager = window_manager or manager
        logs, complete = budget.logs(
            {"address": token, "topics": [cc.TRANSFER]}, start, end,
            cap=DUMP_LOG_CAP, chunk=filtered_chunk,
        )
        if not complete:
            raise RuntimeError("token transfer log cap reached")
        token_logs.extend(logs)
        additions.update(_liquidity_add_transactions(
            cc, budget, window_pools, start, end, chunk=filtered_chunk,
        ))
        window_removals, window_v4_additions = _liquidity_removals(
            cc, budget, report, token, start, end, unit, window_pools, window_v4_ids,
            window_manager, chunk=filtered_chunk,
        )
        removals.extend(window_removals)
        v4_additions.update(window_v4_additions)
    routers = creator_network._router_addresses(cc, report.get("chain"))
    pool_targets = set(pools) | ({manager.lower()} if manager and v4_ids else set())
    sellers = aggregate_sellers(
        token_logs, pool_targets, routers, swaps, unit,
        excluded_transactions=additions | v4_additions,
    )
    excluded_upstream = _excluded_upstream(cc, budget, report) if sellers else set()
    result = explain_from_data(
        drop, sellers, report, removals,
        coin_reserve_at_peak=drop.get("coin_reserve_at_peak"),
        implied_volume=_implied_drop_volume(history, drop),
        excluded_upstream=excluded_upstream,
        scan_hours=len(windows),
    )
    result["price_source"] = price_source
    result["scan_hours"] = len(windows)
    result["whole_drop_window"] = whole_drop_window
    total_fall = sum(row["fall"] for row in _positive_fall_windows(history, drop))
    if total_fall <= 0 and whole_drop_window:
        total_fall = windows[0]["fall"]
    result["scan_fall_share"] = min(
        sum(row["fall"] for row in windows) / total_fall, 1.0,
    ) if total_fall > 0 else 0.0
    return result


def _failure_reason(error):
    if isinstance(error, creator_network.CallCapReached):
        return "call cap reached"
    if isinstance(error, TimeoutError):
        return "deadline reached"
    text = str(error).strip()
    return text[:160] if text else type(error).__name__


def add_evm_dump_explainer(cc, rpc, report, token, head, unit, clock=time.monotonic):
    started = clock()
    state = _blank()
    report["dump_explainer"] = state
    budget = creator_network.BudgetRpc(
        rpc, started + DUMP_SECONDS, DUMP_CALL_CAP, state, clock=clock,
    )
    try:
        result = _run_evm(cc, report, token, head, unit, budget)
        result.update({
            "calls": state["calls"], "retries": state["retries"], "capped": state["capped"],
        })
        report["dump_explainer"] = result
        notes = report.setdefault("notes", [])
        notes.extend(note for note in result.get("notes") or [] if note not in notes)
        if result.get("flag"):
            report.setdefault("extra_flags", []).append(result["flag"])
    except FALLBACK_ERRORS + (TimeoutError,) as error:
        state["cant_check"] = [f"couldn't check dump sellers: {_failure_reason(error)}"]
    finally:
        result = report["dump_explainer"]
        result["seconds"] = round(max(clock() - started, 0.0), 3)
        result.setdefault("calls", state["calls"])
        result.setdefault("retries", state["retries"])
        result["capped"] = result.get("capped", False) or state["capped"]
    return report["dump_explainer"]


def add_solana_dump_explainer(report):
    report["dump_explainer"] = {
        "status": "unavailable",
        "cant_check": ["couldn't check dump sellers: Solana not supported yet"],
        "calls": 0,
        "retries": 0,
        "seconds": 0.0,
        "capped": False,
    }
    return report["dump_explainer"]


def _pct(value):
    if 0 < value < 0.01:
        return "<1%"
    if 0.995 <= value < 1:
        return ">99%"
    return f"{value:.0%}"


def _when(timestamp):
    return time.strftime("%Y-%m-%d %H:%MZ", time.gmtime(timestamp))


def _amount_text(value):
    for threshold, suffix in ((10**15, "Q"), (10**12, "T"), (10**9, "B"),
                              (10**6, "M"), (10**3, "K")):
        if abs(value) >= threshold:
            return f"{value / threshold:.3g}{suffix}"
    return f"{value:,.4g}"


def _event_amounts_text(event):
    amounts = event.get("amounts") or []
    return " + ".join(
        f"{_amount_text(row['amount'])} {row['symbol']}"
        for row in amounts if row.get("amount", 0) > 0 and row.get("symbol")
    )


def _liquidity_text(events):
    if not events:
        return "no liquidity removed in those hours"
    if len(events) == 1:
        event = events[0]
        who = "creator network" if event.get("creator_network") else "another wallet"
        amounts = _event_amounts_text(event)
        return f"liquidity removed: {amounts} by {who}" if amounts else f"liquidity removed by {who}"
    network = sum(1 for event in events if event.get("creator_network"))
    if any("size" not in event and "value" not in event for event in events):
        who = ("creator network" if network == len(events) else "other wallets" if not network
               else "creator network and other wallets")
        return (
            f"{len(events)} liquidity removals in those hours "
            f"({network} by creator network); removed by {who}"
        )
    largest = max(events, key=lambda event: event.get("value", event.get("size", -1)))
    who = "creator network" if largest.get("creator_network") else "another wallet"
    amounts = _event_amounts_text(largest)
    largest_text = f"largest took {amounts} by {who}" if amounts else f"largest by {who}"
    return (
        f"{len(events)} liquidity removals in those hours "
        f"({network} by creator network); {largest_text}"
    )


def _concentration_text(row):
    label = row["label"]
    if label == "no sellers":
        return label
    if label == "one seller":
        return f"one wallet dominates ({_pct(row['top_seller_share'])} of sold)"
    if label == "a few":
        return f"a few wallets dominate (top 5: {_pct(row['top5_share'])})"
    return f"{label} (top 5: {_pct(row['top5_share'])})"


def card_lines(report):
    result = report.get("dump_explainer") or {}
    if result.get("status") == "no_drop":
        source = result.get("price_source")
        suffix = f" (price source: {source})" if source else ""
        return [f"Dump explained: no drop of 30%+ in the last 7 days{suffix}"]
    if result.get("status") != "explained":
        return []
    drop = result["drop"]
    classes = result["classes"]
    count = result["seller_count"]
    def class_text(name, label, suffix=""):
        row = classes[name]
        return (f"{label} {_pct(row['share'])}{suffix}" if row.get("checked", True)
                else f"{label} not checked")

    class_parts = [
        class_text("early_buyers", "early buyers", " of sold"),
        class_text("creator_network", "creator network"),
        class_text("funded_clusters", "funded clusters"),
    ]
    if classes["busy_clusters"]["sold"]:
        class_parts.append(class_text("busy_clusters", "busy clusters"))
    if classes["token_contract_tax"]["sold"]:
        class_parts.append(class_text("token_contract_tax", "token contract (tax)"))
    class_parts.append(class_text("other", "others"))
    source = result.get("price_source")
    source_text = f"; price source: {source}" if source else ""
    scan_hours = result.get("scan_hours")
    if result.get("whole_drop_window"):
        scan_text = "sellers in the whole drop window: "
    elif scan_hours:
        scan_text = (
            f"sellers in the {scan_hours} steepest hour{'s' if scan_hours != 1 else ''}, "
            f"{_pct(result.get('scan_fall_share', 0))} of the gross fall: "
        )
    else:
        scan_text = ""
    return [
        f"Dump explained: -{drop['drop_share']:.0%} from {_when(drop['peak_ts'])} to "
        f"{_when(drop['trough_ts'])}; {scan_text}{count} seller{'s' if count != 1 else ''}; "
        f"{', '.join(class_parts)}; {_concentration_text(result['concentration'])}; "
        f"{_liquidity_text(result['liquidity_removals'])}{source_text}."
    ]
