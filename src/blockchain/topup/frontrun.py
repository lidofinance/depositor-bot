"""The depositor bot's own front-run check (LIP-44).

An optimistic top-up is safe only if Lido's seed deposit was the first deposit with a valid signature
for the key: that deposit fixed the withdrawal credentials. Guardians check this in every block, but
all of them run the same daemon, so LIP-44 asks the bot for a separate implementation.

The daemon reads deposit-contract logs. This check reads the beacon state instead, so a bug in one
data path does not hide a front-run in the other:

- the key has a registry entry: the CL created it from the first valid deposit, so its withdrawal
  credentials are the answer;
- otherwise the seed deposit still waits in `pending_deposits`: the first entry there with a valid
  signature will create the validator (`apply_pending_deposit`), so its credentials are the answer.
  Invalid-signature entries are skipped by the CL and therefore here too.

LIP-44 also asks to verify Lido's own seed deposit: a top-up carries no valid signature, so with an invalid
seed the CL drops the seed and every top-up to the key, and a later valid deposit with foreign credentials
would collect them. The seed signature is the one the module stores for the key (Keys API
`depositSignature`), checked against the module's credentials and 32 ETH.
"""

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import replace
from enum import StrEnum
from functools import cached_property

from eth_consensus_specs.fulu import mainnet as spec
from eth_consensus_specs.utils import bls
from eth_consensus_specs.utils.ssz.bytes import Bytes32

from blockchain.topup.key_state import KeyState
from metrics.metrics import TOPUP_FRONT_RUN_DETECTED

logger = logging.getLogger(__name__)

SEED_DEPOSIT_GWEI = 32 * 10**9


class FrontRunVerdict(StrEnum):
    OK = 'ok'  # first valid deposit carries the module's credentials
    FRONT_RUN = 'front_run'  # first valid deposit carries foreign credentials
    UNCONFIRMED = 'unconfirmed'  # no valid deposit seen on the CL yet
    INVALID_SEED_SIGNATURE = 'invalid_seed_signature'  # Lido's seed deposit fails BLS: the CL drops it and the top-ups


_FAILED = (FrontRunVerdict.FRONT_RUN, FrontRunVerdict.INVALID_SEED_SIGNATURE)


class FrontRunChecker:
    def __init__(self, genesis_fork_version: Callable[[], bytes]):
        # Read lazily: the domain is needed only for keys with no registry entry yet.
        self._genesis_fork_version = genesis_fork_version
        # Keys whose registry entry carries the module's credentials: the entry is final, the verdict too.
        # A verdict from `pending_deposits` is not cached — the head state it came from can still be reorged.
        self._confirmed: set[tuple[bytes, bytes]] = set()
        # Seed signature validity is a pure function of its inputs.
        self._seed_valid: dict[tuple[bytes, bytes, bytes], bool] = {}

    @cached_property
    def _deposit_domain(self) -> spec.Domain:
        # Deposits are verified in the genesis-fork domain on every network (`compute_domain(DOMAIN_DEPOSIT)`),
        # but the spec package defaults to mainnet's version, so pass the network's own.
        return spec.compute_domain(spec.DOMAIN_DEPOSIT, fork_version=spec.Version(self._genesis_fork_version()))

    def check(self, key: KeyState, withdrawal_credentials: bytes) -> FrontRunVerdict:
        if (key.pubkey, withdrawal_credentials) in self._confirmed:
            return FrontRunVerdict.OK

        verdict = self._evaluate(key, withdrawal_credentials)
        if verdict is FrontRunVerdict.OK and key.in_registry:
            self._confirmed.add((key.pubkey, withdrawal_credentials))
        return verdict

    def check_module(
        self,
        module_id: int,
        withdrawal_credentials: bytes,
        keys: Iterable[KeyState],
        seed_signatures: Mapping[bytes, bytes],
    ) -> dict[bytes, FrontRunVerdict] | None:
        """Verdict per key, or None when any deposited key of the module fails the check — the module then gets no top-up.

        `seed_signatures` holds the module-stored seed signature of every deposited key without a registry entry,
        also the ones the CL does not show yet: a seed with an invalid signature may already be dropped. Keys with
        a registry entry skip the seed check, since the entry and its credentials already decide where a top-up goes.
        """
        states = {key.pubkey: key for key in keys}
        verdicts = {pubkey: self.check(key, withdrawal_credentials) for pubkey, key in states.items()}
        for pubkey, signature in seed_signatures.items():
            state = states.get(pubkey)
            if (state is None or not state.in_registry) and not self._is_valid_seed(pubkey, withdrawal_credentials, signature):
                verdicts[pubkey] = FrontRunVerdict.INVALID_SEED_SIGNATURE

        failed = {pubkey: verdict for pubkey, verdict in verdicts.items() if verdict in _FAILED}
        TOPUP_FRONT_RUN_DETECTED.labels(module_id).set(int(bool(failed)))
        if failed:
            logger.error(
                {
                    'msg': 'Front-run check failed. Module top-ups stopped.',
                    'module_id': module_id,
                    'keys': [{'pubkey': '0x' + p.hex(), 'reason': v} for p, v in failed.items()],
                }
            )
            return None
        return verdicts

    def _is_valid_seed(self, pubkey: bytes, withdrawal_credentials: bytes, signature: bytes) -> bool:
        cache_key = (pubkey, withdrawal_credentials, signature)
        if cache_key not in self._seed_valid:
            self._seed_valid[cache_key] = self._is_valid_signature(pubkey, withdrawal_credentials, SEED_DEPOSIT_GWEI, signature)
        return self._seed_valid[cache_key]

    def _evaluate(self, key: KeyState, withdrawal_credentials: bytes) -> FrontRunVerdict:
        if key.withdrawal_credentials is not None:
            return FrontRunVerdict.OK if key.withdrawal_credentials == withdrawal_credentials else FrontRunVerdict.FRONT_RUN

        first = self._first_valid_deposit(key)
        if first is None:
            return FrontRunVerdict.UNCONFIRMED
        return (
            FrontRunVerdict.OK
            if key.pending_deposits[first].withdrawal_credentials == withdrawal_credentials
            else FrontRunVerdict.FRONT_RUN
        )

    def creditable(self, key: KeyState) -> KeyState:
        """The key with only the pending deposits the CL will credit to it.

        Without a registry entry the CL drops a deposit with an invalid signature (`apply_pending_deposit`); the first
        valid one creates the entry, and every deposit after it counts whatever its signature.
        """
        if key.in_registry:
            return key
        first = self._first_valid_deposit(key)
        return replace(key, pending_deposits=() if first is None else key.pending_deposits[first:])

    def _first_valid_deposit(self, key: KeyState) -> int | None:
        for i, deposit in enumerate(key.pending_deposits):
            if self._is_valid_signature(key.pubkey, deposit.withdrawal_credentials, deposit.amount, deposit.signature):
                return i
        return None

    def _is_valid_signature(self, pubkey: bytes, withdrawal_credentials: bytes, amount: int, signature: bytes) -> bool:
        message = spec.DepositMessage(
            pubkey=spec.BLSPubkey(pubkey),
            withdrawal_credentials=Bytes32(withdrawal_credentials),
            amount=spec.Gwei(amount),
        )
        signing_root = spec.compute_signing_root(message, self._deposit_domain)
        try:
            return bool(bls.Verify(pubkey, signing_root, signature))
        except Exception:  # malformed key or signature: the CL treats it as invalid too
            return False
