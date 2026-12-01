"""Optimistic top-up strategy for CSM with 0x02 credentials (LIP-44, DSM v6).

CSM accepts keys only in its top-up queue order, starting at the head. A key leaves the queue when its
allocation equals its limit, so:

- a slashed or exiting key, a key of an operator at its manual target limit, or one with less than a step
  of headroom, goes in with limit 0 — the module drops it and the queue moves on (with a positive limit the
  module would allocate zero and keep the key at the head);
- a fundable key goes in with its full limit; if the budget covers only part of it, the module keeps it
  at the head, so it must be the last key of the call (anything after it reverts);
- the walk stops at the first key the bot cannot evaluate, since a later key cannot skip it.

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
from blockchain.topup.limits import TOP_UP_STEP_WEI, cl_limit_wei, floor_to_step
from blockchain.topup.strategy import OptimisticTopUpStrategy
from blockchain.topup.types import TopUpKey, TopUpRequest
from blockchain.typings import Web3
from metrics.metrics import TOPUP_CANDIDATES_LAST_RUN_TIMESTAMP, TOPUP_CANDIDATES_SELECTED
from providers.keys_api import KeysAPIClient, LidoKey, seed_signatures

logger = logging.getLogger(__name__)


class CSM02OptimisticTopUpStrategy(OptimisticTopUpStrategy):
    def __init__(self, w3: Web3, gas_price_calculator: GasPriceCalculator, front_run: FrontRunChecker):
        super().__init__(w3, gas_price_calculator)
        self._front_run = front_run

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
        verdicts = self._front_run.check_module(module_id, withdrawal_credentials, key_states.values(), seed_signatures(lido_keys.values()))
        if verdicts is None:
            return None

        queued_operators = {lido_keys[k].operatorIndex for k in ('0x' + p.hex() for p in queue) if k in lido_keys}
        target_limit_reached = {op for op in queued_operators if csm.is_target_limit_reached(op)}
        keys = walk_queue(queue, key_states, verdicts, lido_keys, target_limit_reached, module_allocation, module_id)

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


def walk_queue(
    queue: list[bytes],
    key_states: dict[bytes, KeyState],
    verdicts: dict[bytes, FrontRunVerdict],
    lido_keys: dict[str, LidoKey],
    target_limit_reached: set[int],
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
        limit = 0 if flush else cl_limit_wei(state)
        if limit < TOP_UP_STEP_WEI:
            result.append(TopUpKey(lido_key.index, lido_key.operatorIndex, pubkey, 0))
            continue

        funded = floor_to_step(remaining)
        if funded < TOP_UP_STEP_WEI:
            break
        result.append(TopUpKey(lido_key.index, lido_key.operatorIndex, pubkey, limit))
        if limit > funded:
            break  # partially funded: stays at the head, so nothing may follow it
        remaining -= limit
    return result
