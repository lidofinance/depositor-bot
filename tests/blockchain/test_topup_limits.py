import pytest

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH
from blockchain.topup.key_state import KeyState, PendingDeposit
from blockchain.topup.limits import ETH, GWEI, TOP_UP_STEP_WEI, cl_limit_wei, floor_to_step, module_limit_wei


def _key(balance_eth: float = 0, pending_eth: tuple[float, ...] = (), incoming_eth: float = 0, in_registry: bool = True) -> KeyState:
    return KeyState(
        pubkey=b'\x01' * 48,
        validator_index=1 if in_registry else None,
        balance=int(balance_eth * GWEI),
        withdrawal_credentials=b'\x02' + b'\x00' * 31 if in_registry else None,
        slashed=False,
        exit_epoch=FAR_FUTURE_EPOCH,
        pending_deposits=tuple(PendingDeposit(b'\x02' + b'\x00' * 31, int(a * GWEI), b'') for a in pending_eth),
        incoming_consolidations=int(incoming_eth * GWEI),
    )


@pytest.mark.unit
@pytest.mark.parametrize(
    ('amount', 'expected'),
    [(0, 0), (-5 * ETH, 0), (TOP_UP_STEP_WEI - 1, 0), (TOP_UP_STEP_WEI, TOP_UP_STEP_WEI), (5 * ETH + 1, 4 * ETH)],
)
def test_floor_to_step(amount, expected):
    assert floor_to_step(amount) == expected


@pytest.mark.unit
def test_cl_limit_for_key_still_in_deposit_queue():
    """Seed of 32 ETH still pending: the key can take the rest up to 2,048 ETH."""
    assert cl_limit_wei(_key(pending_eth=(32,), in_registry=False)) == 2016 * ETH


@pytest.mark.unit
def test_cl_limit_counts_balance_pending_deposits_and_consolidations():
    # 2048 - (100.5 + 10 + 3 + 32) = 1902.5 → 1902 after rounding down to the 2 ETH step
    assert cl_limit_wei(_key(balance_eth=100.5, pending_eth=(10, 3), incoming_eth=32)) == 1902 * ETH


@pytest.mark.unit
def test_cl_limit_uses_actual_balance_not_effective_balance():
    """Rewards above the effective balance count: limit is never planned past 2,048 ETH of real balance."""
    assert cl_limit_wei(_key(balance_eth=2046.9)) == 0
    assert cl_limit_wei(_key(balance_eth=2046)) == TOP_UP_STEP_WEI


@pytest.mark.unit
def test_cl_limit_is_zero_above_the_cap():
    assert cl_limit_wei(_key(balance_eth=2047, incoming_eth=32)) == 0


@pytest.mark.unit
@pytest.mark.parametrize(
    ('allocated_eth', 'expected_eth'),
    [(0, 2016), (2013, 2), (2014, 2), (2015, 0), (2016, 0), (2100, 0)],
)
def test_module_limit(allocated_eth, expected_eth):
    assert module_limit_wei(allocated_eth * ETH) == expected_eth * ETH
