# pyright: reportTypedDictNotRequiredAccess=false

import logging
from collections import deque

import numpy
from eth_typing import BlockNumber
from web3.types import FeeHistory, Wei

import variables
from blockchain.typings import Web3

logger = logging.getLogger(__name__)


class GasPriceCalculator:
    _BLOCKS_IN_ONE_DAY = 24 * 60 * 60 // 12
    _REQUEST_SIZE = 1024

    def __init__(self, w3: Web3):
        self.w3 = w3
        self._base_fees: deque[Wei] = deque(maxlen=0)
        self._newest_block = -1

    def get_pending_base_fee(self) -> Wei:
        base_fee_per_gas = self.w3.eth.get_block('pending')['baseFeePerGas']
        logger.info({'msg': 'Fetch base_fee_per_gas for pending block.', 'value': base_fee_per_gas})
        return base_fee_per_gas

    def get_recommended_gas_fee(self) -> Wei:
        gas_history = self._fetch_gas_fee_history(variables.GAS_FEE_PERCENTILE_DAYS_HISTORY_1)
        return Wei(int(numpy.percentile(gas_history, variables.GAS_FEE_PERCENTILE_1))) + variables.GAS_ADDENDUM

    def _fetch_gas_fee_history(self, days: int) -> list[Wei]:
        """Base fees of the last `days` of blocks up to latest. Only blocks newer than the previous call are fetched."""
        window = days * self._BLOCKS_IN_ONE_DAY
        if self._base_fees.maxlen != window:
            self._base_fees = deque(maxlen=window)
            self._newest_block = -1

        stats = self.w3.eth.fee_history(self._REQUEST_SIZE, 'latest', [])
        fees = self._block_base_fees(stats)
        newest_block = stats['oldestBlock'] + len(fees) - 1
        new_blocks = newest_block - self._newest_block

        if self._newest_block == -1 or new_blocks > len(fees):
            self._base_fees.clear()
            self._base_fees.extend(self._fetch_base_fees_before(stats['oldestBlock'], window - len(fees)))
            self._base_fees.extend(fees)
            self._newest_block = newest_block
        elif new_blocks > 0:
            self._base_fees.extend(fees[-new_blocks:])
            self._newest_block = newest_block
        # new_blocks <= 0: the endpoint is at or behind the head already seen, the window stays as is.

        logger.info({'msg': 'Fetch gas fee history.', 'value': {'block_number': self._newest_block, 'new_blocks': new_blocks}})
        return list(self._base_fees)

    def _fetch_base_fees_before(self, block: BlockNumber, count: int) -> list[Wei]:
        fees: list[Wei] = []
        newest = block - 1
        while count > 0 and newest >= 0:
            stats = self.w3.eth.fee_history(min(self._REQUEST_SIZE, count), BlockNumber(newest), [])
            chunk = self._block_base_fees(stats)
            fees = chunk + fees
            count -= len(chunk)
            newest = stats['oldestBlock'] - 1
        return fees

    @staticmethod
    def _block_base_fees(stats: FeeHistory) -> list[Wei]:
        # baseFeePerGas has one extra trailing entry: the base fee of the block after the newest one.
        return list(stats['baseFeePerGas'][:-1])
