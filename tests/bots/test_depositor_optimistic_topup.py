"""DepositorBot on DSM v6: top-ups through DSM.topUpBufferedEther (LIP-44)."""

from unittest import mock
from unittest.mock import MagicMock, Mock

import pytest
from web3.types import Wei

import variables
from blockchain.contracts.staking_router import MODULE_TYPE_CMV2, MODULE_TYPE_CSM
from blockchain.topup.optimistic_cmv2_strategy import CMv2OptimisticTopUpStrategy
from blockchain.topup.optimistic_csm02_strategy import CSM02OptimisticTopUpStrategy
from blockchain.topup.types import TopUpKey, TopUpRequest
from bots.depositor import DepositorBot, ModuleCandidate, Phase, PhaseOutcome, TopUpPath
from metrics.metrics import TOPUP_EXECUTION_PATH, TOPUP_GATEWAY_PAUSED, TOPUP_TX_SEND

BOT = '0xB07B07B07B07B07B07B07B07B07B07B07B07B07B'
DELEGATION = '0xDe1e9a710000000000000000000000000000BEEF'
OTHER = '0x0000000000000000000000000000000000000Bad'
ETH = 10**18


def _make_bot(depositor: str = BOT, delegation: Mock | None = None, optimistic: bool = True) -> DepositorBot:
    w3 = MagicMock()
    w3.lido.optimistic_top_up_active.return_value = optimistic
    if optimistic:
        # LidoLocator has no topUpGateway() from v6, so LidoContracts holds none: any access must fail here too.
        del w3.lido.topup_gateway
    w3.lido.delegation = delegation
    w3.lido.deposit_security_module.get_top_up_depositor.return_value = depositor
    with mock.patch.object(DepositorBot, '_build_consolidation_indexer', return_value=MagicMock()):
        return DepositorBot(w3, MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock(), MagicMock())


def _execution_path() -> str:
    return next(smp.labels['depositor_bot_topup_execution_path'] for m in TOPUP_EXECUTION_PATH.collect() for smp in m.samples if smp.value)


def _delegation(delegate: str = BOT, terminated: bool = False) -> Mock:
    delegation = Mock()
    delegation.address = DELEGATION
    delegation.get_delegate.return_value = delegate
    delegation.is_terminated.return_value = terminated
    return delegation


@pytest.fixture(autouse=True)
def account(monkeypatch):
    monkeypatch.setattr(variables, 'ACCOUNT', Mock(address=BOT))
    monkeypatch.setattr(variables, 'ENABLE_TOP_UP', False)  # keep startup validation out of construction


# ─── execution path: who is DSM.getTopUpDepositor() ──────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize(
    ('depositor', 'delegation', 'expected'),
    [
        (BOT, None, TopUpPath.DIRECT),
        (OTHER, None, TopUpPath.NO_ROLE),
        (DELEGATION, None, TopUpPath.NO_ROLE),  # delegation is the depositor but not configured here
        (DELEGATION, _delegation(), TopUpPath.DELEGATED),
        (DELEGATION, _delegation(delegate=OTHER), TopUpPath.NOT_DELEGATE),
        (DELEGATION, _delegation(terminated=True), TopUpPath.TERMINATED),
        (BOT, _delegation(), TopUpPath.DIRECT),  # configured delegation, but the key is the depositor
    ],
)
def test_path_follows_the_dsm_top_up_depositor(depositor, delegation, expected):
    bot = _make_bot(depositor, delegation)
    assert bot._resolve_topup_path() is expected


@pytest.mark.unit
@pytest.mark.parametrize(
    ('depositor', 'delegation', 'warned'), [(BOT, None, False), (OTHER, None, True), (DELEGATION, _delegation(terminated=True), True)]
)
def test_unusable_path_is_logged(caplog, depositor, delegation, warned):
    """The metric alone is easy to miss while every top-up reverts in the dry-run."""
    _make_bot(depositor, delegation)._resolve_topup_path()
    assert any('No identity can call DSM.topUpBufferedEther' in r.getMessage() for r in caplog.records) is warned


@pytest.mark.unit
def test_path_in_dry_mode(monkeypatch):
    monkeypatch.setattr(variables, 'ACCOUNT', None)
    assert _make_bot(OTHER)._resolve_topup_path() is TopUpPath.DIRECT
    assert _make_bot(DELEGATION, _delegation(delegate=OTHER))._resolve_topup_path() is TopUpPath.DELEGATED


@pytest.mark.unit
def test_validate_refuses_to_start_with_delegation_but_no_usable_path(monkeypatch):
    monkeypatch.setattr(variables, 'ENABLE_TOP_UP', True)
    monkeypatch.setattr(variables, 'DELEGATION_CONTRACT_ADDRESS', DELEGATION)
    with pytest.raises(ValueError, match='DSM top-up depositor'):
        _make_bot(DELEGATION, _delegation(delegate=OTHER))


# ─── gates ───────────────────────────────────────────────────────────────────


@pytest.mark.unit
@pytest.mark.parametrize('paused', [True, False])
def test_dsm_pause_gates_top_ups(monkeypatch, paused):
    """LIP-44: one pause for seed deposits and top-ups; there is no gateway to read."""
    monkeypatch.setattr(variables, 'ENABLE_TOP_UP', True)
    bot = _make_bot()
    bot._refresh_state = Mock()
    bot._common_preconditions = Mock(return_value=True)
    bot.w3.lido.deposit_security_module.is_deposits_paused.return_value = paused
    bot.w3.lido.lido.get_depositable_ether.return_value = 100 * ETH
    bot.w3.lido.staking_router.get_deposit_allocations.return_value = (0, [], [])
    bot.w3.lido.staking_router.get_all_staking_module_digests.return_value = []
    bot._phase_seed = Mock(return_value=PhaseOutcome.SKIPPED)
    bot._phase_full_and_topup = Mock(return_value=PhaseOutcome.SKIPPED)

    bot._execute_actual(1)

    assert bot._phase_full_and_topup.call_args.args[5] is (not paused)  # top_up_enabled
    assert TOPUP_GATEWAY_PAUSED._value.get() == 0
    assert _execution_path() == 'direct'


@pytest.mark.unit
@pytest.mark.parametrize(('passed', 'outcome'), [(False, PhaseOutcome.WAIT_DISTANCE), (True, PhaseOutcome.SENT)])
def test_top_up_waits_for_the_dsm_wide_deposit_distance(passed, outcome):
    bot = _make_bot()
    bot.w3.lido.deposit_security_module.is_min_deposit_distance_passed.return_value = passed
    bot._top_up_to_module = Mock(return_value=PhaseOutcome.SENT)
    candidate = ModuleCandidate(0, 5, 2, Wei(0), '0xm', Wei(ETH))

    assert bot._try_top_up(candidate, Phase.B, Mock()) is outcome
    bot.w3.lido.deposit_security_module.is_min_deposit_distance_passed.assert_called_once_with(5)


# ─── tx ──────────────────────────────────────────────────────────────────────


@pytest.mark.unit
def test_select_strategy_follows_dsm_version():
    bot = _make_bot()
    assert isinstance(bot._select_topup_strategy(MODULE_TYPE_CMV2), CMv2OptimisticTopUpStrategy)
    assert isinstance(bot._select_topup_strategy(MODULE_TYPE_CSM), CSM02OptimisticTopUpStrategy)


def _planning_state(canonical: bool = True) -> Mock:
    """Beacon state planned on block 100; the chain still has it unless `canonical` is False."""
    state = Mock(execution_block_number=100, execution_block_hash=b'\x0a' * 32)
    return Mock(return_value=state), {'hash': b'\x0a' * 32 if canonical else b'\x0b' * 32}


def _optimistic_call(
    bot: DepositorBot,
    allocation: int,
    max_deposits_per_block: int,
    budget_at_send: int | None = None,
    limits=(4 * ETH, 0),
    canonical: bool = True,
):
    sr = bot.w3.lido.staking_router
    sr.get_staking_module_max_deposits_per_block.return_value = max_deposits_per_block
    # the budget re-read right before sending: module 5 is the second module
    sr.get_staking_module_ids.return_value = [1, 5]
    sr.get_deposit_allocations.return_value = (0, [0, allocation if budget_at_send is None else budget_at_send], [0, 0])
    strategy = Mock()
    strategy.get_topup_request.return_value = TopUpRequest(
        [TopUpKey(7, 3, b'\x01' * 48, limits[0]), TopUpKey(9, 4, b'\x02' * 48, limits[1])]
    )
    bot.w3.transaction.check.return_value = True
    bot.w3.transaction.send.return_value = True
    ensure_beacon_state, block = _planning_state(canonical)
    bot.w3.eth.get_block.return_value = block
    outcome = bot._optimistic_top_up(strategy, 5, '0xm', Wei(allocation), ensure_beacon_state)
    return outcome, strategy


@pytest.mark.unit
def test_optimistic_top_up_caps_allocation_and_sends_dsm_call():
    bot = _make_bot()
    outcome, strategy = _optimistic_call(bot, allocation=1000 * ETH, max_deposits_per_block=3)

    assert outcome is PhaseOutcome.SENT
    # StakingRouter funds a call with at most maxDepositsPerBlock × 32 ETH
    assert strategy.get_topup_request.call_args.args[4] == 96 * ETH
    dsm = bot.w3.lido.deposit_security_module
    dsm.top_up_buffered_ether.assert_called_once_with(5, [7, 9], [3, 4], [4 * ETH, 0])
    bot.w3.transaction.send.assert_called_once_with(dsm.top_up_buffered_ether.return_value, False, 6)


@pytest.mark.unit
def test_optimistic_top_up_is_wrapped_before_the_dry_run_on_the_delegated_path():
    delegation = _delegation()
    bot = _make_bot(DELEGATION, delegation)
    bot._topup_path = TopUpPath.DELEGATED

    _optimistic_call(bot, allocation=10 * ETH, max_deposits_per_block=1)

    delegation.wrap.assert_called_once_with(bot.w3.lido.deposit_security_module.top_up_buffered_ether.return_value)
    bot.w3.transaction.check.assert_called_once_with(delegation.wrap.return_value)


@pytest.mark.unit
def test_optimistic_top_up_skips_when_the_budget_shrank_while_planning():
    """The module would pay less without reverting, and the call would still take the DSM-wide slot."""
    bot = _make_bot()
    outcome, _strategy = _optimistic_call(bot, allocation=10 * ETH, max_deposits_per_block=1, budget_at_send=2 * ETH)

    assert outcome is PhaseOutcome.SKIPPED
    bot.w3.lido.deposit_security_module.top_up_buffered_ether.assert_not_called()
    bot.w3.transaction.send.assert_not_called()


@pytest.mark.unit
@pytest.mark.parametrize('limits', [(4 * ETH, 0), (0, 0)])
def test_optimistic_top_up_skips_when_the_planning_block_was_reorged_out(limits):
    """Pending deposits of an orphaned state lower a limit, and CSM would drop the key as complete."""
    bot = _make_bot()
    outcome, _strategy = _optimistic_call(bot, allocation=10 * ETH, max_deposits_per_block=1, limits=limits, canonical=False)

    assert outcome is PhaseOutcome.SKIPPED
    bot.w3.eth.get_block.assert_called_once_with(100)
    bot.w3.transaction.send.assert_not_called()


@pytest.mark.unit
def test_optimistic_top_up_budget_at_send_is_capped_per_call():
    """Budget above the per-call cap still covers a plan within the cap."""
    bot = _make_bot()
    outcome, _strategy = _optimistic_call(
        bot, allocation=1000 * ETH, max_deposits_per_block=1, budget_at_send=40 * ETH, limits=(32 * ETH, 0)
    )
    assert outcome is PhaseOutcome.SENT


@pytest.mark.unit
def test_flush_only_call_needs_no_budget():
    """A full CSM queue is flushed with zero limits: nothing to fund, so a zero budget is fine."""
    bot = _make_bot()
    outcome, _strategy = _optimistic_call(bot, allocation=0, max_deposits_per_block=1, limits=(0, 0))

    assert outcome is PhaseOutcome.SENT
    bot.w3.lido.staking_router.get_deposit_allocations.assert_not_called()


@pytest.mark.unit
def test_below_v6_the_dsm_top_up_depositor_is_never_read():
    """DSM v5 has no getTopUpDepositor(): the gateway's TOP_UP_ROLE decides."""
    bot = _make_bot(optimistic=False)
    bot.w3.lido.topup_gateway.has_role.return_value = True

    assert bot._resolve_topup_path() is TopUpPath.DIRECT
    bot.w3.lido.deposit_security_module.get_top_up_depositor.assert_not_called()


@pytest.mark.unit
def test_v6_module_goes_to_the_optimistic_strategy():
    bot = _make_bot()
    bot.w3.lido.staking_module.return_value.get_type.return_value = MODULE_TYPE_CMV2
    bot._cmv2_optimistic_strategy.is_gas_price_ok = Mock(return_value=True)
    bot._optimistic_top_up = Mock(return_value=PhaseOutcome.SENT)

    assert bot._top_up_to_module(5, '0xm', Wei(ETH), Mock()) is PhaseOutcome.SENT
    assert bot._optimistic_top_up.call_args.args[0] is bot._cmv2_optimistic_strategy


@pytest.mark.unit
def test_no_request_skips_the_module():
    bot = _make_bot()
    bot.w3.lido.staking_router.get_staking_module_max_deposits_per_block.return_value = 1
    strategy = Mock()
    strategy.get_topup_request.return_value = None

    assert bot._optimistic_top_up(strategy, 5, '0xm', Wei(10 * ETH), Mock()) is PhaseOutcome.SKIPPED
    bot.w3.lido.deposit_security_module.top_up_buffered_ether.assert_not_called()


@pytest.mark.unit
def test_failed_dry_run_is_tx_failed():
    bot = _make_bot()
    failures = TOPUP_TX_SEND.labels('failure', 5)._value.get()
    bot.w3.transaction.check.return_value = False
    bot.w3.lido.staking_router.get_staking_module_max_deposits_per_block.return_value = 1
    bot.w3.lido.staking_router.get_staking_module_ids.return_value = [5]
    bot.w3.lido.staking_router.get_deposit_allocations.return_value = (0, [10 * ETH], [0])
    strategy = Mock()
    strategy.get_topup_request.return_value = TopUpRequest([TopUpKey(7, 3, b'\x01' * 48, 4 * ETH)])
    ensure_beacon_state, bot.w3.eth.get_block.return_value = _planning_state()

    assert bot._optimistic_top_up(strategy, 5, '0xm', Wei(10 * ETH), ensure_beacon_state) is PhaseOutcome.TX_FAILED
    bot.w3.transaction.send.assert_not_called()
    assert TOPUP_TX_SEND.labels('failure', 5)._value.get() == failures + 1
