from unittest import mock
from unittest.mock import Mock

import pytest
from web3 import Web3

import variables
from blockchain.contracts.deposit_security_module import (
    DepositSecurityModuleContract,
    DepositSecurityModuleContractV5,
    DepositSecurityModuleContractV6,
)
from blockchain.web3_extentions.lido_contracts import (
    DSM_CONTRACT_BY_VERSION,
    GUARDIAN_DELEGATION_DSM_VERSION,
    OPTIMISTIC_TOP_UP_DSM_VERSION,
    ZERO_ADDRESS,
    ContractAddressChangedError,
    LidoContracts,
)

# Distinct valid addresses used across the resolver tests.
_GUARDIAN_1 = Web3.to_checksum_address('0x1111111111111111111111111111111111111111')
_GUARDIAN_2 = Web3.to_checksum_address('0x2222222222222222222222222222222222222222')
_DELEGATE_1 = Web3.to_checksum_address('0xaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa')
_DELEGATE_2 = Web3.to_checksum_address('0xbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb')


def _make_lido_contracts(
    guardians: list[str],
    delegate_of: dict[str, str],
    dsm_version: int = GUARDIAN_DELEGATION_DSM_VERSION,
) -> LidoContracts:
    """Build a LidoContracts without touching the chain: bypass __init__ and stub the two calls
    get_guardian_delegates depends on (getGuardians + each guardian's getDelegate). Defaults to the
    delegation-era DSM version so the resolver takes the getDelegate() path."""
    obj = LidoContracts.__new__(LidoContracts)
    obj.w3 = Web3()
    obj.dsm_version = dsm_version
    obj._delegates_cache = None
    obj._delegates_cached_at = 0.0
    obj.deposit_security_module = Mock()
    obj.deposit_security_module.get_guardians = Mock(return_value=guardians)

    def guardian_contract(address):
        contract = Mock()
        contract.get_delegate = Mock(return_value=delegate_of[address])
        return contract

    obj._guardian_contract = Mock(side_effect=guardian_contract)
    return obj


@pytest.mark.unit
def test_get_guardian_delegates_reverse_maps():
    lido = _make_lido_contracts(
        guardians=[_GUARDIAN_1, _GUARDIAN_2],
        delegate_of={_GUARDIAN_1: _DELEGATE_1, _GUARDIAN_2: _DELEGATE_2},
    )
    assert lido.get_guardian_delegates() == {_DELEGATE_1: _GUARDIAN_1, _DELEGATE_2: _GUARDIAN_2}


@pytest.mark.unit
def test_get_guardian_delegates_skips_zero_delegate():
    # A guardian with no active delegate (revoked/terminated) must not appear — its messages fail closed.
    lido = _make_lido_contracts(
        guardians=[_GUARDIAN_1, _GUARDIAN_2],
        delegate_of={_GUARDIAN_1: _DELEGATE_1, _GUARDIAN_2: ZERO_ADDRESS},
    )
    assert lido.get_guardian_delegates() == {_DELEGATE_1: _GUARDIAN_1}


@pytest.mark.unit
def test_get_guardian_delegates_shared_delegate_last_wins():
    # Should not happen on-chain, but a delegate shared by two guardians must not silently duplicate.
    lido = _make_lido_contracts(
        guardians=[_GUARDIAN_1, _GUARDIAN_2],
        delegate_of={_GUARDIAN_1: _DELEGATE_1, _GUARDIAN_2: _DELEGATE_1},
    )
    assert lido.get_guardian_delegates() == {_DELEGATE_1: _GUARDIAN_2}


@pytest.mark.unit
def test_get_guardian_delegates_pre_v5_returns_identity_map():
    """On a pre-delegation DSM (guardians are EOAs) guardians map to themselves and getDelegate() is
    never called — safe on-chain state, and behaviourally identical to the old bot."""
    lido = _make_lido_contracts(
        guardians=[_GUARDIAN_1, _GUARDIAN_2],
        delegate_of={},  # unused — must not be read
        dsm_version=GUARDIAN_DELEGATION_DSM_VERSION - 1,
    )
    assert lido.get_guardian_delegates() == {_GUARDIAN_1: _GUARDIAN_1, _GUARDIAN_2: _GUARDIAN_2}
    lido._guardian_contract.assert_not_called()


@pytest.mark.unit
def test_guardian_delegation_active_gates_on_version():
    lido = _make_lido_contracts(guardians=[], delegate_of={}, dsm_version=GUARDIAN_DELEGATION_DSM_VERSION)
    assert lido.guardian_delegation_active()

    lido.dsm_version = GUARDIAN_DELEGATION_DSM_VERSION - 1
    assert not lido.guardian_delegation_active()


@pytest.mark.unit
def test_dsm_contract_class_by_version():
    # v5 selects the delegation-aware contract class; v4 the legacy one.
    assert DSM_CONTRACT_BY_VERSION[5] is DepositSecurityModuleContractV5
    assert DSM_CONTRACT_BY_VERSION[4] is DepositSecurityModuleContract
    assert DSM_CONTRACT_BY_VERSION[6] is DepositSecurityModuleContractV6


@pytest.mark.unit
def test_optimistic_top_up_active_gates_on_version():
    lido = _make_lido_contracts(guardians=[], delegate_of={}, dsm_version=OPTIMISTIC_TOP_UP_DSM_VERSION)
    assert lido.optimistic_top_up_active()
    # v6 keeps the guardian delegation model of v5
    assert lido.guardian_delegation_active()

    lido.dsm_version = OPTIMISTIC_TOP_UP_DSM_VERSION - 1
    assert not lido.optimistic_top_up_active()


@pytest.mark.unit
def test_topup_gateway_not_loaded_from_dsm_v6():
    """LidoLocator has no topUpGateway() from DSM v6 — calling it would revert and stop every bot."""
    lido = _make_lido_contracts(guardians=[], delegate_of={}, dsm_version=OPTIMISTIC_TOP_UP_DSM_VERSION)
    lido.lido_locator = Mock()
    lido.topup_gateway = Mock()  # left over from a pre-v6 load

    lido._load_topup_gateway()

    lido.lido_locator.top_up_gateway.assert_not_called()
    assert 'topup_gateway' not in lido.__dict__


# ─── Delegate-map TTL cache ───────────────────────────────────────────────────
# `_guardian_contract.call_count` is a faithful proxy for RPC load: it is invoked exactly once per
# guardian per *rebuild*, so N guardians → +N per resolution and 0 on a cache hit.


def _patch_clock(*values):
    return mock.patch('blockchain.web3_extentions.lido_contracts.time.monotonic', side_effect=list(values))


@pytest.mark.unit
def test_delegates_cache_hit_within_ttl():
    lido = _make_lido_contracts([_GUARDIAN_1, _GUARDIAN_2], {_GUARDIAN_1: _DELEGATE_1, _GUARDIAN_2: _DELEGATE_2})
    with mock.patch.object(variables, 'GUARDIAN_DELEGATES_CACHE_TTL', 60), _patch_clock(1000.0, 1030.0):
        first = lido.get_guardian_delegates()
        second = lido.get_guardian_delegates()

    assert first == {_DELEGATE_1: _GUARDIAN_1, _DELEGATE_2: _GUARDIAN_2}
    assert second is first  # same cached object returned, no rebuild
    assert lido._guardian_contract.call_count == 2  # resolved once (2 guardians)


@pytest.mark.unit
def test_delegates_cache_expires_after_ttl():
    lido = _make_lido_contracts([_GUARDIAN_1, _GUARDIAN_2], {_GUARDIAN_1: _DELEGATE_1, _GUARDIAN_2: _DELEGATE_2})
    # Second call is 80s after the first with a 60s TTL → cache expired → rebuild.
    with mock.patch.object(variables, 'GUARDIAN_DELEGATES_CACHE_TTL', 60), _patch_clock(1000.0, 1080.0):
        lido.get_guardian_delegates()
        lido.get_guardian_delegates()

    assert lido._guardian_contract.call_count == 4  # two rebuilds × 2 guardians


@pytest.mark.unit
def test_delegates_cache_disabled_when_ttl_zero():
    lido = _make_lido_contracts([_GUARDIAN_1], {_GUARDIAN_1: _DELEGATE_1})
    with mock.patch.object(variables, 'GUARDIAN_DELEGATES_CACHE_TTL', 0), _patch_clock(1000.0, 1000.0):
        lido.get_guardian_delegates()
        lido.get_guardian_delegates()

    assert lido._guardian_contract.call_count == 2  # rebuilt on every call


@pytest.mark.unit
def test_delegates_explicit_block_bypasses_cache():
    lido = _make_lido_contracts([_GUARDIAN_1], {_GUARDIAN_1: _DELEGATE_1})
    # A non-'latest' read must never be served from (or populate) the cache — clock is never consulted.
    with mock.patch.object(variables, 'GUARDIAN_DELEGATES_CACHE_TTL', 60), _patch_clock():
        lido.get_guardian_delegates(block_identifier=123)
        lido.get_guardian_delegates(block_identifier=123)

    assert lido._guardian_contract.call_count == 2
    assert lido._delegates_cache is None


@pytest.mark.unit
def test_staking_module_returns_none_for_unknown_module():
    lido = LidoContracts.__new__(LidoContracts)
    lido._staking_module_cache = {1: Mock()}

    assert lido.staking_module(6) is None


@pytest.mark.unit
def test_staking_module_returns_cached_contract():
    lido = LidoContracts.__new__(LidoContracts)
    contract = Mock()
    lido._staking_module_cache = {1: contract}

    assert lido.staking_module(1) is contract


def _lido_with_dsm(bound: str, listed: str) -> LidoContracts:
    obj = LidoContracts.__new__(LidoContracts)
    obj.deposit_security_module = Mock(address=bound)
    obj.lido_locator = Mock()
    obj.lido_locator.deposit_security_module = Mock(return_value=listed)
    return obj


@pytest.mark.unit
def test_ensure_dsm_unchanged_passes_while_locator_lists_the_bound_dsm():
    _lido_with_dsm(_GUARDIAN_1, _GUARDIAN_1).ensure_dsm_unchanged()


@pytest.mark.unit
def test_ensure_dsm_unchanged_raises_when_locator_moved_to_a_new_dsm():
    with pytest.raises(ContractAddressChangedError, match=f'{_GUARDIAN_1} -> {_GUARDIAN_2}'):
        _lido_with_dsm(_GUARDIAN_1, _GUARDIAN_2).ensure_dsm_unchanged()
