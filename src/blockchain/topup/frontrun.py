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
"""

import logging
from collections.abc import Callable, Iterable
from enum import StrEnum
from functools import cached_property

from eth_consensus_specs.fulu import mainnet as spec
from eth_consensus_specs.utils import bls
from eth_consensus_specs.utils.ssz.bytes import Bytes32

from blockchain.topup.key_state import KeyState
from metrics.metrics import TOPUP_FRONT_RUN_DETECTED

logger = logging.getLogger(__name__)


class FrontRunVerdict(StrEnum):
    OK = 'ok'  # first valid deposit carries the module's credentials
    FRONT_RUN = 'front_run'  # first valid deposit carries foreign credentials
    UNCONFIRMED = 'unconfirmed'  # no valid deposit seen on the CL yet


class FrontRunChecker:
    def __init__(self, genesis_fork_version: Callable[[], bytes]):
        # Read lazily: the domain is needed only for keys with no registry entry yet.
        self._genesis_fork_version = genesis_fork_version
        # Keys whose registry entry carries the module's credentials: the entry is final, the verdict too.
        # A verdict from `pending_deposits` is not cached — the head state it came from can still be reorged.
        self._confirmed: set[tuple[bytes, bytes]] = set()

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

    def check_module(self, module_id: int, withdrawal_credentials: bytes, keys: Iterable[KeyState]) -> dict[bytes, FrontRunVerdict] | None:
        """Verdict per key, or None when any key of the module was front-run — the module then gets no top-up."""
        verdicts = {key.pubkey: self.check(key, withdrawal_credentials) for key in keys}
        front_run = [pubkey for pubkey, verdict in verdicts.items() if verdict is FrontRunVerdict.FRONT_RUN]
        TOPUP_FRONT_RUN_DETECTED.labels(module_id).set(int(bool(front_run)))
        if front_run:
            logger.error(
                {
                    'msg': 'Front-run detected: first valid deposit has foreign withdrawal credentials. Module top-ups stopped.',
                    'module_id': module_id,
                    'pubkeys': ['0x' + p.hex() for p in front_run],
                }
            )
            return None
        return verdicts

    def _evaluate(self, key: KeyState, withdrawal_credentials: bytes) -> FrontRunVerdict:
        if key.withdrawal_credentials is not None:
            return FrontRunVerdict.OK if key.withdrawal_credentials == withdrawal_credentials else FrontRunVerdict.FRONT_RUN

        for deposit in key.pending_deposits:
            if self._is_valid_signature(key.pubkey, deposit.withdrawal_credentials, deposit.amount, deposit.signature):
                return FrontRunVerdict.OK if deposit.withdrawal_credentials == withdrawal_credentials else FrontRunVerdict.FRONT_RUN
        return FrontRunVerdict.UNCONFIRMED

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
