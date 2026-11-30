"""Optimistic top-up strategies (LIP-44): key selection and limits, chain reads mocked."""

from unittest.mock import MagicMock, Mock, patch

import pytest

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH
from blockchain.topup.cmv2_strategy import TopUpExclusionReason
from blockchain.topup.frontrun import FrontRunVerdict
from blockchain.topup.key_state import KeyState, PendingDeposit
from blockchain.topup.limits import ETH, GWEI
from blockchain.topup.optimistic_cmv2_strategy import CMv2OptimisticTopUpStrategy, _exclusion_reason, _take_up_to_allocation
from blockchain.topup.optimistic_csm02_strategy import CSM02OptimisticTopUpStrategy, walk_queue
from blockchain.topup.types import TopUpKey
from providers.keys_api import LidoKey

WC = b'\x02' + b'\x00' * 11 + b'\xaa' * 20
OK = FrontRunVerdict.OK


def _pk(n: int) -> bytes:
    return bytes([n]) * 48


def _hex(pubkey: bytes) -> str:
    return '0x' + pubkey.hex()


def _state(pubkey: bytes, balance_eth: float | None = None, pending_eth: float = 0, slashed=False, exiting=False) -> KeyState:
    """balance_eth=None: no registry entry yet, only the pending seed deposit."""
    in_registry = balance_eth is not None
    return KeyState(
        pubkey=pubkey,
        validator_index=1 if in_registry else None,
        balance=int((balance_eth or 0) * GWEI),
        withdrawal_credentials=WC if in_registry else None,
        slashed=slashed,
        exit_epoch=1 if exiting else FAR_FUTURE_EPOCH,
        pending_deposits=(PendingDeposit(WC, int(pending_eth * GWEI), b''),) if pending_eth else (),
        incoming_consolidations=0,
    )


def _lido_key(pubkey: bytes, index: int, operator: int = 0) -> LidoKey:
    return LidoKey(key=_hex(pubkey), index=index, operatorIndex=operator)


# ─── CSM: queue walk ──────────────────────────────────────────────────────────


def _walk(states: list[KeyState], allocation_eth: int, verdicts: dict | None = None) -> list[tuple[int, int]]:
    queue = [s.pubkey for s in states]
    keys = walk_queue(
        queue,
        {s.pubkey: s for s in states},
        verdicts or {s.pubkey: OK for s in states},
        {_hex(s.pubkey): _lido_key(s.pubkey, i) for i, s in enumerate(states)},
        allocation_eth * ETH,
        module_id=4,
    )
    return [(k.key_index, k.limit // ETH) for k in keys]


@pytest.mark.unit
def test_csm_tops_up_a_key_still_in_the_deposit_queue():
    """The point of LIP-44: no activation needed."""
    assert _walk([_state(_pk(1), pending_eth=32)], allocation_eth=3000) == [(0, 2016)]


@pytest.mark.unit
def test_csm_flush_keys_ride_along_with_funded_ones():
    states = [_state(_pk(1), 100, slashed=True), _state(_pk(2), 100, exiting=True), _state(_pk(3), 2047), _state(_pk(4), 2000)]
    assert _walk(states, allocation_eth=100) == [(0, 0), (1, 0), (2, 0), (3, 48)]


@pytest.mark.unit
def test_csm_partially_funded_key_is_the_last_one():
    """It stays at the head with its full limit, so a key after it would revert the call."""
    states = [_state(_pk(1), 2000), _state(_pk(2), 1000), _state(_pk(3), 2000)]
    assert _walk(states, allocation_eth=100) == [(0, 48), (1, 1048)]


@pytest.mark.unit
def test_csm_stops_at_a_key_it_cannot_evaluate():
    states = [_state(_pk(1), 2000), _state(_pk(2), pending_eth=32), _state(_pk(3), 2000)]
    verdicts = {_pk(1): OK, _pk(2): FrontRunVerdict.UNCONFIRMED, _pk(3): OK}
    assert _walk(states, allocation_eth=1000, verdicts=verdicts) == [(0, 48)]


@pytest.mark.unit
def test_csm_stops_when_budget_is_below_one_step():
    states = [_state(_pk(1), 2000), _state(_pk(2), 2000)]
    assert _walk(states, allocation_eth=49) == [(0, 48)]


def _csm_strategy(queue: list[bytes], states: list[KeyState], capacity: int):
    w3 = MagicMock()
    w3.to_checksum_address.side_effect = lambda a: a
    csm = Mock()
    csm.get_keys_for_top_up.return_value = queue
    csm.get_top_up_queue_capacity.return_value = capacity
    w3.eth.contract.return_value = csm
    front_run = Mock()
    front_run.check_module.return_value = {s.pubkey: OK for s in states}
    keys_api = Mock()
    keys_api.get_module_used_keys.return_value = [_lido_key(s.pubkey, i) for i, s in enumerate(states)]
    strategy = CSM02OptimisticTopUpStrategy(w3, Mock(), front_run)
    return strategy, keys_api, {s.pubkey: s for s in states}


@pytest.mark.unit
@pytest.mark.parametrize(('capacity', 'sent'), [(0, True), (5, False)])
def test_csm_flush_only_call_only_when_queue_is_full(capacity, sent):
    """A call takes the DSM-wide deposit slot; a flush alone pays for it only when the queue blocks seeds."""
    states = [_state(_pk(1), 100, slashed=True)]
    strategy, keys_api, by_pubkey = _csm_strategy([_pk(1)], states, capacity)
    with patch('blockchain.topup.optimistic_csm02_strategy.extract_key_states', return_value=by_pubkey):
        request = strategy.get_topup_request(keys_api, Mock(), 4, '0xcsm', 10 * ETH, 10, Mock())
    assert (request is not None) is sent
    if request:
        assert request.limits == [0]


# ─── CMv2 ─────────────────────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize(
    ('state', 'verdict', 'in_bus', 'reason'),
    [
        (None, None, False, TopUpExclusionReason.NOT_IN_BEACON_STATE),
        (_state(_pk(1), pending_eth=32), FrontRunVerdict.UNCONFIRMED, False, TopUpExclusionReason.FRONT_RUN_UNCONFIRMED),
        (_state(_pk(1), 100, slashed=True), OK, False, TopUpExclusionReason.SLASHED),
        (_state(_pk(1), 100, exiting=True), OK, False, TopUpExclusionReason.EXITING),
        (_state(_pk(1), 100), OK, True, TopUpExclusionReason.PENDING_CONSOLIDATION_BUS),
        (_state(_pk(1), 2047), OK, False, TopUpExclusionReason.ALREADY_AT_TARGET_BALANCE),
        (_state(_pk(1), pending_eth=32), OK, False, None),  # not active yet: eligible
    ],
)
def test_cmv2_exclusion_reason(state, verdict, in_bus, reason):
    assert _exclusion_reason(state, verdict, in_bus) is reason


@pytest.mark.unit
def test_cmv2_take_up_to_allocation_rounds_the_last_key_to_the_step():
    keys = [TopUpKey(i, 0, _pk(i), 100 * ETH) for i in range(3)]
    selected = _take_up_to_allocation(keys, 150 * ETH + 10**17, module_id=1)
    assert [(k.key_index, k.limit // ETH) for k in selected] == [(0, 100), (1, 50)]


@pytest.mark.unit
def test_cmv2_request_caps_by_module_headroom_and_spreads_across_operators():
    w3 = MagicMock()
    w3.to_checksum_address.side_effect = lambda a: a
    cmv2 = Mock()
    cmv2.get_deposits_allocation.return_value = (3000 * ETH, [0, 1], [2000 * ETH, 1000 * ETH])
    # operator 0: key 0 already near the module cap, key 1 fresh
    cmv2.get_key_allocated_balances.side_effect = lambda op, start, count: [2010 * ETH, 0][:count] if op == 0 else [0] * count
    w3.eth.contract.return_value = cmv2

    states = [_state(_pk(1), pending_eth=32), _state(_pk(2), pending_eth=32), _state(_pk(3), 1000)]
    keys_api = Mock()
    keys_api.get_module_operator_used_keys.return_value = {
        0: [_lido_key(_pk(1), 0, 0), _lido_key(_pk(2), 1, 0)],
        1: [_lido_key(_pk(3), 0, 1)],
    }
    indexer = Mock()
    indexer.sync_base_to_finalized.return_value = 10
    indexer.get_filter_set.return_value = set()
    front_run = Mock()
    front_run.check_module.return_value = {s.pubkey: OK for s in states}

    strategy = CMv2OptimisticTopUpStrategy(w3, Mock(), front_run)
    with patch('blockchain.topup.optimistic_cmv2_strategy.extract_key_states', return_value={s.pubkey: s for s in states}):
        request = strategy.get_topup_request(keys_api, Mock(), 1, '0xcmv2', 3000 * ETH, 10, indexer)

    assert request is not None
    # round-robin across operators; key 0 capped at the module's 6 ETH headroom, key 1 gets the rest of op 0
    assert list(zip(request.operator_ids, request.key_indices, [lim // ETH for lim in request.limits], strict=True)) == [
        (0, 0, 6),
        (1, 0, 1000),
        (0, 1, 1994),
    ]


@pytest.mark.unit
def test_cmv2_front_run_stops_the_module():
    w3 = MagicMock()
    w3.to_checksum_address.side_effect = lambda a: a
    cmv2 = Mock()
    cmv2.get_deposits_allocation.return_value = (32 * ETH, [0], [32 * ETH])
    w3.eth.contract.return_value = cmv2
    keys_api = Mock()
    keys_api.get_module_operator_used_keys.return_value = {0: [_lido_key(_pk(1), 0)]}
    front_run = Mock()
    front_run.check_module.return_value = None

    strategy = CMv2OptimisticTopUpStrategy(w3, Mock(), front_run)
    with patch('blockchain.topup.optimistic_cmv2_strategy.extract_key_states', return_value={_pk(1): _state(_pk(1), 100)}):
        assert strategy.get_topup_request(keys_api, Mock(), 1, '0xcmv2', 32 * ETH, 10, MagicMock()) is None
    cmv2.get_key_allocated_balances.assert_not_called()
