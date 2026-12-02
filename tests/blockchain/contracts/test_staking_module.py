from collections import Counter

import pytest
from web3 import Web3
from web3.providers import BaseProvider

from blockchain.contracts.staking_module import StakingModuleContract

MODULE_TYPES = {
    '0x1111111111111111111111111111111111111111': b'curated-onchain-v1'.ljust(32, b'\x00'),
    '0x2222222222222222222222222222222222222222': b'community-onchain-v1'.ljust(32, b'\x00'),
}


class GetTypeProvider(BaseProvider):
    """Answers getType() for MODULE_TYPES and counts eth_call per contract address."""

    def __init__(self):
        super().__init__()
        self.calls: Counter[str] = Counter()

    def make_request(self, method, params):
        if method == 'eth_chainId':
            return {'jsonrpc': '2.0', 'id': 1, 'result': '0x1'}
        if method == 'eth_call':
            address = Web3.to_checksum_address(params[0]['to'])
            self.calls[address] += 1
            return {'jsonrpc': '2.0', 'id': 1, 'result': '0x' + MODULE_TYPES[address.lower()].hex()}
        raise NotImplementedError(method)


@pytest.mark.unit
def test_get_type_is_read_once_per_module():
    provider = GetTypeProvider()
    w3 = Web3(provider)
    modules = [w3.eth.contract(address=Web3.to_checksum_address(a), ContractFactoryClass=StakingModuleContract) for a in MODULE_TYPES]

    for _ in range(3):
        for module in modules:
            assert module.get_type() == MODULE_TYPES[module.address.lower()]

    assert provider.calls == Counter({module.address: 1 for module in modules})
