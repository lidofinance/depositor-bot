"""Consensus-layer view of one key for optimistic top-ups (LIP-44).

An optimistic top-up goes to a key that may not be in the validator registry yet: its seed deposit can
still wait in `pending_deposits`. So a key is described by its registry entry when it has one, and by
its pending deposits in queue order either way — the front-run check needs that order.
"""

from dataclasses import dataclass

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH, SLOTS_PER_EPOCH
from blockchain.beacon_state.state import BeaconStateData


@dataclass(frozen=True)
class PendingDeposit:
    withdrawal_credentials: bytes
    amount: int  # gwei
    signature: bytes
    # Its slot is finalized in the state. The CL credits only such deposits, so a reorg can drop any other.
    finalized: bool = True


@dataclass(frozen=True)
class KeyState:
    pubkey: bytes
    validator_index: int | None  # None: no registry entry yet, the seed deposit is still pending
    balance: int  # gwei, 0 without a registry entry
    withdrawal_credentials: bytes | None  # registry entry's credentials
    slashed: bool
    exit_epoch: int
    pending_deposits: tuple[PendingDeposit, ...]  # in queue order
    incoming_consolidations: int  # gwei the pending consolidations will move onto this key

    @property
    def in_registry(self) -> bool:
        return self.validator_index is not None

    @property
    def is_exiting(self) -> bool:
        return self.exit_epoch != FAR_FUTURE_EPOCH

    @property
    def pending_deposits_gwei(self) -> int:
        return sum(d.amount for d in self.pending_deposits)

    @property
    def finalized_pending_deposits_gwei(self) -> int:
        return sum(d.amount for d in self.pending_deposits if d.finalized)


def extract_key_states(raw: BeaconStateData, pubkeys: set[bytes]) -> dict[bytes, KeyState]:
    """Per-key slice of a state read by `load_raw_beacon_state`.

    A key with neither a registry entry nor a pending deposit is left out: the CL has not seen its
    seed deposit yet, so nothing about it can be checked.
    """
    state = raw.raw_state
    finalized_slot = int(state.finalized_checkpoint.epoch) * SLOTS_PER_EPOCH

    pending: dict[bytes, list[PendingDeposit]] = {}
    for pd in state.pending_deposits:
        pubkey = bytes(pd.pubkey)
        if pubkey in pubkeys:
            pending.setdefault(pubkey, []).append(
                PendingDeposit(
                    withdrawal_credentials=bytes(pd.withdrawal_credentials),
                    amount=int(pd.amount),
                    signature=bytes(pd.signature),
                    finalized=int(pd.slot) <= finalized_slot,
                )
            )

    index_by_pubkey = {pubkey: raw.all_pubkey_to_index[pubkey] for pubkey in pubkeys if pubkey in raw.all_pubkey_to_index}
    incoming = _incoming_consolidations(state, set(index_by_pubkey.values()))

    result: dict[bytes, KeyState] = {}
    for pubkey in pubkeys:
        index = index_by_pubkey.get(pubkey)
        deposits = tuple(pending.get(pubkey, ()))
        if index is None:
            if not deposits:
                continue
            result[pubkey] = KeyState(
                pubkey=pubkey,
                validator_index=None,
                balance=0,
                withdrawal_credentials=None,
                slashed=False,
                exit_epoch=FAR_FUTURE_EPOCH,
                pending_deposits=deposits,
                incoming_consolidations=0,
            )
            continue

        validator = state.validators[index]
        result[pubkey] = KeyState(
            pubkey=pubkey,
            validator_index=index,
            balance=int(state.balances[index]),
            withdrawal_credentials=bytes(validator.withdrawal_credentials),
            slashed=bool(validator.slashed),
            exit_epoch=int(validator.exit_epoch),
            pending_deposits=deposits,
            incoming_consolidations=incoming.get(index, 0),
        )
    return result


def _incoming_consolidations(state, target_indices: set[int]) -> dict[int, int]:
    """Gwei each target receives from pending consolidations.

    The CL moves `min(balance, effective_balance)` of the source (`process_pending_consolidations`), and
    nothing from a slashed source.
    """
    result: dict[int, int] = {}
    for pc in state.pending_consolidations:
        target = int(pc.target_index)
        if target not in target_indices:
            continue
        source = int(pc.source_index)
        if state.validators[source].slashed:
            continue
        amount = min(int(state.balances[source]), int(state.validators[source].effective_balance))
        result[target] = result.get(target, 0) + amount
    return result
