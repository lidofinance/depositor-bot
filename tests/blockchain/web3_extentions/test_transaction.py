import logging
from unittest.mock import Mock, patch

import pytest
from hexbytes import HexBytes
from web3.exceptions import ContractLogicError

import variables
from blockchain.web3_extentions.transaction import RECEIPT_POLL_LATENCY_SECONDS, TransactionUtils


@pytest.mark.unit
def test_get_priority_fee(web3_lido_unit):
    tu = TransactionUtils(web3_lido_unit)
    tu.w3.eth.fee_history = Mock(return_value={'reward': [[50]]})

    assert tu._get_priority_fee(0, 10, 30) == 30
    assert tu._get_priority_fee(0, 10, 70) == 50
    assert tu._get_priority_fee(0, 60, 70) == 60


@pytest.mark.unit
def test_protector_no_account(web3_lido_unit, caplog):
    caplog.set_level(logging.INFO)

    tu = TransactionUtils(web3_lido_unit)
    variables.CREATE_TRANSACTIONS = False
    tu.send(None, False, 10)
    assert 'Account was not provided. Sending transaction skipped.' in caplog.messages[-1]


@pytest.mark.unit
def test_protector_create_tx(web3_lido_unit, set_integration_account, caplog):
    caplog.set_level(logging.INFO)

    tu = TransactionUtils(web3_lido_unit)
    variables.CREATE_TRANSACTIONS = False
    tu.send(None, False, 10)
    assert 'Dry mode activated. Sending transaction skipped.' in caplog.messages[-1]


class Transaction:
    args = {}

    def estimate_gas(self, params: dict) -> int:
        return 0


@pytest.mark.unit
def test_estimate_gas(web3_lido_unit, set_account):
    tx = Transaction()

    tx.estimate_gas = Mock(return_value=variables.CONTRACT_GAS_LIMIT * 2)
    gas_amount = web3_lido_unit.transaction._estimate_gas(tx, variables.ACCOUNT.address)
    assert gas_amount == variables.CONTRACT_GAS_LIMIT

    tx.estimate_gas = Mock(return_value=100)
    gas_amount = web3_lido_unit.transaction._estimate_gas(tx, variables.ACCOUNT.address)
    assert gas_amount == 130

    tx.estimate_gas = Mock(side_effect=ContractLogicError())
    gas_amount = web3_lido_unit.transaction._estimate_gas(tx, variables.ACCOUNT.address)
    assert gas_amount == variables.CONTRACT_GAS_LIMIT


def _receipt(status: int) -> dict:
    return {'status': status, 'transactionHash': HexBytes('0x' + 'ab' * 32)}


def _signed_tx() -> Mock:
    return Mock(raw_transaction=b'raw')


@pytest.mark.unit
@pytest.mark.parametrize(('status', 'expected'), [(1, True), (0, False)])
def test_classic_send_reports_receipt_status(web3_lido_unit, status, expected):
    web3_lido_unit.eth.send_raw_transaction = Mock(return_value=HexBytes('0x' + 'ab' * 32))
    web3_lido_unit.eth.wait_for_transaction_receipt = Mock(return_value=_receipt(status))

    assert web3_lido_unit.transaction.classic_send(_signed_tx(), 6) is expected


@pytest.mark.unit
@pytest.mark.parametrize(('status', 'expected'), [(1, True), (0, False)])
def test_relay_send_reports_receipt_status(web3_lido_unit, status, expected):
    web3_lido_unit.eth.wait_for_transaction_receipt = Mock(return_value=_receipt(status))

    with patch('blockchain.web3_extentions.transaction.PrivateRelayClient') as relay:
        relay.return_value.send_private_tx = Mock(return_value=HexBytes('0x' + 'ab' * 32))
        assert web3_lido_unit.transaction.relay_send(_signed_tx(), 6) is expected


@pytest.mark.unit
@pytest.mark.parametrize('send', ['classic_send', 'relay_send'])
def test_send_polls_receipt_once_per_second(web3_lido_unit, send):
    """web3 polls every 0.1s by default: up to ~840 eth_getTransactionReceipt per tx at the 84s timeout."""
    web3_lido_unit.eth.send_raw_transaction = Mock(return_value=HexBytes('0x' + 'ab' * 32))
    web3_lido_unit.eth.wait_for_transaction_receipt = Mock(return_value=_receipt(1))

    with patch('blockchain.web3_extentions.transaction.PrivateRelayClient') as relay:
        relay.return_value.send_private_tx = Mock(return_value=HexBytes('0x' + 'ab' * 32))
        getattr(web3_lido_unit.transaction, send)(_signed_tx(), 6)

    _, kwargs = web3_lido_unit.eth.wait_for_transaction_receipt.call_args
    assert kwargs['poll_latency'] == RECEIPT_POLL_LATENCY_SECONDS == 1


@pytest.mark.unit
def test_broadcasting_enabled(set_integration_account):
    assert TransactionUtils.broadcasting_enabled() is True

    variables.CREATE_TRANSACTIONS = False
    assert TransactionUtils.broadcasting_enabled() is False

    variables.CREATE_TRANSACTIONS = True
    variables.ACCOUNT = None
    assert TransactionUtils.broadcasting_enabled() is False
