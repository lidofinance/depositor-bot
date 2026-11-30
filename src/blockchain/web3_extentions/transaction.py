# pyright: reportTypedDictNotRequiredAccess=false

import logging

from eth_account.datastructures import SignedTransaction
from eth_typing import ChecksumAddress
from web3 import Web3
from web3.contract.contract import ContractFunction
from web3.exceptions import ContractLogicError, TimeExhausted
from web3.module import Module
from web3.types import TxParams, TxReceipt, Wei

import variables
from blockchain.constants import SLOT_TIME
from blockchain.web3_extentions.private_relay import PrivateRelayClient, PrivateRelayException
from metrics.metrics import TX_SEND

logger = logging.getLogger(__name__)

RECEIPT_POLL_LATENCY_SECONDS = 1


class TransactionUtils(Module):
    w3: Web3

    @staticmethod
    def check(transaction: ContractFunction) -> bool:
        try:
            call_params = {'from': variables.ACCOUNT.address} if variables.ACCOUNT else {}
            transaction.call(call_params)
        except (ValueError, ContractLogicError) as error:
            logger.error({'msg': 'Local transaction reverted.', 'error': str(error)})
            return False

        logger.info({'msg': 'Tx local call succeed.'})
        return True

    @staticmethod
    def broadcasting_enabled() -> bool:
        return bool(variables.ACCOUNT) and variables.CREATE_TRANSACTIONS

    def send(
        self,
        transaction: ContractFunction,
        use_relay: bool,
        timeout_in_blocks: int,
    ) -> bool:
        if not variables.ACCOUNT:
            logger.info({'msg': 'Account was not provided. Sending transaction skipped.'})
            return True

        if not variables.CREATE_TRANSACTIONS:
            logger.info({'msg': 'Dry mode activated. Sending transaction skipped.'})
            return True

        pending = self.w3.eth.get_block('pending')

        priority = self._get_priority_fee(
            variables.GAS_PRIORITY_FEE_PERCENTILE,
            variables.MIN_PRIORITY_FEE,
            variables.MAX_PRIORITY_FEE,
        )

        gas_limit = self._estimate_gas(transaction, variables.ACCOUNT.address)

        transaction_dict = transaction.build_transaction(
            TxParams(
                {
                    'from': variables.ACCOUNT.address,
                    'gas': gas_limit,
                    'maxFeePerGas': Wei(pending['baseFeePerGas'] * 2 + priority),
                    'maxPriorityFeePerGas': priority,
                    'nonce': self.w3.eth.get_transaction_count(variables.ACCOUNT.address),
                }
            )
        )

        signed = self.w3.eth.account.sign_transaction(transaction_dict, variables.ACCOUNT._private_key)

        status = False
        if not variables.RELAY_RPC or not variables.AUCTION_BUNDLER_PRIVATE_KEY or not use_relay:
            status = self.classic_send(signed, timeout_in_blocks)
        else:
            try:
                status = self.relay_send(signed, timeout_in_blocks)
            except PrivateRelayException as error:
                logger.error({'msg': 'Private relay error.', 'error': repr(error)})

        if status:
            TX_SEND.labels('success').inc()
            logger.info({'msg': 'Transaction found in blockchain.'})
        else:
            TX_SEND.labels('failure').inc()
            logger.warning({'msg': 'Transaction failed.'})

        return status

    @staticmethod
    def _estimate_gas(transaction: ContractFunction, account_address: ChecksumAddress) -> int:
        try:
            gas = transaction.estimate_gas({'from': account_address})
        except ContractLogicError as error:
            logger.warning({'msg': 'Can not estimate gas. Contract logic error.', 'error': str(error)})
            return variables.CONTRACT_GAS_LIMIT
        except ValueError as error:
            logger.warning({'msg': 'Can not estimate gas. Execution reverted.', 'error': str(error)})
            return variables.CONTRACT_GAS_LIMIT

        return min(
            variables.CONTRACT_GAS_LIMIT,
            int(gas * 1.3),
        )

    def relay_send(self, signed_tx: SignedTransaction, timeout_in_blocks: int) -> bool:
        prl = PrivateRelayClient(self.w3, variables.RELAY_RPC, variables.AUCTION_BUNDLER_PRIVATE_KEY)
        tx_hash = prl.send_private_tx(signed_tx, timeout_in_blocks)
        logger.info({'msg': 'Transaction send to private relay.', 'tx_hash': tx_hash})

        try:
            tx_receipt = self.w3.eth.wait_for_transaction_receipt(
                tx_hash, (timeout_in_blocks + 1) * SLOT_TIME, poll_latency=RECEIPT_POLL_LATENCY_SECONDS
            )
        except TimeExhausted:
            logger.warning({'msg': 'Sent transaction not included in blockchain before timeout.', 'tx_hash': tx_hash})
            return False

        logger.info({'msg': 'Sent transaction included in blockchain.', 'value': repr(tx_receipt)})
        return self._succeeded(tx_receipt)

    def classic_send(self, signed_tx: SignedTransaction, timeout_in_blocks: int) -> bool:
        try:
            tx_hash = self.w3.eth.send_raw_transaction(signed_tx.raw_transaction)
        except Exception as error:
            logger.error({'msg': 'Transaction reverted.', 'value': str(error)})
            return False

        logger.info({'msg': 'Transaction sent.', 'value': tx_hash.hex()})
        try:
            tx_receipt = self.w3.eth.wait_for_transaction_receipt(
                tx_hash, (timeout_in_blocks + 1) * SLOT_TIME, poll_latency=RECEIPT_POLL_LATENCY_SECONDS
            )
        except TimeExhausted:
            logger.warning({'msg': 'Sent transaction not included in blockchain before timeout.', 'value': tx_hash.hex()})
            return False

        logger.info({'msg': 'Sent transaction included in blockchain.', 'value': tx_receipt['transactionHash'].hex()})
        return self._succeeded(tx_receipt)

    @staticmethod
    def _succeeded(tx_receipt: TxReceipt) -> bool:
        # A mined transaction can still have reverted; inclusion alone is not success.
        if tx_receipt['status'] == 1:
            return True

        logger.error({'msg': 'Sent transaction reverted on-chain.', 'value': tx_receipt['transactionHash'].hex()})
        return False

    def _get_priority_fee(self, percentile: int, min_priority_fee: Wei, max_priority_fee: Wei) -> Wei:
        return min(
            max(
                self.w3.eth.fee_history(1, 'latest', reward_percentiles=[percentile])['reward'][0][0],
                min_priority_fee,
            ),
            max_priority_fee,
        )
