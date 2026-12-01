# Optimistic top-ups (LIP-44, DSM v6)

From DSM `version() == 6` a top-up goes through `DSM.topUpBufferedEther(moduleId, keyIndices, operatorIds,
topUpLimits)` instead of `TopUpGateway.topUp`. There are no CL proofs and no pubkeys in calldata: the module
reads each key from its storage and accepts only keys that already got a seed deposit. A key does not have to
be active — the top-up can follow the seed deposit after the block distance.

The switch is driven by the on-chain DSM version (`LidoContracts.optimistic_top_up_active()`), never a flag.
Below v6 the TopUpGateway path is unchanged. LidoLocator loses `topUpGateway()` in the same upgrade, so from
v6 the gateway is not loaded at all. Contracts are bound at startup, so the bot needs a restart after the vote
that switches the DSM — as for any DSM address change. Without it every cycle fails in the old top-up path (the
new StakingRouter has no `getMaxTopUpPerBlockGwei`); the executor swallows the error, so the healthcheck stays
green while nothing is deposited.

## What changes for the bot

| | TopUpGateway (DSM ≤ 5) | DSM v6 |
|---|---|---|
| permission | `TOP_UP_ROLE` on the gateway | `DSM.getTopUpDepositor()` |
| pause | gateway `isPaused()` | DSM `isDepositsPaused()`, shared with seed deposits |
| distance | gateway `isBlockDistancePassed()` | `DSM.isMinDepositDistancePassed(moduleId)`, DSM-wide, shared with seed deposits |
| per-call cap | `maxTopUpPerBlockGwei` | `maxDepositsPerBlock × 32 ETH` of the module |
| eligible key | active, proven | any deposited key whose seed deposit the CL has seen |
| amount | computed on-chain from the proof | explicit per-key limit from the bot |

`TopUpPath` keeps its states; `no_role` means neither the bot's key nor the delegation contract is the
top-up depositor. The delegation contract wraps `topUpBufferedEther` exactly as it wrapped `topUp`.

Every call — even one that moves no ETH — resets the DSM-wide distance, so it delays seed deposits to every
module. The strategies therefore never send an all-zero call, except to flush a full CSM top-up queue. Planning
reads the Keys API and the beacon state, so right before sending the bot reads the module's budget again and skips
the call if it shrank below the planned amount: the module would pay less, down to nothing, without reverting.
It also skips the call if the execution block that anchors the beacon state is no longer canonical: the limits count
that state's pending deposits, and CSM takes a limit lowered by a reorged-out top-up as complete and drops the key
from its queue. The calldata has no anchor, so a reorg between this check and inclusion is not covered by it; for
CSM, where that reorg would cost the key its queue position, the walk below covers it.

## Per-key limit

`src/blockchain/topup/limits.py`: `2,048 ETH − (balance + pending deposits + incoming pending consolidations)`
on the CL, rounded down to the module's 2 ETH step. The real balance is used, not the effective balance, so
rewards above the effective balance are not topped up past the cap. Both strategies also lower the limit to the
module's own headroom (`2,016 ETH − keyAllocatedBalance`), so the budget is not planned for amounts the module
caps away.

For a key without a registry entry only the pending deposits from the first one with a valid signature count, the same
deposit the front-run check reads: the CL drops an invalid deposit before it (`apply_pending_deposit`). Counting it
would lower the limit, and CSM takes a lowered limit as complete and drops the key from its queue.

Keys are skipped when slashed or exiting, in a pending ConsolidationBus request, or below one step of headroom.
CSM still sends such keys at the queue head with limit `0` so the module drops them (see the module docstring of
`optimistic_csm02_strategy.py` for the queue rules). The same goes for a CSM key whose operator reached its manual
target limit (`getNodeOperator`): the module caps it to zero anyway, the bot does the same so the budget goes to the
next keys. CMv2 needs no such step, since its operator allocation already leaves such operators out.

An incoming consolidation counts against the limit, except from a slashed source: the CL drops it then. A source
can still be slashed later, so CSM stops its walk at a key with incoming consolidation credit instead of taking it
out of the queue on that credit; anyone can consolidate a validator into a Lido key.

For the same reason CSM stops at a key that the call would take out of the queue (zero limit, or a limit the budget
covers) when counting only finalized pending deposits would give it a higher limit. The CL credits a deposit only once
its slot is finalized, and until then a reorg can drop it after the bot planned on it. A deposit the module already
tracks lowers the module's own cap as well, so a normal follow-up top-up is held only when rewards push the CL limit
below the module's; the key is then funded about two epochs later. A partial top-up keeps the key at the head, so it
is sent either way.

## Front-run check

LIP-44 requires the bot to check front-running itself, separately from the council daemon, before every call
(`src/blockchain/topup/frontrun.py`). The daemon reads deposit-contract logs; the bot reads the beacon state, so
one data path's bug does not hide a front-run in the other:

- a key with a registry entry: its withdrawal credentials must equal `getStakingModuleWithdrawalCredentials`;
- a key without one: the first entry in `pending_deposits` with a valid BLS signature decides, as in
  `apply_pending_deposit`. The domain uses the network's `GENESIS_FORK_VERSION` from the CL;
- a key without a registry entry also needs a valid seed signature over the module's credentials and 32 ETH. The
  bot reads the signature from the module storage (`getSigningKeysWithSignatures`, once per key): that is what the
  module sent with the seed, while the Keys API copy is what the guardians check, so the two checks do not share a
  data path. A top-up carries no valid signature, so with an invalid seed the CL drops the seed and every top-up,
  and a later valid deposit with foreign credentials would collect them (LIP-44, "A missed invalid signature costs
  more"). This also covers a key whose invalid seed the CL has already dropped and no longer shows. Such a key never
  gets ETH anyway (no valid deposit on the CL, so `front_run_unconfirmed`); the seed check is what raises the alarm.

The check covers every deposited key of the module (Keys API `used` keys), not only this cycle's candidates,
so the alarm does not clear while a front-run key sits at an operator or queue position that gets no budget.
Any front-run key or invalid seed stops top-ups to the whole module and sets
`topup_front_run_detected{module_id} = 1` — alert on it. It is evaluated only when the module reaches the
top-up step (buffer, gates, allocation, gas), so it holds the last evaluated value; the log line names each key and the reason. A key with no valid deposit on the CL yet is skipped (`front_run_unconfirmed`) and retried next cycle.
Only verdicts from a registry entry are cached in memory; a verdict from `pending_deposits` comes from the head
state, which can be reorged, so it is re-evaluated every cycle.

The checks run on Keys API pubkeys, and the guardians read the same Keys API. CMv2 funds the pubkey it stores at
`(operator, index)`, so before sending the bot compares the selected keys with `getSigningKeys` and drops the
module on a mismatch. DSM v6 accepts a key twice in one call, so CMv2 drops repeated Keys API rows (a repeated
row would get the key's CL headroom twice) and drops the module when a pubkey and an `(operator, index)` are not
one-to-one. CSM needs no such step: its queue pubkeys come from the module itself. The seed signature
read compares the stored pubkey with the Keys API one too, in both modules.
