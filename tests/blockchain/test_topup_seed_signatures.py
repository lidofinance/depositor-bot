"""Seed signatures read from the module storage (LIP-44)."""

from unittest.mock import Mock

import pytest

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH
from blockchain.topup.key_state import KeyState
from blockchain.topup.seed_signatures import SeedSignatures, without_registry_entry
from providers.keys_api import LidoKey


def _pk(n: int) -> bytes:
    return bytes([n]) * 48


def _sig(n: int) -> bytes:
    return bytes([n]) * 96


def _key(n: int, index: int, operator: int = 0) -> LidoKey:
    return LidoKey(key='0x' + _pk(n).hex(), index=index, operatorIndex=operator)


def _module(stored: dict[tuple[int, int], int]):
    """Module storing key n (pubkey _pk(n), signature _sig(n)) at (operator, index)."""
    module = Mock()
    module.address = '0xmodule'
    module.get_signing_keys_with_signatures.side_effect = lambda op, start, count: (
        b''.join(_pk(stored.get((op, i), 0xEE)) for i in range(start, start + count)),
        b''.join(_sig(stored.get((op, i), 0xEE)) for i in range(start, start + count)),
    )
    return module


@pytest.mark.unit
def test_signatures_come_from_the_module_storage():
    module = _module({(0, 3): 1, (0, 5): 2, (1, 0): 3})
    keys = [_key(1, 3), _key(2, 5), _key(3, 0, operator=1)]

    assert SeedSignatures().read(module, 4, keys) == {_pk(1): _sig(1), _pk(2): _sig(2), _pk(3): _sig(3)}
    assert sorted(c.args for c in module.get_signing_keys_with_signatures.call_args_list) == [(0, 3, 3), (1, 0, 1)]


@pytest.mark.unit
def test_each_key_is_read_once():
    """A deposited key cannot change in the module storage."""
    module = _module({(0, 0): 1, (0, 1): 2})
    reader = SeedSignatures()
    reader.read(module, 4, [_key(1, 0)])
    reader.read(module, 4, [_key(1, 0), _key(2, 1)])

    assert [c.args for c in module.get_signing_keys_with_signatures.call_args_list] == [(0, 0, 1), (0, 1, 1)]


@pytest.mark.unit
def test_keys_api_pubkey_differs_from_the_module_storage():
    """The signature would belong to another key: the check would prove nothing, so the module is stopped."""
    module = _module({(0, 0): 9})
    assert SeedSignatures().read(module, 4, [_key(1, 0)]) is None


@pytest.mark.unit
def test_cached_key_replaced_after_a_reorg_is_read_again():
    """A reorg can drop the seed of key 1, and the operator can put key 2 at the same index."""
    stored = {(0, 0): 1}
    module = _module(stored)
    reader = SeedSignatures()
    assert reader.read(module, 4, [_key(1, 0)]) == {_pk(1): _sig(1)}

    stored[(0, 0)] = 2
    assert reader.read(module, 4, [_key(2, 0)]) == {_pk(2): _sig(2)}
    assert reader.read(module, 4, [_key(2, 0)]) == {_pk(2): _sig(2)}
    assert module.get_signing_keys_with_signatures.call_count == 2


@pytest.mark.unit
def test_mismatch_read_once_per_cycle():
    module = _module({(0, 0): 9})
    reader = SeedSignatures()
    assert reader.read(module, 4, [_key(1, 0)]) is None
    assert module.get_signing_keys_with_signatures.call_count == 1
    assert reader.read(module, 4, [_key(1, 0)]) is None
    assert module.get_signing_keys_with_signatures.call_count == 2


@pytest.mark.unit
def test_only_keys_without_a_registry_entry_need_the_seed_signature():
    def state(n: int, in_registry: bool) -> KeyState:
        return KeyState(_pk(n), 1 if in_registry else None, 0, None, False, FAR_FUTURE_EPOCH, (), 0)

    keys = [_key(1, 0), _key(2, 1), _key(3, 2)]
    states = {_pk(1): state(1, True), _pk(2): state(2, False)}  # key 3: the CL shows nothing, its seed may be dropped

    assert without_registry_entry(keys, states) == [_key(2, 1), _key(3, 2)]
