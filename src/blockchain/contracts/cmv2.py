import logging

from web3.types import BlockIdentifier, Wei

from blockchain.contracts.base_module import BaseModuleContract

logger = logging.getLogger(__name__)


class CMV2Contract(BaseModuleContract):
    abi_path = './interfaces/ICMV2.json'

    def get_deposits_allocation(
        self,
        deposit_amount: Wei,
        block_identifier: BlockIdentifier = 'latest',
    ) -> tuple:
        """Returns operator-level allocation for top-up.

        Returns:
            (allocated, operatorIds[], allocations[])
        """
        response = self.functions.getDepositsAllocation(
            deposit_amount,
        ).call(block_identifier=block_identifier)
        logger.info(
            {
                'msg': f'Call `getDepositsAllocation({deposit_amount})`.',
                'value': response,
                'block_identifier': repr(block_identifier),
            }
        )
        return response

    def get_signing_keys(
        self,
        node_operator_id: int,
        start_index: int,
        keys_count: int,
        block_identifier: BlockIdentifier = 'latest',
    ) -> bytes:
        """Concatenated 48-byte pubkeys stored by the module for keys [start_index, start_index + keys_count) of an operator."""
        response = self.functions.getSigningKeys(node_operator_id, start_index, keys_count).call(block_identifier=block_identifier)
        logger.info(
            {
                'msg': f'Call `getSigningKeys({node_operator_id}, {start_index}, {keys_count})`.',
                'block_identifier': repr(block_identifier),
            }
        )
        return bytes(response)
