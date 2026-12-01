from dataclasses import dataclass


@dataclass
class TopUpCandidate:
    validator_index: int
    key_index: int
    operator_id: int
    pubkey: bytes
    pending_balance: int  # gwei


@dataclass
class ValidatorWitness:
    proofs: list[bytes]
    pubkey: bytes
    effective_balance: int
    activation_eligibility_epoch: int
    activation_epoch: int
    exit_epoch: int
    withdrawable_epoch: int
    slashed: bool

    def tuple(self):
        return (
            self.proofs,
            self.pubkey,
            self.effective_balance,
            self.activation_eligibility_epoch,
            self.activation_epoch,
            self.exit_epoch,
            self.withdrawable_epoch,
            self.slashed,
        )


@dataclass
class TopUpProofData:
    """Ready for TopUpGateway.topUp() call."""

    child_block_timestamp: int
    slot: int
    proposer_index: int
    witnesses: list[ValidatorWitness]
    validator_indices: list[int]
    key_indices: list[int]
    operator_ids: list[int]
    pending_balances_gwei: list[int]


@dataclass
class TopUpKey:
    """One key of an optimistic top-up (LIP-44): no proof, just its coordinates and a limit."""

    key_index: int
    operator_id: int
    pubkey: bytes
    limit: int  # wei; 0 asks the module to drop the key from its top-up queue (CSM)


@dataclass
class TopUpRequest:
    """Ready for DSM.topUpBufferedEther() call."""

    keys: list[TopUpKey]

    @property
    def key_indices(self) -> list[int]:
        return [k.key_index for k in self.keys]

    @property
    def operator_ids(self) -> list[int]:
        return [k.operator_id for k in self.keys]

    @property
    def limits(self) -> list[int]:
        return [k.limit for k in self.keys]
