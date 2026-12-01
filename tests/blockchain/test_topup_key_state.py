from types import SimpleNamespace

import pytest

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH
from blockchain.beacon_state.state import BeaconStateData
from blockchain.topup.key_state import extract_key_states

WC = b'\x02' + b'\x00' * 11 + b'\xaa' * 20
PK_ACTIVE = b'\x01' * 48
PK_PENDING = b'\x02' * 48
PK_UNSEEN = b'\x03' * 48
PK_OTHER = b'\x04' * 48


def _validator(pubkey: bytes, effective_balance: int, slashed: bool = False, exit_epoch: int = FAR_FUTURE_EPOCH):
    return SimpleNamespace(
        pubkey=pubkey,
        withdrawal_credentials=WC,
        effective_balance=effective_balance,
        slashed=slashed,
        exit_epoch=exit_epoch,
    )


def _pending(pubkey: bytes, amount: int, signature: bytes = b'\x00' * 96, slot: int = 0):
    return SimpleNamespace(pubkey=pubkey, withdrawal_credentials=WC, amount=amount, signature=signature, slot=slot)


FINALIZED = SimpleNamespace(epoch=1)  # finalized slot 32


def _raw(state) -> BeaconStateData:
    return BeaconStateData(
        slot=0,
        timestamp=0,
        parent_beacon_block_root=b'',
        state_root=b'',
        header=(0, 0, b'', b'', b''),
        pubkey_to_index={},
        pending_deposits={},
        consolidation_targets=set(),
        all_pubkey_to_index={bytes(v.pubkey): i for i, v in enumerate(state.validators)},
        raw_state=state,
    )


@pytest.mark.unit
def test_extract_key_states():
    state = SimpleNamespace(
        validators=[
            _validator(PK_ACTIVE, 40 * 10**9),
            _validator(PK_OTHER, 32 * 10**9),  # consolidation source, not ours
        ],
        balances=[41 * 10**9, 31 * 10**9],
        pending_deposits=[
            _pending(PK_PENDING, 32 * 10**9, b'\x01' * 96),
            _pending(PK_ACTIVE, 2 * 10**9),
            _pending(PK_PENDING, 4 * 10**9, b'\x02' * 96, slot=33),
        ],
        pending_consolidations=[SimpleNamespace(source_index=1, target_index=0)],
        finalized_checkpoint=FINALIZED,
    )

    result = extract_key_states(_raw(state), {PK_ACTIVE, PK_PENDING, PK_UNSEEN})

    # the CL has not seen PK_UNSEEN at all: nothing about it can be checked
    assert set(result) == {PK_ACTIVE, PK_PENDING}

    active = result[PK_ACTIVE]
    assert active.validator_index == 0
    assert active.balance == 41 * 10**9  # actual balance, not effective
    assert active.withdrawal_credentials == WC
    assert active.pending_deposits_gwei == 2 * 10**9
    # min(balance, effective_balance) of the source moves onto the target
    assert active.incoming_consolidations == 31 * 10**9

    pending = result[PK_PENDING]
    assert not pending.in_registry
    assert pending.balance == 0
    assert pending.withdrawal_credentials is None
    # queue order is kept: the front-run check needs the first valid deposit
    assert [d.signature for d in pending.pending_deposits] == [b'\x01' * 96, b'\x02' * 96]
    assert pending.pending_deposits_gwei == 36 * 10**9
    # the deposit after the finalized slot can still be reorged out
    assert [d.finalized for d in pending.pending_deposits] == [True, False]
    assert pending.finalized_pending_deposits_gwei == 32 * 10**9


@pytest.mark.unit
def test_slashed_consolidation_source_moves_nothing():
    """The CL drops a pending consolidation whose source is slashed (`process_pending_consolidations`)."""
    state = SimpleNamespace(
        validators=[_validator(PK_ACTIVE, 32 * 10**9), _validator(PK_OTHER, 2048 * 10**9, slashed=True)],
        balances=[32 * 10**9, 2048 * 10**9],
        pending_deposits=[],
        pending_consolidations=[SimpleNamespace(source_index=1, target_index=0)],
        finalized_checkpoint=FINALIZED,
    )
    assert extract_key_states(_raw(state), {PK_ACTIVE})[PK_ACTIVE].incoming_consolidations == 0
