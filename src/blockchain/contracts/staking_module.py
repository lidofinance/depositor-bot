import logging

from blockchain.contracts.base_interface import ContractInterface

logger = logging.getLogger(__name__)


class StakingModuleContract(ContractInterface):
    abi_path = './interfaces/IStakingModule.json'

    # Per instance: there is one contract per module, so a shared lru_cache(maxsize=1) would evict on every call.
    _module_type: bytes | None = None

    def get_type(self) -> bytes:
        if self._module_type is not None:
            return self._module_type
        result = self.functions.getType().call()
        logger.info({'msg': 'Call `getType()`.', 'value': result, 'address': self.address})
        self._module_type = result
        return result
