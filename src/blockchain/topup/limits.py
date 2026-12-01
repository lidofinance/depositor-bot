"""Per-key top-up limits for `DSM.topUpBufferedEther` (LIP-44).

The module caps every limit on-chain at `2,016 ETH - keyAllocatedBalance`, rounded down to the 2 ETH
step. It does not see the consensus layer, so the bot lowers the limit to what the key can still take
there. A limit only ever lowers the amount, so rounding down is always safe.
"""

from blockchain.topup.key_state import KeyState

GWEI = 10**9
ETH = 10**18

MAX_EFFECTIVE_BALANCE_ELECTRA_GWEI = 2048 * GWEI
# Module constant TOP_UP_STEP: an amount below it is never allocated.
TOP_UP_STEP_WEI = 2 * ETH
# Module hard cap of top-ups for one key, above its 32 ETH seed.
MODULE_KEY_TOP_UP_CAP_WEI = (2048 - 32) * ETH


def floor_to_step(amount_wei: int) -> int:
    return max(amount_wei, 0) // TOP_UP_STEP_WEI * TOP_UP_STEP_WEI


def cl_limit_wei(key: KeyState) -> int:
    """What the key can take before it reaches 2,048 ETH on the CL, counting what is already on its way."""
    return _cl_limit_wei(key, key.pending_deposits_gwei)


def finalized_cl_limit_wei(key: KeyState) -> int:
    """`cl_limit_wei` counting only pending deposits a reorg cannot drop."""
    return _cl_limit_wei(key, key.finalized_pending_deposits_gwei)


def _cl_limit_wei(key: KeyState, pending_gwei: int) -> int:
    expected_gwei = key.balance + pending_gwei + key.incoming_consolidations
    return floor_to_step((MAX_EFFECTIVE_BALANCE_ELECTRA_GWEI - expected_gwei) * GWEI)


def module_limit_wei(key_allocated_balance_wei: int) -> int:
    """What the module still lets the key receive (mirrors `capTopUpLimitsByKeyBalance`)."""
    return floor_to_step(MODULE_KEY_TOP_UP_CAP_WEI - key_allocated_balance_wei)
