"""Front-run check on real BLS deposit signatures (LIP-44)."""

from unittest.mock import Mock

import pytest
from eth_consensus_specs.fulu import mainnet as spec
from eth_consensus_specs.utils import bls
from eth_consensus_specs.utils.ssz.bytes import Bytes32

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH
from blockchain.topup.frontrun import FrontRunChecker, FrontRunVerdict
from blockchain.topup.key_state import KeyState, PendingDeposit
from blockchain.topup.limits import ETH, cl_limit_wei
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
def test_registry_verdict_is_cached():
    checker = FrontRunChecker(lambda: HOODI_GENESIS_FORK_VERSION)
    key = _registry_key(LIDO_WC)
    checker.check(key, LIDO_WC)
    checker._evaluate = Mock()

    assert checker.check(key, LIDO_WC) is FrontRunVerdict.OK
    checker._evaluate.assert_not_called()


@pytest.mark.unit
def test_pending_verdict_is_not_cached(checker):
    """The head state can be reorged: the foreign deposit may come first on the new branch."""
    assert checker.check(_pending_key(_deposit(LIDO_WC)), LIDO_WC) is FrontRunVerdict.OK
    reorged = _pending_key(_deposit(ATTACKER_WC), _deposit(LIDO_WC))
    assert checker.check(reorged, LIDO_WC) is FrontRunVerdict.FRONT_RUN


# CSM 0x02 seed deposit on Hoodi, block 4094756: the deposit contract's DepositEvent.
HOODI_SEED_PUBKEY = bytes.fromhex('8a6452ab848b727196d10c4645ec3bb839d3ade56c67189bcdb80b6113797724155666276b9acbbcfe85c92c14dfeda6')
HOODI_CSM_WC = bytes.fromhex('0200000000000000000000004473dcddbf77679a643bdb654dbd86d67f8d32f2')
HOODI_SEED_SIGNATURE = bytes.fromhex(
    '8b3997cb581fcdd58d3e28965d4a6b7dee311e8ef3a5a578fdcef4015fd40b0f95b2e828e825679bce3c5cd052e3537e'
    '0108243a094a170532037594666c170f7c1c40d3197d955aa3f544a5700e5b5ae7eae5ff15ff02b4407399ebbe381e51'
)


@pytest.mark.unit
@pytest.mark.parametrize(('fork_version', 'expected'), [(HOODI_GENESIS_FORK_VERSION, True), (b'\x00' * 4, False)])
def test_real_hoodi_seed_deposit_signature(fork_version, expected):
    """Known answer from the chain, not from this module's own signing code."""
    checker = FrontRunChecker(lambda: fork_version)
    assert checker._is_valid_signature(HOODI_SEED_PUBKEY, HOODI_CSM_WC, SEED_GWEI, HOODI_SEED_SIGNATURE) is expected


@pytest.mark.unit
def test_check_module_stops_the_module_on_any_front_run(checker):
    front_run = _registry_key(ATTACKER_WC)
    assert checker.check_module(11, LIDO_WC, [front_run], {}) is None
    assert TOPUP_FRONT_RUN_DETECTED.labels(11)._value.get() == 1

    verdicts = checker.check_module(11, LIDO_WC, [_registry_key(LIDO_WC)], {})
    assert verdicts == {PUBKEY: FrontRunVerdict.OK}
    assert TOPUP_FRONT_RUN_DETECTED.labels(11)._value.get() == 0


@pytest.mark.unit
def test_invalid_seed_signature_of_a_pending_key_stops_the_module(checker):
    """LIP-44: with an invalid seed the CL drops the seed and every top-up to the key."""
    pending = _pending_key(_deposit(LIDO_WC, signature=b'\x00' * 96))
    assert checker.check_module(12, LIDO_WC, [pending], {PUBKEY: b'\x00' * 96}) is None
    assert TOPUP_FRONT_RUN_DETECTED.labels(12)._value.get() == 1


@pytest.mark.unit
def test_invalid_seed_signature_of_a_key_the_cl_no_longer_shows_stops_the_module(checker):
    """The CL already dropped the seed: the key has no registry entry and no pending deposit."""
    assert checker.check_module(13, LIDO_WC, [], {PUBKEY: _sign(ATTACKER_WC, SEED_GWEI)}) is None


@pytest.mark.unit
def test_valid_seed_signature_passes(checker):
    pending = _pending_key(_deposit(LIDO_WC))
    verdicts = checker.check_module(14, LIDO_WC, [pending], {PUBKEY: _sign(LIDO_WC, SEED_GWEI)})
    assert verdicts == {PUBKEY: FrontRunVerdict.OK}


@pytest.mark.unit
def test_seed_signature_of_a_registry_key_is_not_checked(checker):
    """The registry entry already fixes the credentials a top-up goes to."""
    verdicts = checker.check_module(15, LIDO_WC, [_registry_key(LIDO_WC)], {PUBKEY: b'\x00' * 96})
    assert verdicts == {PUBKEY: FrontRunVerdict.OK}


@pytest.mark.unit
def test_seed_signature_is_verified_once():
    checker = FrontRunChecker(lambda: HOODI_GENESIS_FORK_VERSION)
    seeds = {PUBKEY: _sign(LIDO_WC, SEED_GWEI)}
    checker.check_module(16, LIDO_WC, [], seeds)
    checker._is_valid_signature = Mock()

    checker.check_module(16, LIDO_WC, [], seeds)
    checker._is_valid_signature.assert_not_called()


@pytest.mark.unit
def test_invalid_deposit_before_the_seed_does_not_lower_the_limit(checker):
    """The CL drops it (`apply_pending_deposit`), so CSM would take the lowered limit as complete and dequeue the key."""
    invalid = PendingDeposit(ATTACKER_WC, SEED_GWEI, b'\x00' * 96)
    top_up = PendingDeposit(LIDO_WC, 1952 * 10**9, b'\x00' * 96)
    key = _pending_key(invalid, _deposit(LIDO_WC), top_up)

    credited = checker.creditable(key)

    assert credited.pending_deposits == (_deposit(LIDO_WC), top_up)
    assert cl_limit_wei(key) == 32 * ETH
    assert cl_limit_wei(credited) == 64 * ETH


@pytest.mark.unit
def test_creditable_keeps_every_deposit_of_a_registry_key(checker):
    key = KeyState(PUBKEY, 7, SEED_GWEI, LIDO_WC, False, FAR_FUTURE_EPOCH, (PendingDeposit(LIDO_WC, SEED_GWEI, b''),), 0)
    assert checker.creditable(key) is key


@pytest.mark.unit
def test_creditable_without_a_valid_deposit_is_empty(checker):
    key = _pending_key(PendingDeposit(LIDO_WC, SEED_GWEI, b'\x00' * 96))
    assert checker.creditable(key).pending_deposits == ()
