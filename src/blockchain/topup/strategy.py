import abc
import logging
from collections.abc import Callable

from web3.types import Wei

import variables
from blockchain.beacon_state.state import BeaconStateData
from blockchain.consolidation.indexer import ConsolidationIndexer
from blockchain.deposit_strategy.gas_price_calculator import GasPriceCalculator
from blockchain.topup.types import TopUpProofData, TopUpRequest
from blockchain.typings import Web3
from metrics.metrics import TOPUP_GAS_FEE
from providers.keys_api import KeysAPIClient

logger = logging.getLogger(__name__)


class TopUpStrategyBase:
    def __init__(self, w3: Web3, gas_price_calculator: GasPriceCalculator):
        self.w3 = w3
        self._gas_price_calculator = gas_price_calculator

    def is_gas_price_ok(self) -> bool:
        current_gas_fee = self._gas_price_calculator.get_pending_base_fee()
        current_buffered_ether = self.w3.lido.lido.get_depositable_ether()
        recommended_gas_fee = self._gas_price_calculator.get_recommended_gas_fee()
        TOPUP_GAS_FEE.labels('current_fee').set(current_gas_fee)
        TOPUP_GAS_FEE.labels('recommended_fee').set(recommended_gas_fee)

        if current_buffered_ether > variables.MAX_BUFFERED_ETHERS:
            success = current_gas_fee <= variables.MAX_GAS_FEE
        else:
            success = recommended_gas_fee >= current_gas_fee

        logger.info(
            {
                'msg': 'Top-up gas price check.',
                'current_gas_fee': current_gas_fee,
                'recommended_gas_fee': recommended_gas_fee,
                'max_gas_fee': variables.MAX_GAS_FEE,
                'buffered_ether': current_buffered_ether,
                'success': success,
            }
        )
        return success


class TopUpStrategy(TopUpStrategyBase, abc.ABC):
    """Top-up through TopUpGateway with CL proofs (below DSM v6). Remove once LIP-44 is live."""

    @abc.abstractmethod
    def get_topup_candidates(
        self,
        keys_api: KeysAPIClient,
        ensure_beacon_state: Callable[[], BeaconStateData],
        module_id: int,
        module_address: str,
        module_allocation: Wei,
        max_validators: int,
        consolidation_indexer: ConsolidationIndexer,
    ) -> TopUpProofData | None:
        pass


class OptimisticTopUpStrategy(TopUpStrategyBase, abc.ABC):
    """Top-up through DSM.topUpBufferedEther (LIP-44, DSM v6): keys may be not active yet."""

    @abc.abstractmethod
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
        pass
