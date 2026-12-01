import logging

from web3.types import BlockIdentifier

from blockchain.contracts.base_interface import ContractInterface

logger = logging.getLogger(__name__)


class CSM02Contract(ContractInterface):
    abi_path = './interfaces/ICSM02.json'

    def get_keys_for_top_up(self, max_key_count: int, block_identifier: BlockIdentifier = 'latest') -> list[bytes]:
        """Fetch up to `max_key_count` validator pubkeys from the module's top-up queue, in queue order.

        Fewer than `max_key_count` are returned if the queue is shorter.
        """
        response = self.functions.getKeysForTopUp(max_key_count).call(block_identifier=block_identifier)
        logger.info(
            {
                'msg': f'Call `getKeysForTopUp({max_key_count})`.',
                'keys_count': len(response),
                'block_identifier': repr(block_identifier),
            }
        )
        return response

    def get_top_up_queue_capacity(self, block_identifier: BlockIdentifier = 'latest') -> int:
        """Free seats left in the top-up queue. 0 means the queue is full, which caps the module's seed
        capacity to zero (getStakingModuleSummary). Clamped like `TopUpQueueLib.capacity`: the limit can be
        set below the current length."""
        _enabled, limit, length, _head = self.functions.getTopUpQueue().call(block_identifier=block_identifier)
        capacity = max(limit - length, 0)
        logger.info(
            {
                'msg': 'Call `getTopUpQueue()`.',
                'limit': limit,
                'length': length,
                'capacity': capacity,
                'block_identifier': repr(block_identifier),
            }
        )
        return capacity

    def get_key_allocated_balances(
        self,
        node_operator_id: int,
        start_index: int,
        keys_count: int,
        block_identifier: BlockIdentifier = 'latest',
    ) -> list[int]:
        """Module-tracked top-up balance (wei, above the 32 ETH seed) for keys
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

    def is_target_limit_reached(self, node_operator_id: int, block_identifier: BlockIdentifier = 'latest') -> bool:
        """The operator has a manual target limit and as many non-withdrawn deposited keys as it allows.

        The module then gives its keys a zero top-up (`NodeOperatorOps.isTargetLimitReached`).
        """
        operator = self.functions.getNodeOperator(node_operator_id).call(block_identifier=block_identifier)
        reached = operator.targetLimitMode != 0 and operator.targetLimit <= operator.totalDepositedKeys - operator.totalWithdrawnKeys
        logger.info(
            {
                'msg': f'Call `getNodeOperator({node_operator_id})`.',
                'target_limit_mode': operator.targetLimitMode,
                'target_limit': operator.targetLimit,
                'target_limit_reached': reached,
                'block_identifier': repr(block_identifier),
            }
        )
        return reached
