"""Bounded creator fee-flow and funding-network checks."""
import collections
import inspect
import threading
import time

import wallet_history


CREATOR_NETWORK_SECONDS = 150
CREATOR_NETWORK_CALL_CAP = 6_000
SOLANA_CREATOR_NETWORK_CALL_CAP = 80
RELATED_WALLETS_CAP = 6
RELATED_DETAIL_CAP = 12
FUNDED_WALLET_TX_CAP = 20
MANY_CALLERS = 20
ETH_CALL_GAS = "0x1c9c380"
FEE_FLOW_BUDGET_FRACTION = 0.35
FUNDED_SCAN_BUDGET_FRACTION = 0.35
CONTRACT_BUDGET_FRACTION = 0.30
OWNER = "0x8da5cb5b"
PENDING_OWNER = "0xe30c3978"
GET_MIN_DELAY = "0xf27a0c92"
ROLE_GETTERS = {
    "proposer": "0x8f61f4f5",
    "canceller": "0xb08e51c0",
    "executor": "0x07bd0265",
    "admin": "0x75b238fc",
    "default admin": "0xa217fddf",
}
ROLE_GRANTED_TOPIC = "0x2f8788117e7eff1d82e926ec794901d17c78024a50270940304540a733656f0d"
ROLE_GRANTED_PREFIX = ROLE_GRANTED_TOPIC[:10]
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
WETH_WITHDRAWAL_TOPIC = "0x7fcf532c15f0a6db0bd6d0e038bea71d30d808c7d98cb3bf7268a95bf5081b65"
UNIVERSAL_ROUTERS = {
    "ethereum": {
        "0x66a9893cc07d91d95644aedd05d03f95e1dba8af",
        "0x4c82d1fbfe28c977cbb58d8c7ff8fcf9f70a2cca",
        "0x23617e59a5925b2a4bf75d73ff6711cd0b29de85",
        "0xab863e752bf67d8dcdd929eaae9be9dc83fb3bbb",
    },
    "base": {
        "0x6ff5693b99212da76ad316178a184ab56d299b43",
        "0xfdf682f51fe81aa4898f0ae2163d8a55c127fbc7",
        "0xd6145b2d3f379919e8cdeda7b97e37c4b2ca9c40",
    },
    "bsc": {
        "0x1906c1d672b88cd1b9ac7593301ca990f94eae07",
        "0x8b844f885672f333bc0042cb669255f93a4c1e6b",
        "0xdc264714f68d84cf29bc605589405e78bdbe7c9f",
    },
    "robinhood": {
        "0x8876789976decbfcbbbe364623c63652db8c0904",
        "0x204faca1764b154221e35c0d20abb3c525710498",
    },
    "elysium": {
        "0x1b341fdd55d56f8e08409a2c25ddfad93eb03c1a",
        "0xa13f7611115752deb2b13813bdde16a5073e4b45",
    },
    "hyperevm": {
        "0x9afe3c497e19501db228f28cdbdd29bc98f65dba",
        "0xed270a1bcdc63cf1356d695e7f40961d4819d6bf",
    },
}
NATIVE = {
    "ethereum": "ETH",
    "base": "ETH",
    "bsc": "BNB",
    "robinhood": "ETH",
    "elysium": "HYPE",
    "hyperevm": "HYPE",
    "solana": "SOL",
}


class CallCapReached(TimeoutError):
    pass


class BudgetRpc:
    def __init__(self, rpc, deadline, call_cap, state, clock=time.monotonic):
        self.rpc = rpc
        self.deadline = deadline
        self.call_cap = call_cap
        self.state = state
        self.clock = clock
        self.batch_size = getattr(rpc, "batch_size", 20)
        self._lock = threading.Lock()

    @staticmethod
    def _accepts(method, keyword):
        parameters = inspect.signature(method).parameters.values()
        return any(
            parameter.name == keyword or parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in parameters
        )

    def _take(self, count, retry=False):
        with self._lock:
            if self.clock() >= self.deadline:
                self.state["capped"] = True
                raise TimeoutError("creator-network deadline reached")
            if self.state["calls"] + count > self.call_cap:
                self.state["capped"] = True
                raise CallCapReached("creator-network call cap reached")
            self.state["calls"] += count
            if retry:
                self.state["retries"] = self.state.get("retries", 0) + count

    def _retry(self, count):
        self._take(count, retry=True)

    def call(self, method, params, deadline=None):
        self._take(1)
        kwargs = {"deadline": min(deadline or self.deadline, self.deadline)}
        if self._accepts(self.rpc.call, "retry_hook"):
            kwargs["retry_hook"] = self._retry
        return self.rpc.call(method, params, **kwargs)

    def batch(self, calls, deadline=None):
        self._take(len(calls))
        kwargs = {"deadline": min(deadline or self.deadline, self.deadline)}
        if self._accepts(self.rpc.batch, "retry_hook"):
            kwargs["retry_hook"] = self._retry
        return self.rpc.batch(calls, **kwargs)

    def call_once(self, method, params, deadline=None):
        self._take(1)
        if not hasattr(self.rpc, "call_once"):
            raise RuntimeError("RPC has no one-shot call helper")
        kwargs = {"deadline": min(deadline or self.deadline, self.deadline)}
        if self._accepts(self.rpc.call_once, "retry_hook"):
            kwargs["retry_hook"] = self._retry
        return self.rpc.call_once(method, params, **kwargs)

    def logs(self, flt, frm, to, cap=None, chunk=None):
        try:
            kwargs = {"cap": cap, "deadline": self.deadline, "charge": self._take}
            if self._accepts(self.rpc.logs, "retry_charge"):
                kwargs["retry_charge"] = self._retry
            if chunk is not None and self._accepts(self.rpc.logs, "chunk"):
                kwargs["chunk"] = chunk
            return self.rpc.logs(flt, frm, to, **kwargs)
        except TimeoutError:
            self.state["capped"] = True
            raise


def _blank():
    return {
        "claims": [],
        "fees_claimed": 0.0,
        "sends": [],
        "related_contracts": [],
        "related_contracts_total": 0,
        "related_contracts_deployed": 0,
        "related_contracts_controlled": 0,
        "contract_histories_skipped": 0,
        "calls": 0,
        "retries": 0,
        "seconds": 0.0,
        "capped": False,
        "cant_check": [],
    }


def _int(value):
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.startswith("0x"):
        return int(value, 16)
    return int(value or 0)


def _address(value):
    if not isinstance(value, str) or not value.startswith("0x") or len(value) < 42:
        return None
    address = "0x" + value[-40:].lower()
    return None if int(address[2:], 16) == 0 else address


def _amount(value):
    return f"{value:,.4g}"


def _has_code(code):
    return code not in (None, "", "0x", "0x0") and not code.lower().startswith("0xef0100")


def _eth_calls(rpc, calls, failures=None):
    batch = [
        ("eth_call", [{"to": to, "data": data, "gas": ETH_CALL_GAS}, "latest"])
        for to, data in calls
    ]
    answers = []
    size = max(getattr(rpc, "batch_size", 20), 1)
    for offset in range(0, len(batch), size):
        part = batch[offset:offset + size]
        try:
            answers.extend(rpc.batch(part))
            continue
        except RuntimeError:
            pass
        for item in part:
            try:
                answer = rpc.batch([item])
            except RuntimeError:
                answer = []
                if failures is not None:
                    failures.append(item)
            answers.append(answer[0] if answer else None)
    return answers


def _codes(rpc, addresses, cache):
    addresses = list(dict.fromkeys(address for address in addresses if address))
    missing = [address for address in addresses if address not in cache]
    if missing:
        answers = []
        size = max(getattr(rpc, "batch_size", 20), 1)
        calls = [("eth_getCode", [address, "latest"]) for address in missing]
        for offset in range(0, len(calls), size):
            answers.extend(rpc.batch(calls[offset:offset + size]))
        cache.update(zip(missing, (answer or "0x" for answer in answers)))
    return {address: cache[address] for address in addresses}


def _labels(r):
    funding = r.get("creator_funding") or {}
    hop1 = (funding.get("funder") or "").lower()
    hop2 = (funding.get("funder_of_funder") or "").lower()
    early = {
        (row.get("funder") or "").lower()
        for row in r.get("clusters") or []
        if (row.get("funder") or "").startswith("0x")
    }
    early.update(
        (row.get("funder") or "").lower()
        for row in ((r.get("launch") or {}).get("funding_details") or {}).values()
        if (row.get("funder") or "").startswith("0x")
    )
    return hop1, hop2, early


def _router_addresses(cc, chain):
    import contract_traps

    routers = {contract_traps.ROUTER_BY_CHAIN.get(chain)} | UNIVERSAL_ROUTERS.get(chain, set())
    for registry_name in ("LABELS", "KNOWN_INFRA"):
        registry = getattr(cc, registry_name, {})
        entries = registry.get(chain, registry) if isinstance(registry, dict) else {}
        entries = entries if isinstance(entries, dict) else {}
        routers.update(
            address.lower()
            for address, label in entries.items()
            if isinstance(address, str) and isinstance(label, dict)
            and str(label.get("kind", "")).lower() == "router"
        )
    return routers - {None}


def _profile_labels(cc, rpc, destinations, hop1, hop2, early, routers=None, code_cache=None,
                    trace_unavailable=None):
    destinations = list(dict.fromkeys(x for x in destinations if x))
    routers = routers or set()
    if not destinations:
        return {}
    calls = []
    for destination in destinations:
        calls.extend([
            ("eth_getTransactionCount", [destination, "latest"]),
            ("eth_getCode", [destination, "latest"]),
        ])
    answers = rpc.batch(calls)
    out = {}
    for i, destination in enumerate(destinations):
        nonce = _int(answers[i * 2])
        code = answers[i * 2 + 1] or "0x"
        if code_cache is not None:
            code_cache[destination] = code
        caller_count = None
        if destination not in routers and code not in ("0x", None) and nonce < cc.EXCHANGE_NONCE:
            try:
                traces = rpc.call_once("trace_filter", [{
                    "fromBlock": "0x0", "toBlock": "latest", "toAddress": [destination],
                    "after": 0, "count": MANY_CALLERS + 1,
                }])
                callers = {(trace.get("action") or {}).get("from") for trace in traces or []}
                caller_count = len(callers - {None})
            except TimeoutError:
                raise
            except (RuntimeError, OSError) as error:
                if trace_unavailable is not None:
                    message = str(error).lower()
                    trace_unavailable[destination] = (
                        "-32601" in message or "method not found" in message
                        or "trace_filter" in message
                        and ("does not exist" in message or "not available" in message)
                    )
        if destination in routers:
            label = "swap via router"
        elif destination == hop1:
            label = "creator's funder (hop1)"
        elif destination == hop2:
            label = "funder's funder (hop2)"
        elif destination in early:
            label = "early-buyer funder"
        elif nonce >= cc.EXCHANGE_NONCE or caller_count is not None and caller_count >= MANY_CALLERS:
            label = "likely a bridge, relay or exchange"
        elif nonce <= 5 and code in ("0x", None):
            label = "fresh wallet"
        elif code not in ("0x", None) and nonce >= cc.BUSY_NONCE:
            label = "likely a bridge, relay or exchange"
        else:
            label = "wallet" if code in ("0x", None) else "contract"
        out[destination] = {"label": label, "nonce": nonce, "code": code, "caller_count": caller_count}
    return out


def _claims(rpc, creator, transactions, unit, token=None, routers=None, failures=None):
    routers = routers or set()
    repeated = collections.Counter(
        row["to"] for row in transactions
        if row.get("to") and row["to"] not in routers and not row.get("value")
    )
    candidates = [
        row for row in transactions
        if row.get("to") and row["to"] not in routers and not row.get("value")
        and repeated[row["to"]] >= 2
    ]
    if not candidates:
        return [], 0.0
    if token:
        receipts = rpc.batch([
            ("eth_getTransactionReceipt", [row["hash"]]) for row in candidates
        ])
        creator_topic = "0x" + "00" * 12 + creator[2:]
        kept = []
        for row, receipt in zip(candidates, receipts):
            if receipt is None:
                if failures is not None:
                    failures.append(row)
                continue
            logs = receipt.get("logs") or []
            if any(
                len(log.get("topics") or []) >= 2
                and (log["topics"][0] or "").lower() == WETH_WITHDRAWAL_TOPIC
                and (log["topics"][1] or "").lower() == creator_topic
                for log in logs
            ):
                continue
            if any(
                len(log.get("topics") or []) >= 2
                and (log["topics"][0] or "").lower() == TRANSFER_TOPIC
                and (log["topics"][1] or "").lower() == creator_topic
                for log in logs
            ):
                continue
            kept.append(row)
        candidates = kept
    if not candidates:
        return [], 0.0
    blocks = sorted({row["block"] for row in candidates})
    calls = []
    for block in blocks:
        calls.extend([
            ("eth_getBalance", [creator, hex(max(block - 1, 0))]),
            ("eth_getBalance", [creator, hex(block)]),
        ])
    balances = rpc.batch(calls)
    rises = {
        block: max(_int(balances[i * 2 + 1]) - _int(balances[i * 2]), 0)
        for i, block in enumerate(blocks)
    }
    claims = []
    counted = set()
    for row in candidates:
        rise = rises[row["block"]]
        if rise <= 0:
            continue
        claims.append({
            "block": row["block"], "to": row["to"], "input4": row["input4"], "hash": row["hash"],
            "balance_rise": rise / unit,
        })
        counted.add(row["block"])
    return claims, sum(rises[block] for block in counted) / unit


def _history(wallet, rpc, head, deadline, history_state, cache, code_cache, result,
             cap=wallet_history.WALLET_TX_CAP, clock=time.monotonic):
    if not wallet:
        return []
    if wallet not in cache:
        code = _codes(rpc, [wallet], code_cache)[wallet]
        if _has_code(code):
            cache[wallet] = []
            result["contract_histories_skipped"] += 1
            return cache[wallet]
        cache[wallet] = wallet_history.evm_sent_transactions(
            rpc, wallet, head=head, deadline=deadline, state=history_state, cap=cap, clock=clock,
        )
    return cache[wallet]


def _deployer_label(deployer, creator, hop1, hop2):
    if deployer == creator:
        return "the creator wallet"
    if deployer == hop1:
        return "the creator's funder's wallet"
    if deployer == hop2:
        return "the creator's funder's funder"
    return "a fresh wallet funded by the creator's network"


def _network_labels(creator, hop1, hop2, funded):
    labels = {
        creator: "the creator wallet",
        hop1: "the creator's funder's wallet",
        hop2: "the creator's funder's funder",
    }
    labels.pop("", None)
    for wallet in funded:
        labels.setdefault(wallet, "a fresh wallet funded by the creator's network")
    return labels


def _called_contracts(rpc, histories, token, routers, code_cache):
    candidates = {}
    for wallet, transactions in histories.items():
        for row in transactions:
            contract = (row.get("to") or "").lower()
            if not contract or contract == token or contract in routers:
                continue
            candidate = candidates.setdefault(contract, {"callers": [], "block": row["block"]})
            candidate["block"] = max(candidate["block"], row["block"])
            if wallet not in candidate["callers"]:
                candidate["callers"].append(wallet)
    codes = _codes(rpc, candidates, code_cache)
    return {
        contract: candidate for contract, candidate in candidates.items()
        if _has_code(codes[contract])
    }


def _read_contracts(rpc, candidates, network_labels, head):
    details = {}
    contracts = list(candidates)
    errors = []
    item_failures = []
    per_batch = max(getattr(rpc, "batch_size", 20) // 2, 1)
    for offset in range(0, len(contracts), per_batch):
        part = contracts[offset:offset + per_batch]
        calls = [
            (contract, selector)
            for contract in part
            for selector in (OWNER, PENDING_OWNER)
        ]
        try:
            answers = _eth_calls(rpc, calls, item_failures)
        except (RuntimeError, TimeoutError) as error:
            errors.append(error)
            break
        for index, contract in enumerate(part):
            owner = _address(answers[index * 2])
            pending_owner = _address(answers[index * 2 + 1])
            candidate = candidates[contract]
            details[contract] = {
                "address": contract,
                "deployer": candidate.get("deployer"),
                "deployer_label": candidate.get("deployer_label"),
                "block": candidate["block"],
                "deployment_block": candidate.get("deployment_block"),
                "owner": owner,
                "owner_label": network_labels.get(owner, "wallet") if owner else None,
                "owner_in_network": owner in network_labels if owner else False,
                "pending_owner": pending_owner,
                "min_delay": None,
                "roles": {},
                "token_share": 0.0,
                "called_by": candidate.get("callers", []),
                "found_by": ["deployed by"] if candidate.get("deployer") else [],
            }

    if not errors:
        detail_contracts = list(details)
        per_batch = max(getattr(rpc, "batch_size", 20), 1)
        for offset in range(0, len(detail_contracts), per_batch):
            part = detail_contracts[offset:offset + per_batch]
            try:
                answers = _eth_calls(
                    rpc, [(contract, GET_MIN_DELAY) for contract in part], item_failures,
                )
            except (RuntimeError, TimeoutError) as error:
                errors.append(error)
                break
            for contract, answer in zip(part, answers):
                details[contract]["min_delay"] = (
                    _int(answer) if answer not in (None, "0x") else None
                )

    timelocks = [contract for contract in contracts if contract in details
                 and details[contract]["min_delay"] is not None]
    role_hashes = {}
    if timelocks and not errors:
        role_calls = []
        role_keys = []
        for contract in timelocks:
            for name, selector in ROLE_GETTERS.items():
                role_calls.append((contract, selector))
                role_keys.append((contract, name))
        try:
            role_answers = _eth_calls(rpc, role_calls, item_failures)
        except (RuntimeError, TimeoutError) as error:
            errors.append(error)
        else:
            for key, answer in zip(role_keys, role_answers):
                if isinstance(answer, str) and len(answer) == 66:
                    role_hashes[(key[0], answer.lower())] = key[1]

            account_topics = ["0x" + "00" * 12 + wallet[2:] for wallet in network_labels]
            logs = []
            try:
                start = min(
                    candidates[contract].get("deployment_block", candidates[contract]["block"])
                    for contract in timelocks
                )
                log_filter = {
                    "address": timelocks[0] if len(timelocks) == 1 else timelocks,
                    "topics": [ROLE_GRANTED_TOPIC, None, account_topics],
                }
                logs, _ = rpc.logs(log_filter, start, head)
            except (RuntimeError, TimeoutError, OSError) as error:
                errors.append(error)
            else:
                roles = collections.defaultdict(lambda: collections.defaultdict(list))
                for log in logs:
                    contract = (log.get("address") or (
                        timelocks[0] if len(timelocks) == 1 else ""
                    )).lower()
                    topics = log.get("topics") or []
                    if (contract not in details or len(topics) < 3
                            or not topics[0].lower().startswith(ROLE_GRANTED_PREFIX)):
                        continue
                    account = _address(topics[2])
                    if account not in network_labels:
                        continue
                    name = role_hashes.get((contract, topics[1].lower()), topics[1].lower())
                    if account not in roles[contract][name]:
                        roles[contract][name].append(account)
                for contract, contract_roles in roles.items():
                    details[contract]["roles"] = dict(contract_roles)
                if any(
                    candidates[contract].get("deployment_block") is None
                    for contract in timelocks
                ):
                    errors.append(RuntimeError(
                        f"roles granted before block {start} not checked"
                    ))

    for detail in details.values():
        controllers = []
        for account in (detail["owner"], detail["pending_owner"]):
            if account in network_labels and account not in controllers:
                controllers.append(account)
        for holders in detail["roles"].values():
            for account in holders:
                if account not in controllers:
                    controllers.append(account)
        if controllers:
            detail["controlled_by"] = controllers
            detail["found_by"].append("controlled by")
    if item_failures:
        errors.insert(0, RuntimeError(f"{len(item_failures)} contract reads failed"))
    if not errors:
        return details, None
    if len(errors) == 1:
        return details, errors[0]
    return details, RuntimeError("; ".join(str(error) for error in errors))


def add_evm_creator_network(cc, rpc, r, token, head, token_unit, total, clock=time.monotonic,
                            native_unit=10**18):
    started = clock()
    result = _blank()
    r["creator_network"] = result
    deadline = started + CREATOR_NETWORK_SECONDS
    fee_deadline = started + CREATOR_NETWORK_SECONDS * FEE_FLOW_BUDGET_FRACTION
    funded_deadline = fee_deadline + CREATOR_NETWORK_SECONDS * FUNDED_SCAN_BUDGET_FRACTION
    early_call_cap = int(CREATOR_NETWORK_CALL_CAP * (1 - CONTRACT_BUDGET_FRACTION))
    budget = BudgetRpc(rpc, fee_deadline, early_call_cap, result, clock)
    history_state = {"calls": 0, "capped": False, "cant_check": []}
    contract_stage_reasons = []
    trace_unavailable = {}

    def stage_error(stage, error):
        retries = result["retries"]
        calls = result["calls"]
        if (isinstance(error, TimeoutError) and retries
                and retries / max(calls, 1) >= 0.3):
            prefix = f"couldn't check {stage}"
            result["cant_check"] = [
                note for note in result["cant_check"] if not note.startswith(prefix)
            ]
            suffix = "retry" if retries == 1 else "retries"
            result["cant_check"].append(
                f"{prefix} cut short: RPC throttling ({retries} {suffix})"
            )
            return
        if stage == "related/controlled contracts":
            reasons = (
                str(error).split(";") if isinstance(error, (RuntimeError, TimeoutError))
                else [f"{type(error).__name__}: {str(error)[:160]}"]
            )
            for reason in reasons:
                reason = reason.strip()
                if "contract reads failed" in reason:
                    count = reason.split()[0]
                    reason = f"{count} contract read{'s' if count != '1' else ''} failed"
                elif "token balance reads failed" in reason:
                    count = reason.split()[0]
                    reason = f"{count} token balance read{'s' if count != '1' else ''} failed"
                elif "deadline reached" in reason:
                    reason = "deadline reached"
                elif "call cap reached" in reason:
                    reason = "call cap reached"
                if reason and reason not in contract_stage_reasons:
                    contract_stage_reasons.append(reason)
            prefix = "couldn't check related/controlled contracts"
            result["cant_check"] = [note for note in result["cant_check"] if not note.startswith(prefix)]
            result["cant_check"].append(f"{prefix} fully: " + "; ".join(contract_stage_reasons))
            return
        note = f"couldn't check {stage}: {type(error).__name__}: {str(error)[:160]}"
        if note not in result["cant_check"]:
            result["cant_check"].append(note)

    try:
        try:
            creator = (r.get("creator") or "").lower()
            if not creator:
                result["cant_check"].append("couldn't check: creator wallet was not found")
                return result
            hop1, hop2, early = _labels(r)
            chain = r.get("chain")
            routers = _router_addresses(cc, chain)
            known_infra = cc.KNOWN_INFRA.get(chain, {})
            cache = {}
            code_cache = {}
        except Exception as error:
            stage_error("setup", error)
            return result

        creator_txs = []
        value_txs = []
        try:
            if not _has_code(_codes(budget, [creator], code_cache)[creator]):
                creator_txs = _history(
                    creator, budget, head, fee_deadline, history_state, cache, code_cache, result,
                    clock=clock,
                )
            else:
                result["contract_histories_skipped"] += 1
                result["cant_check"].append(
                    "couldn't check creator wallet history because the creator is a contract"
                )
            receipt_failures = []
            claims, fees_claimed = _claims(
                budget, creator, creator_txs, native_unit, token=token, routers=routers,
                failures=receipt_failures,
            )
            if receipt_failures:
                count = len(receipt_failures)
                result["cant_check"].append(
                    f"couldn't check: {count} fee-claim candidate receipt"
                    f"{'s were' if count != 1 else ' was'} unavailable"
                )
            result["claims"] = claims
            result["fees_claimed"] = fees_claimed
            first_claim_block = min((row["block"] for row in claims), default=None)
            value_txs = [
                row for row in creator_txs
                if row.get("to") and row.get("value", 0) > 0
                and (first_claim_block is None or row["block"] >= first_claim_block)
            ]
            profiles = _profile_labels(
                cc, budget, [row["to"] for row in value_txs], hop1, hop2, early, routers, code_cache,
                trace_unavailable,
            )
            for tx in value_txs:
                profile = profiles[tx["to"]]
                result["sends"].append({
                    "to": tx["to"], "amount": tx["value"] / native_unit, "label": profile["label"],
                    "nonce": profile["nonce"], "block": tx["block"], "hash": tx["hash"],
                })
            funding_sends = [
                row for row in result["sends"]
                if row["label"] in (
                    "creator's funder (hop1)", "funder's funder (hop2)", "early-buyer funder",
                )
                and row["to"] not in routers and row["to"] not in known_infra
                and profiles[row["to"]]["nonce"] < cc.BUSY_NONCE
                and (
                    not _has_code(profiles[row["to"]]["code"])
                    or profiles[row["to"]].get("caller_count") is not None
                    and profiles[row["to"]]["caller_count"] < MANY_CALLERS
                )
            ]
            if claims and funding_sends:
                native = NATIVE.get(chain, "native coin")
                sent = sum(row["amount"] for row in funding_sends)
                details = ", ".join(
                    f"{_amount(row['amount'])} {native} to {row['to']}" for row in funding_sends
                )
                r.setdefault("extra_flags", []).append(
                    f"The creator sent {_amount(sent)} {native} to its funding wallets after claiming "
                    f"{_amount(fees_claimed)} {native} in fees ({details})."
                )
        except Exception as error:
            cache.setdefault(creator, creator_txs)
            stage_error("fee flow", error)

        budget.deadline = funded_deadline
        root_histories = {creator: creator_txs}
        related_wallets = []
        try:
            root_profiles = _profile_labels(
                cc, budget, [wallet for wallet in (hop1, hop2) if wallet],
                hop1, hop2, early, routers, code_cache, trace_unavailable,
            )
            for wallet in (hop1, hop2):
                if not wallet or wallet in known_infra:
                    continue
                profile = root_profiles[wallet]
                if profile["nonce"] >= cc.BUSY_NONCE or _has_code(profile["code"]):
                    continue
                root_histories[wallet] = _history(
                    wallet, budget, head, funded_deadline, history_state, cache, code_cache, result,
                    clock=clock,
                )

            funding_txs = sorted(
                (tx for txs in root_histories.values() for tx in txs
                 if tx.get("to") and tx.get("value", 0) > 0),
                key=lambda tx: (tx["block"], tx["nonce"]), reverse=True,
            )
            funded = list(dict.fromkeys(tx["to"] for tx in funding_txs))
            funded_profiles = _profile_labels(
                cc, budget, funded, hop1, hop2, early, routers, code_cache, trace_unavailable,
            )
            for wallet in funded:
                profile = funded_profiles[wallet]
                if wallet in routers or wallet == token or wallet in known_infra:
                    continue
                if wallet in (hop1, hop2) and profile["nonce"] >= cc.BUSY_NONCE:
                    continue
                if _has_code(profile["code"]):
                    continue
                if profile["nonce"] >= cc.EXCHANGE_NONCE:
                    continue
                if len(related_wallets) < RELATED_WALLETS_CAP:
                    related_wallets.append(wallet)
            for wallet in related_wallets:
                root_histories.setdefault(wallet, _history(
                    wallet, budget, head, funded_deadline, history_state, cache, code_cache, result,
                    cap=FUNDED_WALLET_TX_CAP, clock=clock,
                ))

            for send, tx in zip(result["sends"], value_txs):
                if send["label"] != "fresh wallet" or tx["to"] not in related_wallets:
                    continue
                next_txs = [x for x in root_histories.get(tx["to"], [])
                            if x.get("to") and x.get("value", 0) > 0]
                next_profiles = _profile_labels(
                    cc, budget, [x["to"] for x in next_txs], hop1, hop2, early, routers, code_cache,
                    trace_unavailable,
                )
                send["next_hop"] = [
                    {"to": x["to"], "amount": x["value"] / native_unit,
                     "label": next_profiles[x["to"]]["label"],
                     "block": x["block"], "hash": x["hash"]}
                    for x in next_txs
                ]
        except Exception as error:
            stage_error("funded-wallet scans", error)

        deployments = []
        for deployer, txs in root_histories.items():
            for row in txs:
                if row.get("creates"):
                    deployments.append((row["creates"], deployer, row["block"], row["nonce"]))
        deployments.sort(key=lambda row: (row[2], row[3]), reverse=True)
        deployment_by_contract = {}
        for contract, deployer, block, nonce in deployments:
            deployment_by_contract.setdefault(contract, {
                "deployer": deployer,
                "deployer_label": _deployer_label(deployer, creator, hop1, hop2),
                "block": block,
                "deployment_block": block,
                "nonce": nonce,
            })
        result["related_contracts_deployed"] = len(deployment_by_contract)
        result["related_contracts_total"] = len(deployment_by_contract)

        budget.deadline = deadline
        budget.call_cap = CREATOR_NETWORK_CALL_CAP
        try:
            network_labels = {
                wallet: _network_labels(creator, hop1, hop2, related_wallets).get(
                    wallet, "a fresh wallet funded by the creator's network"
                )
                for wallet in root_histories
                if not _has_code(code_cache.get(wallet))
            }
            called_contracts = _called_contracts(budget, root_histories, token, routers, code_cache)
            candidates = {}
            for contract, deployment in deployment_by_contract.items():
                candidates[contract] = {
                    "block": deployment["block"],
                    "deployment_block": deployment["deployment_block"],
                    "deployer": deployment["deployer"],
                    "deployer_label": deployment["deployer_label"],
                    "callers": [],
                }
            for contract, called in called_contracts.items():
                candidate = candidates.setdefault(contract, dict(called))
                candidate["block"] = max(candidate["block"], called["block"])
                candidate["callers"] = called["callers"]

            details, read_error = _read_contracts(budget, candidates, network_labels, head)
            controlled = {
                contract: detail for contract, detail in details.items()
                if "controlled by" in detail["found_by"]
            }
            result["related_contracts_controlled"] = len(controlled)
            related_addresses = set(deployment_by_contract) | set(controlled)
            result["related_contracts_total"] = len(related_addresses)
            merged = [details[contract] for contract in related_addresses if contract in details]
            merged.sort(key=lambda row: (
                0 if "controlled by" in row["found_by"] and row.get("min_delay") is not None
                else 1 if row.get("owner_in_network") else 2 if "controlled by" in row["found_by"] else 3,
                -row["block"], row["address"],
            ))
            selected = merged[:RELATED_DETAIL_CAP]
            result["related_contracts"].extend(selected)
            if read_error:
                stage_error("related/controlled contracts", read_error)

            total_raw = int(total * token_unit)
            balance_failures = []
            balances = _eth_calls(budget, [
                (token, "0x70a08231" + "0" * 24 + row["address"][2:]) for row in selected
            ], balance_failures) if selected else []
            for detail, balance in zip(selected, balances):
                detail["token_share"] = (
                    _int(balance) / total_raw if balance is not None and total_raw else
                    0.0 if balance is not None else None
                )
                if detail["token_share"] is None:
                    continue
                if detail["token_share"] > 0.05:
                    relationship = (
                        f"deployed by {detail['deployer_label']}" if detail.get("deployer")
                        else "controlled by the creator's funding network"
                    )
                    r.setdefault("extra_flags", []).append(
                        f"Related contract {detail['address']}, {relationship}, holds "
                        f"{detail['token_share']:.1%} of this token's supply."
                    )
            failed_balance_count = max(
                len(balance_failures), sum(balance is None for balance in balances),
            )
            if failed_balance_count:
                stage_error(
                    "related/controlled contracts",
                    RuntimeError(f"{failed_balance_count} token balance reads failed"),
                )
        except Exception as error:
            stage_error("related/controlled contracts", error)
    finally:
        if trace_unavailable:
            missing = sum(trace_unavailable.values())
            failed = len(trace_unavailable) - missing
            if missing:
                result["cant_check"].append(
                    f"couldn't check whether {missing} contract destination{'' if missing == 1 else 's'} {'is a busy contract' if missing == 1 else 'are busy contracts'} "
                    "(no trace_filter)"
                )
            if failed:
                result["cant_check"].append(
                    f"couldn't check whether {failed} contract destination{'' if failed == 1 else 's'} {'is a busy contract' if failed == 1 else 'are busy contracts'} "
                    "(trace reads failed)"
                )
        result["capped"] = result["capped"] or bool(history_state["capped"])
        result["cant_check"] += [x for x in history_state["cant_check"] if x not in result["cant_check"]]
        result["cant_check"] = list(dict.fromkeys(result["cant_check"]))
        result["seconds"] = round(max(clock() - started, 0.0), 3)
    return result


def add_solana_creator_network(cc, call, r, clock=time.monotonic):
    started = clock()
    result = _blank()
    r["creator_network"] = result
    result["cant_check"].append("couldn't check on Solana: related contracts, funder hops")
    state = {"calls": 0, "capped": False, "cant_check": []}
    try:
        creator = r.get("creator")
        if not creator:
            result["cant_check"].append("couldn't check: creator wallet was not found")
            return result
        txs = wallet_history.solana_sent_transactions(
            call, creator, deadline=started + CREATOR_NETWORK_SECONDS, state=state,
            call_cap=SOLANA_CREATOR_NETWORK_CALL_CAP, clock=clock,
        )
        early = {(row.get("funder") or "") for row in r.get("clusters") or []}
        for tx in txs:
            for transfer in tx.get("transfers") or []:
                result["sends"].append({
                    "to": transfer["to"], "amount": transfer["lamports"] / 1_000_000_000,
                    "label": "early-buyer funder" if transfer["to"] in early else "wallet",
                    "slot": tx.get("slot"), "signature": tx.get("signature"),
                })
    except Exception as error:
        result["cant_check"].append(f"couldn't check: {type(error).__name__}: {str(error)[:160]}")
    finally:
        result["calls"] = state["calls"]
        result["capped"] = bool(state.get("budget_capped"))
        result["cant_check"] += [x for x in state["cant_check"] if x not in result["cant_check"]]
        result["seconds"] = round(max(clock() - started, 0.0), 3)
    return result


def card_lines(r):
    network = r.get("creator_network") or _blank()
    cap = SOLANA_CREATOR_NETWORK_CALL_CAP if r.get("chain") == "solana" else CREATOR_NETWORK_CALL_CAP
    status = (f"budget {CREATOR_NETWORK_SECONDS:g} s / {cap} calls; used {network.get('calls', 0)} calls / "
              f"{network.get('seconds', 0):g} s; newest {wallet_history.WALLET_TX_CAP} creator/funder and "
              f"{FUNDED_WALLET_TX_CAP} funded-wallet sent txs")
    if network.get("contract_histories_skipped"):
        status += f"; {network['contract_histories_skipped']} contract addresses skipped"
    parts = []
    native = NATIVE.get(r.get("chain"), "native")
    if network.get("claims"):
        parts.append(f"🧭 looks like fee claims; fees claimed ≈ {_amount(network.get('fees_claimed', 0))} {native}")
    related = network.get("related_contracts") or []
    total_related = network.get("related_contracts_total", len(related))
    deployed_related = network.get("related_contracts_deployed", total_related)
    controlled_related = network.get("related_contracts_controlled", 0)
    contract_cut_short = any(
        "related/controlled contracts" in note for note in network.get("cant_check") or []
    )
    if total_related:
        summary = (f"Related contracts: {total_related} ({deployed_related} deployed, "
                   f"{controlled_related} controlled) by the creator's funding network")
        if not related:
            parts.append(
                f"{summary} (read 0 of {total_related} found)"
            )
        else:
            example = (next((row for row in related if row.get("roles")), None)
                       or next((row for row in related if row.get("owner_in_network")), None)
                       or related[0])
            detail = f"e.g. {example['address']}"
            if example.get("owner"):
                detail += f" owner = {example['owner']} ({example['owner_label']})"
            if example.get("pending_owner"):
                detail += f", pending owner = {example['pending_owner']}"
            if example.get("min_delay") is not None:
                detail += f", timelock {example['min_delay'] / 3600:g} h"
            for role in ("proposer", "canceller"):
                holders = (example.get("roles") or {}).get(role) or []
                if holders:
                    detail += f", {role} = {', '.join(holders)}"
            unread = total_related - len(related)
            if unread > 0 or contract_cut_short:
                if unread > 0 and not contract_cut_short:
                    detail += f"; showing {len(related)} of {total_related}"
                else:
                    detail += f"; read {len(related)} of {total_related} found"
            parts.append(f"{summary} ({detail})")
    if network.get("capped"):
        parts.append("wallet history or call budget capped")
    if not parts:
        parts.append("no fee-flow or related-contract pattern found in the bounded history")
    return [f"Creator network ({status}): " + " · ".join(parts)]
