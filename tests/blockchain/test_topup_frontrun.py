"""Front-run check on real BLS deposit signatures (LIP-44)."""

from unittest.mock import Mock

import pytest
from eth_consensus_specs.fulu import mainnet as spec
from eth_consensus_specs.utils import bls
from eth_consensus_specs.utils.ssz.bytes import Bytes32

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH
from blockchain.topup.frontrun import FrontRunChecker, FrontRunVerdict
from blockchain.topup.key_state import KeyState, PendingDeposit
from metrics.metrics import TOPUP_FRONT_RUN_DETECTED

HOODI_GENESIS_FORK_VERSION = bytes.fromhex('10000910')
LIDO_WC = b'\x02' + b'\x00' * 11 + b'\xaa' * 20
ATTACKER_WC = b'\x02' + b'\x00' * 11 + b'\xbb' * 20
SECRET_KEY = 42
PUBKEY = bls.SkToPk(SECRET_KEY)
SEED_GWEI = 32 * 10**9


def _sign(withdrawal_credentials: bytes, amount: int, fork_version: bytes = HOODI_GENESIS_FORK_VERSION) -> bytes:
    domain = spec.compute_domain(spec.DOMAIN_DEPOSIT, fork_version=spec.Version(fork_version))
    message = spec.DepositMessage(
        pubkey=spec.BLSPubkey(PUBKEY), withdrawal_credentials=Bytes32(withdrawal_credentials), amount=spec.Gwei(amount)
    )
    return bls.Sign(SECRET_KEY, spec.compute_signing_root(message, domain))


def _deposit(withdrawal_credentials: bytes, signature: bytes | None = None) -> PendingDeposit:
    return PendingDeposit(
        withdrawal_credentials, SEED_GWEI, signature if signature is not None else _sign(withdrawal_credentials, SEED_GWEI)
    )


def _pending_key(*deposits: PendingDeposit) -> KeyState:
    return KeyState(PUBKEY, None, 0, None, False, FAR_FUTURE_EPOCH, tuple(deposits), 0)


def _registry_key(withdrawal_credentials: bytes) -> KeyState:
    return KeyState(PUBKEY, 7, SEED_GWEI, withdrawal_credentials, False, FAR_FUTURE_EPOCH, (), 0)


@pytest.fixture
def checker() -> FrontRunChecker:
    return FrontRunChecker(lambda: HOODI_GENESIS_FORK_VERSION)


@pytest.mark.unit
@pytest.mark.parametrize(('wc', 'expected'), [(LIDO_WC, FrontRunVerdict.OK), (ATTACKER_WC, FrontRunVerdict.FRONT_RUN)])
def test_registry_entry_decides(checker, wc, expected):
    assert checker.check(_registry_key(wc), LIDO_WC) is expected


@pytest.mark.unit
def test_first_valid_pending_deposit_is_lidos(checker):
    assert checker.check(_pending_key(_deposit(LIDO_WC), _deposit(ATTACKER_WC)), LIDO_WC) is FrontRunVerdict.OK


@pytest.mark.unit
def test_first_valid_pending_deposit_is_foreign(checker):
    assert checker.check(_pending_key(_deposit(ATTACKER_WC), _deposit(LIDO_WC)), LIDO_WC) is FrontRunVerdict.FRONT_RUN


@pytest.mark.unit
def test_invalid_signature_ahead_is_ignored_like_the_cl_does(checker):
    """A foreign deposit with a bad signature never creates the validator, so it is not a front-run."""
    forged = _deposit(ATTACKER_WC, signature=b'\x00' * 96)
    assert checker.check(_pending_key(forged, _deposit(LIDO_WC)), LIDO_WC) is FrontRunVerdict.OK


@pytest.mark.unit
def test_signature_for_another_network_is_invalid(checker):
    """The domain uses the network's genesis fork version, not the spec package's mainnet default."""
    mainnet_signed = _deposit(ATTACKER_WC, signature=_sign(ATTACKER_WC, SEED_GWEI, fork_version=b'\x00' * 4))
    assert checker.check(_pending_key(mainnet_signed, _deposit(LIDO_WC)), LIDO_WC) is FrontRunVerdict.OK


@pytest.mark.unit
def test_no_valid_deposit_is_unconfirmed(checker):
    assert checker.check(_pending_key(_deposit(LIDO_WC, signature=b'\x00' * 96)), LIDO_WC) is FrontRunVerdict.UNCONFIRMED


@pytest.mark.unit
def test_confirmed_key_is_not_verified_again():
    genesis_fork_version = Mock(return_value=HOODI_GENESIS_FORK_VERSION)
    checker = FrontRunChecker(genesis_fork_version)
    key = _pending_key(_deposit(LIDO_WC))
    checker.check(key, LIDO_WC)
    checker._is_valid_signature = Mock()

    assert checker.check(key, LIDO_WC) is FrontRunVerdict.OK
    checker._is_valid_signature.assert_not_called()
    genesis_fork_version.assert_called_once()


@pytest.mark.unit
def test_check_module_stops_the_module_on_any_front_run(checker):
    front_run = _registry_key(ATTACKER_WC)
    assert checker.check_module(11, LIDO_WC, [front_run]) is None
    assert TOPUP_FRONT_RUN_DETECTED.labels(11)._value.get() == 1

    verdicts = checker.check_module(11, LIDO_WC, [_registry_key(LIDO_WC)])
    assert verdicts == {PUBKEY: FrontRunVerdict.OK}
    assert TOPUP_FRONT_RUN_DETECTED.labels(11)._value.get() == 0
