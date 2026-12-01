"""Optimistic top-up strategies (LIP-44): key selection and limits, chain reads mocked."""

from dataclasses import replace
from unittest.mock import MagicMock, Mock, patch

import pytest

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH
from blockchain.topup.cmv2_strategy import TopUpExclusionReason
from blockchain.topup.frontrun import FrontRunVerdict
from blockchain.topup.key_state import KeyState, PendingDeposit
from blockchain.topup.limits import ETH, GWEI
from blockchain.topup.optimistic_cmv2_strategy import CMv2OptimisticTopUpStrategy, _exclusion_reason, _take_up_to_allocation
from blockchain.topup.optimistic_csm02_strategy import CSM02OptimisticTopUpStrategy, walk_queue
from blockchain.topup.seed_signatures import SeedSignatures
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


def _module_storage(keys: list[LidoKey]):
    """`getSigningKeys` over the given keys: concatenated pubkeys of an operator's index range."""
    stored = {(k.operatorIndex, k.index): bytes.fromhex(k.key[2:]) for k in keys}
    return lambda op, start, count: b''.join(stored.get((op, i), b'\xee' * 48) for i in range(start, start + count))


SEED_SIGNATURE = b'\xcd' * 96


def _module_storage_with_signatures(keys: list[LidoKey]):
    """`getSigningKeysWithSignatures` over the given keys; every stored signature is SEED_SIGNATURE."""
    pubkeys = _module_storage(keys)
    return lambda op, start, count: (pubkeys(op, start, count), SEED_SIGNATURE * count)


# ─── CSM: queue walk ──────────────────────────────────────────────────────────


def _walk(
    states: list[KeyState],
    allocation_eth: int,
    verdicts: dict | None = None,
    operators: list[int] | None = None,
    target_limited=(),
    module_limits_eth: dict[bytes, int] | None = None,
) -> list[tuple[int, int]]:
    queue = [s.pubkey for s in states]
    operators = operators or [0] * len(states)
    module_limits_eth = module_limits_eth or {}
    keys = walk_queue(
        queue,
        {s.pubkey: s for s in states},
        verdicts or {s.pubkey: OK for s in states},
        {_hex(s.pubkey): _lido_key(s.pubkey, i, operators[i]) for i, s in enumerate(states)},
        set(target_limited),
        {_hex(s.pubkey): module_limits_eth.get(s.pubkey, 2016) * ETH for s in states},
        allocation_eth * ETH,
        module_id=4,
    )
    return [(k.key_index, k.limit // ETH) for k in keys]


@pytest.mark.unit
def test_csm_tops_up_a_key_still_in_the_deposit_queue():
    """The point of LIP-44: no activation needed."""
    assert _walk([_state(_pk(1), pending_eth=32)], allocation_eth=3000) == [(0, 2016)]


@pytest.mark.unit
@pytest.mark.parametrize('incoming_eth', [2016, 1000], ids=['would flush', 'would cut the limit'])
def test_csm_stops_at_a_key_with_an_incoming_consolidation(incoming_eth):
    """The consolidation can still be cancelled (slashed source): leaving the queue on its credit would be final."""
    waiting = replace(_state(_pk(1), 32), incoming_consolidations=incoming_eth * GWEI)
    assert _walk([waiting, _state(_pk(2), 32)], allocation_eth=4000) == []


def _unfinalized_top_up(balance_eth: int, top_up_eth: int) -> KeyState:
    """A key whose partial top-up is pending and not finalized: a reorg can still drop it."""
    return replace(_state(_pk(1), balance_eth), pending_deposits=(PendingDeposit(WC, top_up_eth * GWEI, b'', finalized=False),))


@pytest.mark.unit
@pytest.mark.parametrize(('balance_eth', 'allocation_eth'), [(1000, 960), (1248, 960)], ids=['full limit funded', 'flushed as full'])
def test_csm_stops_at_a_key_that_would_leave_the_queue_on_unfinalized_deposits(balance_eth, allocation_eth):
    """The module does not track the top-up (it was reorged out): the lowered limit would take the key out for good."""
    key = _unfinalized_top_up(balance_eth, 800)
    assert _walk([key, _state(_pk(2), 32)], allocation_eth=allocation_eth, module_limits_eth={_pk(1): 1048}) == []


@pytest.mark.unit
def test_csm_partial_top_up_on_unfinalized_deposits_keeps_the_key():
    """Funded below its limit, the key stays at the head whatever its pending deposits."""
    assert _walk([_unfinalized_top_up(1000, 800)], allocation_eth=100, module_limits_eth={_pk(1): 1048}) == [(0, 248)]


@pytest.mark.unit
def test_csm_unfinalized_deposits_the_module_tracks_do_not_hold_the_key():
    """The module already counts the top-up, so its own cap gives the same limit: nothing depends on finality."""
    assert _walk([_unfinalized_top_up(1000, 800)], allocation_eth=960, module_limits_eth={_pk(1): 248}) == [(0, 248)]


@pytest.mark.unit
def test_csm_flush_keys_ride_along_with_funded_ones():
    states = [_state(_pk(1), 100, slashed=True), _state(_pk(2), 100, exiting=True), _state(_pk(3), 2047), _state(_pk(4), 2000)]
    assert _walk(states, allocation_eth=100) == [(0, 0), (1, 0), (2, 0), (3, 48)]


@pytest.mark.unit
def test_csm_key_of_an_operator_at_its_target_limit_is_flushed():
    """The module allocates it zero; only a zero limit makes it leave the queue head."""
    states = [_state(_pk(1), 100), _state(_pk(2), 100)]
    assert _walk(states, allocation_eth=100, operators=[7, 8], target_limited={7}) == [(0, 0), (1, 1948)]


@pytest.mark.unit
def test_csm_limit_capped_by_module_headroom():
    """The module caps the limit to its own headroom; planning with the CL limit would starve later keys."""
    states = [_state(_pk(1), 100), _state(_pk(2), 2000)]
    assert _walk(states, allocation_eth=1100, module_limits_eth={_pk(1): 1016}) == [(0, 1016), (1, 48)]


@pytest.mark.unit
def test_csm_key_full_in_the_module_is_flushed():
    """The module would cap it to zero anyway: a positive limit must not take budget or make the call look funded."""
    states = [_state(_pk(1), 100), _state(_pk(2), 2000)]
    assert _walk(states, allocation_eth=100, module_limits_eth={_pk(1): 0}) == [(0, 0), (1, 48)]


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
    csm.is_target_limit_reached.return_value = False
    csm.get_key_allocated_balances.side_effect = lambda op, start, count: [0] * count
    w3.eth.contract.return_value = csm
    front_run = Mock()
    front_run.creditable.side_effect = lambda state: state
    front_run.check_module.return_value = {s.pubkey: OK for s in states}
    keys_api = Mock()
    keys_api.get_module_used_keys.return_value = [_lido_key(s.pubkey, i) for i, s in enumerate(states)]
    csm.get_signing_keys_with_signatures.side_effect = _module_storage_with_signatures(keys_api.get_module_used_keys.return_value)
    strategy = CSM02OptimisticTopUpStrategy(w3, Mock(), front_run, SeedSignatures())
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


@pytest.mark.unit
def test_csm_module_headroom_read_once_per_operator_over_its_queued_range():
    states = [_state(_pk(1), 100), _state(_pk(2), 100), _state(_pk(3), 100)]
    strategy, keys_api, by_pubkey = _csm_strategy([_pk(1), _pk(2), _pk(3)], states, capacity=5)
    keys_api.get_module_used_keys.return_value = [_lido_key(_pk(1), 3, 7), _lido_key(_pk(2), 0, 8), _lido_key(_pk(3), 5, 7)]
    with patch('blockchain.topup.optimistic_csm02_strategy.extract_key_states', return_value=by_pubkey):
        strategy.get_topup_request(keys_api, Mock(), 4, '0xcsm', 100 * ETH, 10, Mock())
    csm = strategy.w3.eth.contract.return_value
    assert sorted(c.args for c in csm.get_key_allocated_balances.call_args_list) == [(7, 3, 3), (8, 0, 1)]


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
    keys_api.get_module_used_keys.return_value = [_lido_key(_pk(1), 0, 0), _lido_key(_pk(2), 1, 0), _lido_key(_pk(3), 0, 1)]
    cmv2.get_signing_keys.side_effect = _module_storage(keys_api.get_module_used_keys.return_value)
    cmv2.get_signing_keys_with_signatures.side_effect = _module_storage_with_signatures(keys_api.get_module_used_keys.return_value)
    indexer = Mock()
    indexer.sync_base_to_finalized.return_value = 10
    indexer.get_filter_set.return_value = set()
    front_run = Mock()
    front_run.creditable.side_effect = lambda state: state
    front_run.check_module.return_value = {s.pubkey: OK for s in states}

    strategy = CMv2OptimisticTopUpStrategy(w3, Mock(), front_run, SeedSignatures())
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
    keys_api.get_module_used_keys.return_value = [_lido_key(_pk(1), 0)]
    front_run = Mock()
    front_run.creditable.side_effect = lambda state: state
    front_run.check_module.return_value = None

    strategy = CMv2OptimisticTopUpStrategy(w3, Mock(), front_run, SeedSignatures())
    with patch('blockchain.topup.optimistic_cmv2_strategy.extract_key_states', return_value={_pk(1): _state(_pk(1), 100)}):
        assert strategy.get_topup_request(keys_api, Mock(), 1, '0xcmv2', 32 * ETH, 10, MagicMock()) is None
    cmv2.get_key_allocated_balances.assert_not_called()


def _cmv2_strategy(allocations: dict[int, int], keys: list[LidoKey], states: list[KeyState]):
    w3 = MagicMock()
    w3.to_checksum_address.side_effect = lambda a: a
    cmv2 = Mock()
    cmv2.get_deposits_allocation.return_value = (sum(allocations.values()), list(allocations), list(allocations.values()))
    cmv2.get_key_allocated_balances.side_effect = lambda op, start, count: [0] * count
    cmv2.get_signing_keys.side_effect = _module_storage(keys)
    cmv2.get_signing_keys_with_signatures.side_effect = _module_storage_with_signatures(keys)
    w3.eth.contract.return_value = cmv2
    keys_api = Mock()
    keys_api.get_module_used_keys.return_value = keys
    indexer = Mock()
    indexer.sync_base_to_finalized.return_value = 10
    indexer.get_filter_set.return_value = set()
    front_run = Mock()
    front_run.creditable.side_effect = lambda state: state
    front_run.check_module.return_value = {s.pubkey: OK for s in states}
    return CMv2OptimisticTopUpStrategy(w3, Mock(), front_run, SeedSignatures()), keys_api, indexer, cmv2, front_run


@pytest.mark.unit
def test_cmv2_front_run_check_covers_operators_without_allocation():
    """LIP-44 checks the module's deposited keys: a front-run at an operator with no budget still stops the module."""
    keys = [_lido_key(_pk(1), 0, 0), _lido_key(_pk(2), 0, 1)]
    states = [_state(_pk(1), 100), _state(_pk(2), pending_eth=32)]
    strategy, keys_api, indexer, _cmv2, front_run = _cmv2_strategy({0: 64 * ETH}, keys, states)

    with patch('blockchain.topup.optimistic_cmv2_strategy.extract_key_states', return_value={s.pubkey: s for s in states}) as extract:
        strategy.get_topup_request(keys_api, Mock(), 1, '0xcmv2', 64 * ETH, 10, indexer)

    assert extract.call_args.args[1] == {_pk(1), _pk(2)}
    assert {k.pubkey for k in front_run.check_module.call_args.args[2]} == {_pk(1), _pk(2)}
    # seed signatures from the module storage, only for keys without a registry entry
    assert front_run.check_module.call_args.args[3] == {_pk(2): SEED_SIGNATURE}


@pytest.mark.unit
def test_cmv2_keys_api_pubkey_differs_from_module_storage():
    """The module funds the key it stores; checks on another pubkey prove nothing about it."""
    keys = [_lido_key(_pk(1), 0, 0)]
    states = [_state(_pk(1), 100)]
    strategy, keys_api, indexer, cmv2, _front_run = _cmv2_strategy({0: 64 * ETH}, keys, states)
    cmv2.get_signing_keys.side_effect = lambda op, start, count: _pk(9) * count

    with patch('blockchain.topup.optimistic_cmv2_strategy.extract_key_states', return_value={s.pubkey: s for s in states}):
        assert strategy.get_topup_request(keys_api, Mock(), 1, '0xcmv2', 64 * ETH, 10, indexer) is None


@pytest.mark.unit
def test_cmv2_module_storage_read_once_per_operator_over_its_index_range():
    keys = [_lido_key(_pk(1), 3, 0), _lido_key(_pk(2), 5, 0), _lido_key(_pk(3), 0, 1)]
    states = [_state(_pk(n), 100) for n in (1, 2, 3)]
    strategy, keys_api, indexer, cmv2, _front_run = _cmv2_strategy({0: 4000 * ETH, 1: 2000 * ETH}, keys, states)

    with patch('blockchain.topup.optimistic_cmv2_strategy.extract_key_states', return_value={s.pubkey: s for s in states}):
        request = strategy.get_topup_request(keys_api, Mock(), 1, '0xcmv2', 6000 * ETH, 10, indexer)

    assert request is not None
    assert sorted(c.args for c in cmv2.get_signing_keys.call_args_list) == [(0, 3, 3), (1, 0, 1)]


@pytest.mark.unit
def test_csm_front_run_check_covers_all_module_keys():
    """Not only the queue head: a front-run anywhere in the module stops its top-ups."""
    queued = _state(_pk(1), 100)
    elsewhere = _state(_pk(2), pending_eth=32)
    strategy, keys_api, by_pubkey = _csm_strategy([_pk(1)], [queued, elsewhere], capacity=5)

    with patch('blockchain.topup.optimistic_csm02_strategy.extract_key_states', return_value=by_pubkey) as extract:
        strategy.get_topup_request(keys_api, Mock(), 4, '0xcsm', 100 * ETH, 10, Mock())

    assert extract.call_args.args[1] == {_pk(1), _pk(2)}
    assert strategy._front_run.check_module.call_args.args[3] == {_pk(2): SEED_SIGNATURE}


@pytest.mark.unit
def test_cmv2_repeated_keys_api_row_funded_once():
    """A key listed twice must not get its CL headroom twice: DSM v6 accepts repeated coordinates."""
    a, b = _lido_key(_pk(1), 0, 0), _lido_key(_pk(2), 1, 0)
    states = [_state(_pk(1), 1040), _state(_pk(2), pending_eth=32)]
    strategy, keys_api, indexer, _cmv2, _front_run = _cmv2_strategy({0: 2016 * ETH}, [a, b], states)
    keys_api.get_module_used_keys.return_value = [a, a, b]

    with patch('blockchain.topup.optimistic_cmv2_strategy.extract_key_states', return_value={s.pubkey: s for s in states}):
        request = strategy.get_topup_request(keys_api, Mock(), 1, '0xcmv2', 2016 * ETH, 10, indexer)

    assert request is not None
    assert list(zip(request.key_indices, [lim // ETH for lim in request.limits], strict=True)) == [(0, 1008), (1, 1008)]


@pytest.mark.unit
@pytest.mark.parametrize(
    'rows',
    [
        pytest.param([_lido_key(_pk(1), 0, 0), _lido_key(_pk(1), 1, 0)], id='one pubkey at two indices'),
        pytest.param([_lido_key(_pk(1), 0, 0), _lido_key(_pk(1), 0, 1)], id='one pubkey at two operators'),
        pytest.param([_lido_key(_pk(1), 0, 0), _lido_key(_pk(2), 0, 0)], id='two pubkeys at one coordinate'),
    ],
)
def test_cmv2_conflicting_keys_api_rows_stop_the_module(rows):
    states = [_state(_pk(1), 100), _state(_pk(2), 100)]
    strategy, keys_api, indexer, _cmv2, front_run = _cmv2_strategy({0: 4000 * ETH, 1: 4000 * ETH}, rows, states)

    with patch('blockchain.topup.optimistic_cmv2_strategy.extract_key_states', return_value={s.pubkey: s for s in states}):
        assert strategy.get_topup_request(keys_api, Mock(), 1, '0xcmv2', 8000 * ETH, 10, indexer) is None
    front_run.check_module.assert_not_called()
