"""Optimistic top-up strategy for Curated Module v2 (LIP-44, DSM v6).

Same operator split and key order as the proof-based strategy, but a key needs no activation: any
deposited key whose seed deposit the CL has seen can be topped up. Each key gets an explicit limit —
what it can still take on the CL, capped by what the module still lets it receive.
"""

import logging
import time
from collections.abc import Callable
from typing import cast

from eth_typing import HexStr
from web3.types import Wei

from blockchain.beacon_state.state import BeaconStateData
from blockchain.consolidation.indexer import ConsolidationIndexer
from blockchain.contracts.cmv2 import CMV2Contract
from blockchain.deposit_strategy.gas_price_calculator import GasPriceCalculator
from blockchain.topup.cmv2_strategy import TopUpExclusionReason, _distribute, _log_excluded_key
from blockchain.topup.frontrun import FrontRunChecker, FrontRunVerdict
from blockchain.topup.key_state import KeyState, extract_key_states
from blockchain.topup.limits import TOP_UP_STEP_WEI, cl_limit_wei, floor_to_step, module_limit_wei
from blockchain.topup.seed_signatures import SeedSignatures, without_registry_entry
from blockchain.topup.strategy import OptimisticTopUpStrategy
from blockchain.topup.types import TopUpKey, TopUpRequest
from blockchain.typings import Web3
from metrics.metrics import TOPUP_CANDIDATES_LAST_RUN_TIMESTAMP, TOPUP_CANDIDATES_SELECTED, TOPUP_CONSOLIDATION_FILTERED
from providers.keys_api import KeysAPIClient, LidoKey, group_keys_by_operator

logger = logging.getLogger(__name__)

PUBKEY_LENGTH = 48


class CMv2OptimisticTopUpStrategy(OptimisticTopUpStrategy):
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
        consolidation_indexer: ConsolidationIndexer,
    ) -> TopUpRequest | None:
        cmv2 = cast(
            CMV2Contract,
            self.w3.eth.contract(address=self.w3.to_checksum_address(module_address), ContractFactoryClass=CMV2Contract),
        )
        _allocated, operator_ids, allocations = cmv2.get_deposits_allocation(module_allocation)
        allocation_by_operator = {op: alloc for op, alloc in zip(operator_ids, allocations, strict=True) if alloc > 0}
        if not allocation_by_operator:
            _report_selected(module_id, 0, 0)
            logger.info({'msg': 'No operators with top-up allocation.', 'module_id': module_id})
            return None
        logger.info({'msg': 'CMv2 operator allocations.', 'module_id': module_id, 'operators': allocation_by_operator})

        all_keys = _unique_keys(keys_api.get_module_used_keys(module_id), module_id)
        if all_keys is None:
            _report_selected(module_id, 0, 0)
            return None
        keys_by_operator = group_keys_by_operator(all_keys, list(allocation_by_operator))

        try:
            finalized = consolidation_indexer.sync_base_to_finalized()
        except Exception as e:
            logger.error({'msg': 'Consolidation base sync failed — skip top-up.', 'module_id': module_id, 'err': repr(e)})
            return None

        # LIP-44: the front-run check covers every deposited key of the module, not only this cycle's candidates.
        key_states = extract_key_states(ensure_beacon_state(), {Web3.to_bytes(hexstr=HexStr(k.key)) for k in all_keys})

        try:
            pending_consolidation = consolidation_indexer.get_filter_set(finalized + 1, self.w3.eth.block_number)
        except Exception as e:
            logger.error({'msg': 'Consolidation tail read failed — skip top-up.', 'module_id': module_id, 'err': repr(e)})
            return None

        withdrawal_credentials = self.w3.lido.staking_router.get_staking_module_withdrawal_credentials(module_id)
        seeds = self._seed_signatures.read(cmv2, module_id, without_registry_entry(all_keys, key_states))
        if seeds is None:
            _report_selected(module_id, 0, 0)
            return None
        verdicts = self._front_run.check_module(module_id, withdrawal_credentials, key_states.values(), seeds)
        if verdicts is None:
            _report_selected(module_id, 0, 0)
            return None
        # Limits count only the pending deposits the CL will credit: an invalid one before the seed is dropped.
        key_states = {pubkey: self._front_run.creditable(state) for pubkey, state in key_states.items()}

        selected_by_operator: dict[int, list[TopUpKey]] = {}
        consolidation_filtered = 0
        for op_id, op_allocation in allocation_by_operator.items():
            eligible: list[TopUpKey] = []
            for lido_key in keys_by_operator[op_id]:
                pubkey = Web3.to_bytes(hexstr=HexStr(lido_key.key))
                state = key_states.get(pubkey)
                reason = _exclusion_reason(state, verdicts.get(pubkey), pubkey in pending_consolidation)
                if reason is not None:
                    consolidation_filtered += reason is TopUpExclusionReason.PENDING_CONSOLIDATION_BUS
                    _log_excluded_key(module_id, op_id, lido_key.key, reason)
                    continue
                eligible.append(_to_topup_key(lido_key, pubkey, cl_limit_wei(cast(KeyState, state))))

            eligible = _cap_by_module(cmv2, op_id, eligible, module_id)
            # Submission order: keys of one operator are seeded in index order, so older keys go first.
            eligible.sort(key=lambda k: k.key_index)
            selected = _take_up_to_allocation(eligible, op_allocation, module_id)
            if selected:
                selected_by_operator[op_id] = selected

        keys = _distribute(selected_by_operator, max_validators)
        _report_selected(module_id, len(keys), consolidation_filtered)
        if not keys:
            logger.info({'msg': 'No eligible top-up keys.', 'module_id': module_id})
            return None
        if not _match_module_keys(cmv2, keys, module_id):
            _report_selected(module_id, 0, consolidation_filtered)
            return None
        total_wei = sum(k.limit for k in keys)
        logger.info({'msg': 'CMv2 top-up keys selected.', 'module_id': module_id, 'count': len(keys), 'total_wei': total_wei})
        return TopUpRequest(keys)


def _report_selected(module_id: int, count: int, consolidation_filtered: int) -> None:
    TOPUP_CANDIDATES_SELECTED.labels(module_id).set(count)
    TOPUP_CANDIDATES_LAST_RUN_TIMESTAMP.labels(module_id).set(time.time())
    TOPUP_CONSOLIDATION_FILTERED.labels(module_id).set(consolidation_filtered)


def _unique_keys(keys: list[LidoKey], module_id: int) -> list[LidoKey] | None:
    """Drop repeated rows; None when a pubkey and a module coordinate are not one-to-one.

    DSM v6 accepts a key twice in one call, so a repeated row would get its CL headroom twice.
    """
    by_pubkey: dict[str, LidoKey] = {}
    by_coordinate: dict[tuple[int, int], LidoKey] = {}
    unique: list[LidoKey] = []
    conflicts: list[LidoKey] = []
    for k in keys:
        pubkey = k.key.lower()
        seen = by_pubkey.get(pubkey) or by_coordinate.get((k.operatorIndex, k.index))
        if seen is None:
            by_pubkey[pubkey] = by_coordinate[(k.operatorIndex, k.index)] = k
            unique.append(k)
        elif (seen.key.lower(), seen.operatorIndex, seen.index) != (pubkey, k.operatorIndex, k.index):
            conflicts.append(k)

    if conflicts:
        logger.error(
            {
                'msg': 'Keys API lists a pubkey or a key index twice. Module top-ups stopped.',
                'module_id': module_id,
                'keys': [{'operator_id': k.operatorIndex, 'index': k.index, 'pubkey': k.key} for k in conflicts],
            }
        )
        return None
    if len(unique) < len(keys):
        logger.warning({'msg': 'Keys API repeats key rows.', 'module_id': module_id, 'repeated': len(keys) - len(unique)})
    return unique


def _exclusion_reason(state: KeyState | None, verdict: FrontRunVerdict | None, in_consolidation_bus: bool) -> TopUpExclusionReason | None:
    if state is None:
        return TopUpExclusionReason.NOT_IN_BEACON_STATE
    if verdict is not FrontRunVerdict.OK:
        return TopUpExclusionReason.FRONT_RUN_UNCONFIRMED
    if state.slashed:
        return TopUpExclusionReason.SLASHED
    if state.is_exiting:
        return TopUpExclusionReason.EXITING
    if in_consolidation_bus:
        return TopUpExclusionReason.PENDING_CONSOLIDATION_BUS
    if cl_limit_wei(state) < TOP_UP_STEP_WEI:
        return TopUpExclusionReason.ALREADY_AT_TARGET_BALANCE
    return None


def _to_topup_key(lido_key: LidoKey, pubkey: bytes, limit: int) -> TopUpKey:
    return TopUpKey(key_index=lido_key.index, operator_id=lido_key.operatorIndex, pubkey=pubkey, limit=limit)


def _cap_by_module(cmv2: CMV2Contract, operator_id: int, keys: list[TopUpKey], module_id: int) -> list[TopUpKey]:
    """Lower each limit to the module's own headroom; drop keys the module has filled.

    The module's balance can run ahead of the CL (it counts allocations at once), so without this the
    budget would be planned for amounts the module then refuses. One batch read over the index range.
    """
    if not keys:
        return keys
    start = min(k.key_index for k in keys)
    count = max(k.key_index for k in keys) - start + 1
    allocated = cmv2.get_key_allocated_balances(operator_id, start, count)

    kept: list[TopUpKey] = []
    for k in keys:
        limit = min(k.limit, module_limit_wei(allocated[k.key_index - start]))
        if limit < TOP_UP_STEP_WEI:
            _log_excluded_key(module_id, operator_id, '0x' + k.pubkey.hex(), TopUpExclusionReason.MODULE_KEY_FULL)
            continue
        k.limit = limit
        kept.append(k)
    return kept


def _match_module_keys(cmv2: CMV2Contract, keys: list[TopUpKey], module_id: int) -> bool:
    """The module funds the pubkey it stores at (operator, index); the checks above ran on the Keys API one.

    Guardians read the same Keys API, so a wrong pubkey there would pass both checks unless it is compared
    with the module storage. One read per operator over its index range.
    """
    by_operator: dict[int, list[TopUpKey]] = {}
    for k in keys:
        by_operator.setdefault(k.operator_id, []).append(k)

    for operator_id, op_keys in by_operator.items():
        start = min(k.key_index for k in op_keys)
        count = max(k.key_index for k in op_keys) - start + 1
        stored = cmv2.get_signing_keys(operator_id, start, count)
        mismatched = [k for k in op_keys if _pubkey_at(stored, k.key_index - start) != k.pubkey]
        if mismatched:
            logger.error(
                {
                    'msg': 'Keys API pubkey differs from the module storage. Module top-ups stopped.',
                    'module_id': module_id,
                    'operator_id': operator_id,
                    'keys': [{'index': k.key_index, 'keys_api_pubkey': '0x' + k.pubkey.hex()} for k in mismatched],
                }
            )
            return False
    return True


def _pubkey_at(concatenated: bytes, position: int) -> bytes:
    return concatenated[position * PUBKEY_LENGTH : (position + 1) * PUBKEY_LENGTH]


def _take_up_to_allocation(keys: list[TopUpKey], allocation_wei: int, module_id: int) -> list[TopUpKey]:
    """Spend the operator's allocation in order; the last key may take a partial (step-rounded) amount."""
    result: list[TopUpKey] = []
    remaining = allocation_wei
    for i, k in enumerate(keys):
        amount = min(k.limit, floor_to_step(remaining))
        if amount < TOP_UP_STEP_WEI:
            for excluded in keys[i:]:
                reason = TopUpExclusionReason.OPERATOR_BUDGET_EXHAUSTED
                _log_excluded_key(module_id, excluded.operator_id, '0x' + excluded.pubkey.hex(), reason)
            break
        k.limit = amount
        result.append(k)
        remaining -= amount
    return result
