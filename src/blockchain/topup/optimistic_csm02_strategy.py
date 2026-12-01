"""Optimistic top-up strategy for CSM with 0x02 credentials (LIP-44, DSM v6).

CSM accepts keys only in its top-up queue order, starting at the head. It caps each limit (to zero for a
key it knows is slashed or withdrawn, or whose operator reached its manual target limit, otherwise to the
key's own headroom), and a key leaves the queue when its allocation equals the capped limit, so:

- a slashed or exiting key, a key of an operator at its manual target limit, or one with less than a step
  of headroom on the CL or in the module, goes in with limit 0 — the module drops it and the queue moves on.
  The bot sets it to zero itself because the module learns of a CL exit only later, and because the budget
  must not be planned for amounts the module caps away;
- a fundable key goes in with its full limit; if the budget covers only part of it, the module keeps it
  at the head, so it must be the last key of the call (anything after it reverts);
- the walk stops at the first key the bot cannot evaluate, since a later key cannot skip it. A key with an
  incoming consolidation is one of them: the CL cancels the consolidation if its source is slashed, while a
  limit lowered by that credit would take the key out of the queue for good. So is a key whose limit is lowered
  by a deposit not yet finalized and that the call would take out of the queue: a reorg can drop the deposit
  after planning, and the call carries no block anchor. The CL credits a deposit only once its slot is
  finalized, so the key is funded about two epochs later.

Every call takes the DSM-wide deposit slot, so flush keys ride along with funded ones. A call that only
flushes is sent just when the queue is full: that is when the queue blocks the module's seed deposits.
"""

import logging
import time
from collections.abc import Callable
from typing import cast

from eth_typing import HexStr
from web3.types import Wei

from blockchain.beacon_state.state import BeaconStateData
from blockchain.consolidation.indexer import ConsolidationIndexer
from blockchain.contracts.csm02 import CSM02Contract
from blockchain.deposit_strategy.gas_price_calculator import GasPriceCalculator
from blockchain.topup.frontrun import FrontRunChecker, FrontRunVerdict
from blockchain.topup.key_state import KeyState, extract_key_states
from blockchain.topup.limits import TOP_UP_STEP_WEI, cl_limit_wei, finalized_cl_limit_wei, floor_to_step, module_limit_wei
from blockchain.topup.seed_signatures import SeedSignatures, without_registry_entry
from blockchain.topup.strategy import OptimisticTopUpStrategy
from blockchain.topup.types import TopUpKey, TopUpRequest
from blockchain.typings import Web3
from metrics.metrics import TOPUP_CANDIDATES_LAST_RUN_TIMESTAMP, TOPUP_CANDIDATES_SELECTED
from providers.keys_api import KeysAPIClient, LidoKey

logger = logging.getLogger(__name__)


class CSM02OptimisticTopUpStrategy(OptimisticTopUpStrategy):
    def __init__(self, w3: Web3, gas_price_calculator: GasPriceCalculator, front_run: FrontRunChecker, seed_signatures: SeedSignatures):
        super().__init__(w3, gas_price_calculator)
        self._front_run = front_run
        self._seed_signatures = seed_signatures

    def get_topup_request(
        self,
        keys_api: KeysAPIClient,
        ensure_beacon_state: Callable[[], BeaconStateData],
        module_id: int,
        module_address: str,
        module_allocation: Wei,
        max_validators: int,
        consolidation_indexer: ConsolidationIndexer,  # unused: CSM keys are not consolidation targets
    ) -> TopUpRequest | None:
        csm = cast(
            CSM02Contract,
            self.w3.eth.contract(
                address=self.w3.to_checksum_address(module_address), ContractFactoryClass=CSM02Contract, decode_tuples=True
            ),
        )
        TOPUP_CANDIDATES_LAST_RUN_TIMESTAMP.labels(module_id).set(time.time())
        TOPUP_CANDIDATES_SELECTED.labels(module_id).set(0)

        queue = csm.get_keys_for_top_up(max_validators)
        if not queue:
            logger.info({'msg': 'CSM top-up queue is empty.', 'module_id': module_id})
            return None

        queue_full = csm.get_top_up_queue_capacity() == 0
        if module_allocation < TOP_UP_STEP_WEI and not queue_full:
            logger.info({'msg': 'CSM top-up: no budget and queue not full — nothing to unblock, skip.', 'module_id': module_id})
            return None

        lido_keys = {k.key: k for k in keys_api.get_module_used_keys(module_id)}
        # LIP-44: the front-run check covers every deposited key of the module, not only the queue head.
        pubkeys = {Web3.to_bytes(hexstr=HexStr(k)) for k in lido_keys} | set(queue)
        key_states = extract_key_states(ensure_beacon_state(), pubkeys)
        withdrawal_credentials = self.w3.lido.staking_router.get_staking_module_withdrawal_credentials(module_id)
        seeds = self._seed_signatures.read(csm, module_id, without_registry_entry(lido_keys.values(), key_states))
        if seeds is None:
            return None
        verdicts = self._front_run.check_module(module_id, withdrawal_credentials, key_states.values(), seeds)
        if verdicts is None:
            return None
        # Limits count only the pending deposits the CL will credit: an invalid one before the seed is dropped.
        key_states = {pubkey: self._front_run.creditable(state) for pubkey, state in key_states.items()}

        queued_operators = {lido_keys[k].operatorIndex for k in ('0x' + p.hex() for p in queue) if k in lido_keys}
        target_limit_reached = {op for op in queued_operators if csm.is_target_limit_reached(op)}
        module_limits = _module_limits(csm, [lido_keys[k] for k in ('0x' + p.hex() for p in queue) if k in lido_keys])
        keys = walk_queue(queue, key_states, verdicts, lido_keys, target_limit_reached, module_limits, module_allocation, module_id)

        if not keys or (all(k.limit == 0 for k in keys) and not queue_full):
            logger.info({'msg': 'CSM top-up: nothing to fund, a flush-only call is not worth the deposit slot.', 'module_id': module_id})
            return None

        TOPUP_CANDIDATES_SELECTED.labels(module_id).set(len(keys))
        logger.info(
            {
                'msg': 'CSM top-up keys selected.',
                'module_id': module_id,
                'keys': [{'pubkey': '0x' + k.pubkey.hex(), 'limit': k.limit} for k in keys],
            }
        )
        return TopUpRequest(keys)


def _module_limits(csm: CSM02Contract, queued: list[LidoKey]) -> dict[str, int]:
    """What the module still lets each queued key receive, by pubkey. One read per operator: an operator's
    keys enter the queue in deposit order, so their indices are close together."""
    by_operator: dict[int, list[LidoKey]] = {}
    for k in queued:
        by_operator.setdefault(k.operatorIndex, []).append(k)

    limits: dict[str, int] = {}
    for operator_id, keys in by_operator.items():
        start = min(k.index for k in keys)
        count = max(k.index for k in keys) - start + 1
        allocated = csm.get_key_allocated_balances(operator_id, start, count)
        for k in keys:
            limits[k.key] = module_limit_wei(allocated[k.index - start])
    return limits


def walk_queue(
    queue: list[bytes],
    key_states: dict[bytes, KeyState],
    verdicts: dict[bytes, FrontRunVerdict],
    lido_keys: dict[str, LidoKey],
    target_limit_reached: set[int],
    module_limits: dict[str, int],
    allocation_wei: int,
    module_id: int,
) -> list[TopUpKey]:
    """Keys from the queue head the module will accept in one call (see module docstring)."""
    result: list[TopUpKey] = []
    remaining = allocation_wei
    for pubkey in queue:
        pubkey_hex = '0x' + pubkey.hex()
        state = key_states.get(pubkey)
        lido_key = lido_keys.get(pubkey_hex)
        if state is None or lido_key is None or verdicts.get(pubkey) is not FrontRunVerdict.OK:
            logger.info(
                {
                    'msg': 'CSM top-up: queued key cannot be evaluated yet, stop at it.',
                    'module_id': module_id,
                    'pubkey': pubkey_hex,
                    'in_beacon_state': state is not None,
                    'in_keys_api': lido_key is not None,
                    'front_run_verdict': verdicts.get(pubkey),
                }
            )
            break

        flush = state.slashed or state.is_exiting or lido_key.operatorIndex in target_limit_reached
        if not flush and state.incoming_consolidations:
            logger.info(
                {
                    'msg': 'CSM top-up: queued key waits for an incoming consolidation, stop at it.',
                    'module_id': module_id,
                    'pubkey': pubkey_hex,
                    'incoming_consolidations_gwei': state.incoming_consolidations,
                }
            )
            break
        limit = 0 if flush else min(cl_limit_wei(state), module_limits[pubkey_hex])
        funded = floor_to_step(remaining)
        completes = limit < TOP_UP_STEP_WEI or limit <= funded
        if not flush and completes and min(finalized_cl_limit_wei(state), module_limits[pubkey_hex]) > limit:
            logger.info(
                {
                    'msg': 'CSM top-up: queued key would leave the queue on unfinalized deposits, stop at it.',
                    'module_id': module_id,
                    'pubkey': pubkey_hex,
                    'limit_wei': limit,
                }
            )
            break
        if limit < TOP_UP_STEP_WEI:
            result.append(TopUpKey(lido_key.index, lido_key.operatorIndex, pubkey, 0))
            continue

        if funded < TOP_UP_STEP_WEI:
            break
        result.append(TopUpKey(lido_key.index, lido_key.operatorIndex, pubkey, limit))
        if limit > funded:
            break  # partially funded: stays at the head, so nothing may follow it
        remaining -= limit
    return result
