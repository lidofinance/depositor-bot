"""Seed deposit signatures as the module stores them (LIP-44).

The module sent this signature with the seed deposit, so it is what the CL verified. The Keys API copy is
what the guardians check, so the bot reads the module's own: the check stays independent of that data path.
A deposited key cannot be removed or changed, so each key is read once per process. Until finality a reorg can drop
the seed and let the operator put another key at that index, so a cached record that differs from the Keys API is
read again before the module is stopped.
"""

import logging
from collections.abc import Iterable

from blockchain.contracts.base_module import BaseModuleContract
from blockchain.topup.key_state import KeyState
from providers.keys_api import LidoKey

logger = logging.getLogger(__name__)

PUBKEY_LENGTH = 48
SIGNATURE_LENGTH = 96


def without_registry_entry(keys: Iterable[LidoKey], key_states: dict[bytes, KeyState]) -> list[LidoKey]:
    """Deposited keys whose seed signature still matters: a key with a registry entry already has its credentials."""
    result = []
    for k in keys:
        state = key_states.get(bytes.fromhex(k.key[2:]))
        if state is None or not state.in_registry:
            result.append(k)
    return result


class SeedSignatures:
    def __init__(self) -> None:
        # (module address, operator id, key index) -> (stored pubkey, stored signature)
        self._stored: dict[tuple[str, int, int], tuple[bytes, bytes]] = {}

    def read(self, module: BaseModuleContract, module_id: int, keys: list[LidoKey]) -> dict[bytes, bytes] | None:
        """Stored signature by pubkey, or None when the module stores a different pubkey than the Keys API reports."""
        loaded = self._load_missing(module, keys)
        stale = [k for k in keys if (module.address, k.operatorIndex, k.index) not in loaded and not self._matches(module, k)]
        if stale:
            for k in stale:
                del self._stored[(module.address, k.operatorIndex, k.index)]
            self._load_missing(module, stale)

        signatures: dict[bytes, bytes] = {}
        mismatched: list[LidoKey] = []
        for k in keys:
            stored_pubkey, signature = self._stored[(module.address, k.operatorIndex, k.index)]
            pubkey = bytes.fromhex(k.key[2:])
            if stored_pubkey != pubkey:
                mismatched.append(k)
                continue
            signatures[pubkey] = signature

        if mismatched:
            logger.error(
                {
                    'msg': 'Keys API pubkey differs from the module storage. Module top-ups stopped.',
                    'module_id': module_id,
                    'keys': [{'operator_id': k.operatorIndex, 'index': k.index, 'keys_api_pubkey': k.key} for k in mismatched],
                }
            )
            return None
        return signatures

    def _matches(self, module: BaseModuleContract, k: LidoKey) -> bool:
        return self._stored[(module.address, k.operatorIndex, k.index)][0] == bytes.fromhex(k.key[2:])

    def _load_missing(self, module: BaseModuleContract, keys: list[LidoKey]) -> set[tuple[str, int, int]]:
        """Read keys not in the cache; return their cache keys."""
        loaded: set[tuple[str, int, int]] = set()
        by_operator: dict[int, list[int]] = {}
        for k in keys:
            if (module.address, k.operatorIndex, k.index) not in self._stored:
                by_operator.setdefault(k.operatorIndex, []).append(k.index)

        # One read per operator over the range of its missing keys: they are recent seeds, so close together.
        for operator_id, indices in by_operator.items():
            start = min(indices)
            count = max(indices) - start + 1
            pubkeys, signatures = module.get_signing_keys_with_signatures(operator_id, start, count)
            for index in indices:
                i = index - start
                self._stored[(module.address, operator_id, index)] = (
                    pubkeys[i * PUBKEY_LENGTH : (i + 1) * PUBKEY_LENGTH],
                    signatures[i * SIGNATURE_LENGTH : (i + 1) * SIGNATURE_LENGTH],
                )
                loaded.add((module.address, operator_id, index))
        return loaded
