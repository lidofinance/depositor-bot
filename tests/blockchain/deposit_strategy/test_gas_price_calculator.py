from unittest.mock import Mock

import pytest

import variables
from blockchain.deposit_strategy.gas_price_calculator import GasPriceCalculator

MODULE_ID = 1


@pytest.mark.unit
def test_is_gas_price_ok(base_deposit_strategy):
    # Save and restore the globals this test mutates, otherwise the leaked values break later tests
    # (e.g. the integration deposit test reads MAX_GAS_FEE and would reject deposits).
    saved_max_gas_fee = variables.MAX_GAS_FEE
    saved_max_buffered = variables.MAX_BUFFERED_ETHERS
    try:
        base_deposit_strategy._gas_price_calculator.get_pending_base_fee = Mock(return_value=10)
        base_deposit_strategy._gas_price_calculator.get_recommended_gas_fee = Mock(return_value=20)
        variables.MAX_GAS_FEE = 300

        base_deposit_strategy._gas_price_calculator.w3.lido.lido.get_depositable_ether = Mock(return_value=100)
        variables.MAX_BUFFERED_ETHERS = 200
        assert base_deposit_strategy.is_gas_price_ok(MODULE_ID)

        base_deposit_strategy._gas_price_calculator.get_recommended_gas_fee = Mock(return_value=5)
        assert not base_deposit_strategy.is_gas_price_ok(MODULE_ID)

        base_deposit_strategy._gas_price_calculator.w3.lido.lido.get_depositable_ether = Mock(return_value=300)
        assert base_deposit_strategy.is_gas_price_ok(MODULE_ID)

        base_deposit_strategy._gas_price_calculator.get_pending_base_fee = Mock(return_value=400)
        assert not base_deposit_strategy.is_gas_price_ok(MODULE_ID)
    finally:
        variables.MAX_GAS_FEE = saved_max_gas_fee
        variables.MAX_BUFFERED_ETHERS = saved_max_buffered


@pytest.mark.unit
def test_get_recommended_gas_fee(gas_price_calculator):
    gas_price_calculator._fetch_gas_fee_history = Mock(return_value=list(range(11)))
    variables.GAS_FEE_PERCENTILE_DAYS_HISTORY_1 = 1
    variables.GAS_FEE_PERCENTILE_1 = 50

    assert gas_price_calculator.get_recommended_gas_fee() == 6000000005

    variables.GAS_FEE_PERCENTILE_1 = 30
    assert gas_price_calculator.get_recommended_gas_fee() == 6000000003


class FakeChain:
    """eth_feeHistory per the spec; the base fee of every block equals its number."""

    def __init__(self, latest: int):
        self.latest = latest
        self.requests = 0

    def fee_history(self, block_count, newest_block, reward_percentiles):
        self.requests += 1
        newest = self.latest if newest_block == 'latest' else newest_block
        oldest = max(0, newest - block_count + 1)
        return {'oldestBlock': oldest, 'baseFeePerGas': list(range(oldest, newest + 2))}


DAY = 7200


def _calculator(chain: FakeChain) -> GasPriceCalculator:
    w3 = Mock()
    w3.eth.fee_history = chain.fee_history
    return GasPriceCalculator(w3)


def _last_day(latest: int) -> list[int]:
    return list(range(latest - DAY + 1, latest + 1))


@pytest.mark.unit
def test_fee_history_cold_start_covers_last_day_up_to_latest():
    chain = FakeChain(latest=1_000_000)

    assert _calculator(chain)._fetch_gas_fee_history(1) == _last_day(1_000_000)
    assert chain.requests == 8


@pytest.mark.unit
@pytest.mark.parametrize('advance', [0, 1, 5, 1024])
def test_fee_history_fetches_only_new_blocks(advance):
    chain = FakeChain(latest=1_000_000)
    calculator = _calculator(chain)
    calculator._fetch_gas_fee_history(1)

    chain.latest += advance
    chain.requests = 0

    assert calculator._fetch_gas_fee_history(1) == _last_day(chain.latest)
    assert chain.requests == 1


@pytest.mark.unit
def test_fee_history_refetches_after_gap_longer_than_one_request():
    chain = FakeChain(latest=1_000_000)
    calculator = _calculator(chain)
    calculator._fetch_gas_fee_history(1)

    chain.latest += 1025

    assert calculator._fetch_gas_fee_history(1) == _last_day(chain.latest)


@pytest.mark.unit
def test_fee_history_keeps_window_when_endpoint_is_behind():
    """A fallback endpoint lagging behind the one used before must not shrink or reorder the window."""
    chain = FakeChain(latest=1_000_000)
    calculator = _calculator(chain)
    calculator._fetch_gas_fee_history(1)

    chain.latest -= 3

    assert calculator._fetch_gas_fee_history(1) == _last_day(1_000_000)


@pytest.mark.unit
def test_fee_history_resizes_when_days_change():
    chain = FakeChain(latest=1_000_000)
    calculator = _calculator(chain)
    calculator._fetch_gas_fee_history(1)

    assert calculator._fetch_gas_fee_history(2) == list(range(1_000_000 - 2 * DAY + 1, 1_000_001))


@pytest.mark.integration
def test_get_pending_base_fee(gas_price_calculator_integration):
    pending_gas = gas_price_calculator_integration.get_pending_base_fee()
    assert 1 <= pending_gas <= 1000 * 10**9


@pytest.mark.integration
def test_fetch_gas_fee_history(gas_price_calculator_integration):
    history = gas_price_calculator_integration._fetch_gas_fee_history(1)
    assert isinstance(history, list)
    assert len(history) == 1 * 24 * 60 * 60 / 12
