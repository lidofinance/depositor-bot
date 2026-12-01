import logging

from web3.types import BlockIdentifier

from blockchain.contracts.base_interface import ContractInterface

logger = logging.getLogger(__name__)


class BaseModuleContract(ContractInterface):
    """Calls shared by the modules built on `BaseModule` (CMv2, CSM): key storage and per-key top-up accounting."""

    def get_key_allocated_balances(
        self,
        node_operator_id: int,
        start_index: int,
        keys_count: int,
        block_identifier: BlockIdentifier = 'latest',
    ) -> list[int]:
        """Module-tracked top-up balance (wei, above the 32 ETH activation) for keys
        [start_index, start_index + keys_count) of an operator.
        """
        response = self.functions.getKeyAllocatedBalances(node_operator_id, start_index, keys_count).call(block_identifier=block_identifier)
        logger.info(
            {
                'msg': f'Call `getKeyAllocatedBalances({node_operator_id}, {start_index}, {keys_count})`.',
                'balances_count': len(response),
                'block_identifier': repr(block_identifier),
            }
        )
        return response

    def get_signing_keys_with_signatures(
        self,
        node_operator_id: int,
        start_index: int,
        keys_count: int,
        block_identifier: BlockIdentifier = 'latest',
    ) -> tuple[bytes, bytes]:
        """Concatenated 48-byte pubkeys and 96-byte deposit signatures the module stores for keys
        [start_index, start_index + keys_count) of an operator.
        """
        keys, signatures = self.functions.getSigningKeysWithSignatures(node_operator_id, start_index, keys_count).call(
            block_identifier=block_identifier
        )
        logger.info(
            {
                'msg': f'Call `getSigningKeysWithSignatures({node_operator_id}, {start_index}, {keys_count})`.',
                'block_identifier': repr(block_identifier),
            }
        )
        return bytes(keys), bytes(signatures)
