"""Bounded sent-transaction history for EVM and Solana wallets."""
import time


WALLET_TX_CAP = 40
EVM_NONCE_PROBES = 8
NO_ARCHIVE = "couldn't check: RPC has no archive nonce history"


def _int(value):
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.startswith("0x"):
        return int(value, 16)
    return int(value or 0)


def _state(state):
    state = state if state is not None else {}
    state.setdefault("calls", 0)
    state.setdefault("capped", False)
    state.setdefault("budget_capped", False)
    state.setdefault("cant_check", [])
    return state


def _cant(state, text):
    if text not in state["cant_check"]:
        state["cant_check"].append(text)


def evm_sent_transactions(rpc, wallet, head=None, deadline=None, state=None, cap=WALLET_TX_CAP,
                          clock=time.monotonic):
    state = _state(state)
    wallet = wallet.lower()

    def check_time():
        if deadline is not None and clock() >= deadline:
            raise TimeoutError("wallet history deadline reached")

    def call(method, params):
        check_time()
        state["calls"] += 1
        return rpc.call(method, params, deadline=deadline)

    def batch(calls):
        check_time()
        state["calls"] += len(calls)
        return rpc.batch(calls, deadline=deadline)

    rows = {}

    def capped(error):
        state["capped"] = True
        state["budget_capped"] = True
        _cant(state, f"couldn't check: {error}")

    def nonce_failure(error):
        if type(error).__name__ == "PrunedState":
            _cant(state, NO_ARCHIVE)
        else:
            reason = str(error).splitlines()[0][:160]
            _cant(state, f"couldn't check: nonce history read failed: {reason}")

    try:
        try:
            if head is None:
                nonce_hex, head_hex = batch([
                    ("eth_getTransactionCount", [wallet, "latest"]),
                    ("eth_blockNumber", []),
                ])
                head = _int(head_hex)
            else:
                nonce_hex = call("eth_getTransactionCount", [wallet, hex(head)])
        except RuntimeError as error:
            nonce_failure(error)
            return []
        nonce_count = _int(nonce_hex)
        first_nonce = max(nonce_count - cap, 0)
        state["capped"] = state["capped"] or nonce_count > cap
        if first_nonce >= nonce_count:
            return []

        counts = {0: 0, head: nonce_count}
        known_blocks = sorted(counts)
        targets = list(range(first_nonce, nonce_count))
        pinned = {}
        archive_confirmed = False

        def bracket(nonce):
            lo = None
            for block in known_blocks:
                if counts[block] <= nonce:
                    lo = block
                else:
                    return lo, block
            return lo, None

        while len(pinned) < len(targets):
            probes = {0} if not archive_confirmed else set()
            for nonce in targets:
                if nonce in pinned:
                    continue
                lo, hi = bracket(nonce)
                if lo is None:
                    if archive_confirmed:
                        pinned[nonce] = 0
                    continue
                if hi is None:
                    continue
                width = hi - lo
                if width == 1:
                    pinned[nonce] = hi
                    continue
                probe_count = min(EVM_NONCE_PROBES, width - 1)
                probes.update(
                    lo + width * index // (probe_count + 1)
                    for index in range(1, probe_count + 1)
                )
            if len(pinned) == len(targets) or not probes:
                break
            probe_blocks = sorted(probes)
            try:
                answers = batch([
                    ("eth_getTransactionCount", [wallet, hex(block)])
                    for block in probe_blocks
                ])
            except RuntimeError as error:
                nonce_failure(error)
                state["capped"] = state["capped"] or archive_confirmed
                break
            except TimeoutError as error:
                capped(error)
                break
            for block, answer in zip(probe_blocks, answers):
                counts[block] = _int(answer)
            known_blocks = sorted(counts)
            archive_confirmed = archive_confirmed or 0 in probe_blocks

        pinned_blocks = sorted(set(pinned.values()))
        block_rows = {}
        if pinned_blocks:
            size = max(getattr(rpc, "batch_size", 20), 1)
            for offset in range(0, len(pinned_blocks), size):
                part = pinned_blocks[offset:offset + size]
                try:
                    answers = batch([
                        ("eth_getBlockByNumber", [hex(block), True])
                        for block in part
                    ])
                except (RuntimeError, TimeoutError) as error:
                    capped(error)
                    break
                block_rows.update(zip(part, answers))

        def resolve(nonce, block):
            block_row = block_rows[block] or {}
            transactions = block_row.get("transactions", [])
            hit = next((tx for tx in transactions
                        if (tx.get("from") or "").lower() == wallet and _int(tx.get("nonce")) == nonce), None)
            if hit is None:
                authorized = any(
                    (tx.get("from") or "").lower() == wallet and _int(tx.get("type")) == 4
                    and any(authorization.get("nonce") is not None
                            and _int(authorization["nonce"]) == nonce
                            for authorization in (tx.get("authorizationList") or []))
                    for tx in transactions
                )
                if authorized:
                    return
                _cant(state, "couldn't check: transaction for a pinned nonce was missing from its block")
                return
            input_data = hit.get("input") or "0x"
            row = {
                "nonce": nonce,
                "block": block,
                "ts": _int(block_row.get("timestamp")),
                "to": (hit.get("to") or "").lower() or None,
                "value": _int(hit.get("value")),
                "input4": input_data[:10] if len(input_data) >= 10 else input_data,
                "hash": hit.get("hash"),
                "creates": None,
            }
            rows[nonce] = row
            if hit.get("to") is None and hit.get("hash"):
                receipt = call("eth_getTransactionReceipt", [hit["hash"]])
                created = (receipt or {}).get("contractAddress")
                row["creates"] = created.lower() if created else None

        for nonce in reversed(targets):
            block = pinned.get(nonce)
            if block is None or block not in block_rows:
                continue
            try:
                resolve(nonce, block)
            except (RuntimeError, TimeoutError) as error:
                capped(error)
                break
    except TimeoutError as error:
        capped(error)

    return [rows[nonce] for nonce in sorted(rows)]


def _solana_keys(message):
    out = []
    for key in message.get("accountKeys") or []:
        out.append(key.get("pubkey") if isinstance(key, dict) else key)
    return out


def solana_sent_transactions(call, wallet, deadline=None, state=None, cap=WALLET_TX_CAP,
                             call_cap=None, clock=time.monotonic):
    state = _state(state)

    def request(method, params):
        if deadline is not None and clock() >= deadline:
            state["budget_capped"] = True
            raise TimeoutError("wallet history deadline reached")
        if call_cap is not None and state["calls"] >= call_cap:
            state["budget_capped"] = True
            raise TimeoutError("wallet history call cap reached")
        state["calls"] += 1
        return call(method, params)

    rows = []
    try:
        sigs = request("getSignaturesForAddress", [wallet, {"limit": cap + 1}]) or []
        state["capped"] = state["capped"] or len(sigs) > cap
        opts = {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 1}
        for sig in sigs[:cap]:
            tx = request("getTransaction", [sig["signature"], opts])
            if not tx:
                continue
            message = ((tx.get("transaction") or {}).get("message") or {})
            keys = message.get("accountKeys") or []
            signed = any((key.get("pubkey") == wallet and key.get("signer")) if isinstance(key, dict)
                         else i == 0 and key == wallet for i, key in enumerate(keys))
            if not signed:
                continue
            transfers = []
            programs = []
            instructions = list(message.get("instructions") or [])
            for inner in (tx.get("meta") or {}).get("innerInstructions") or []:
                instructions.extend(inner.get("instructions") or [])
            for instruction in instructions:
                if not isinstance(instruction, dict):
                    continue
                program = instruction.get("programId")
                if program and program not in programs:
                    programs.append(program)
                parsed = instruction.get("parsed") or {}
                info = parsed.get("info") or {}
                if parsed.get("type") in ("transfer", "transferWithSeed") and info.get("source") == wallet:
                    lamports = info.get("lamports", info.get("amount"))
                    if lamports is not None and info.get("destination"):
                        transfers.append({"to": info["destination"], "lamports": _int(lamports)})
            meta = tx.get("meta") or {}
            account_keys = _solana_keys(message)
            wallet_index = account_keys.index(wallet) if wallet in account_keys else None
            change = None
            if wallet_index is not None:
                before = meta.get("preBalances") or []
                after = meta.get("postBalances") or []
                if wallet_index < len(before) and wallet_index < len(after):
                    change = _int(after[wallet_index]) - _int(before[wallet_index])
            rows.append({
                "signature": sig["signature"],
                "slot": tx.get("slot", sig.get("slot")),
                "ts": tx.get("blockTime", sig.get("blockTime")),
                "transfers": transfers,
                "programs": programs,
                "balance_change": change,
            })
        return rows
    except (RuntimeError, TimeoutError) as error:
        _cant(state, f"couldn't check: {type(error).__name__}: {error}")
        return rows
