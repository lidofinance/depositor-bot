# pyright: reportTypedDictNotRequiredAccess=false
import logging
import time
from collections import defaultdict
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal, NamedTuple, cast

from schema import Or, Schema
from web3.contract.contract import ContractFunction
from web3.types import BlockData, Wei

import variables
from blockchain.beacon_state.state import BeaconStateData, load_raw_beacon_state
from blockchain.consolidation.indexer import ConsolidationIndexer
from blockchain.consolidation.store import InMemoryPendingStore
from blockchain.contracts.consolidation_bus import ConsolidationBusContract
from blockchain.contracts.deposit_security_module import DepositSecurityModuleContractV6
from blockchain.contracts.staking_router import (
    MODULE_TYPE_CMV2,
    MODULE_TYPE_CSM,
    WC_TYPE_0X01,
    WC_TYPE_0X02,
    StakingModuleInfo,
    StakingRouterContractV4,
)
from blockchain.deposit_strategy.base_deposit_strategy import (
    CSMDepositStrategy,
    DefaultDepositStrategy,
)
from blockchain.deposit_strategy.deposit_transaction_sender import Sender
from blockchain.deposit_strategy.gas_price_calculator import GasPriceCalculator
from blockchain.deposit_strategy.strategy import DepositStrategy
from blockchain.executor import Executor
from blockchain.topup.cmv2_strategy import CMv2TopUpStrategy
from blockchain.topup.csm02_strategy import CSM02TopUpStrategy
from blockchain.topup.frontrun import FrontRunChecker
from blockchain.topup.optimistic_cmv2_strategy import CMv2OptimisticTopUpStrategy
from blockchain.topup.optimistic_csm02_strategy import CSM02OptimisticTopUpStrategy
from blockchain.topup.seed_signatures import SeedSignatures
from blockchain.topup.strategy import OptimisticTopUpStrategy, TopUpStrategy
from blockchain.typings import Web3
from blockchain.web3_extentions.lido_contracts import ZERO_ADDRESS
from metrics import healthcheck_pulse
from metrics.metrics import (
    ACCOUNT_BALANCE,
    BOT_LAST_CYCLE_TIMESTAMP,
    CURRENT_QUORUM_SIZE,
    DEPOSIT_AMOUNT_OK,
    DEPOSITABLE_ETHER,
    DEPOSITS_PAUSED,
    GUARDIAN_BALANCE,
    GUARDIAN_DELEGATE,
    LIDO_CAN_DEPOSIT,
    MODULE_ALLOCATION,
    MODULE_CONTRACT_MISSING,
    MODULE_QUORUM_LAST_SEEN_TIMESTAMP,
    MODULE_STAKE,
    MODULE_STATUS,
    MODULE_TX_SEND,
    PHASE_LAST_RUN_TIMESTAMP,
    PHASE_OUTCOME,
    POSSIBLE_DEPOSITS_AMOUNT,
    QUORUM,
    QUORUM_STATE,
    STATE_REFRESH_TIMESTAMP,
    TOPUP_EXECUTION_PATH,
    TOPUP_GAS_OK,
    TOPUP_GAS_OK_LAST_RUN_TIMESTAMP,
    TOPUP_GATEWAY_PAUSED,
    TOPUP_TX_SEND,
)
from metrics.transport_message_metrics import message_metrics_filter
from providers.consensus import ConsensusClient
from providers.keys_api import KeysAPIClient
from transport.msg_providers.onchain_transport import (
    DepositV1Parser,
    DepositV2Parser,
    OnchainTransportProvider,
    PingParser,
)
from transport.msg_storage import MessageStorage
from transport.msg_types.common import BotMessage, get_guardian_filter, get_messages_sign_filter
from transport.msg_types.deposit import DepositMessage, DepositMessageSchema
from transport.msg_types.ping import PingMessageSchema, to_check_sum_address

logger = logging.getLogger(__name__)


class ModuleCandidate(NamedTuple):
    """Module candidate selected for a deposit/top-up in one bot iteration."""

    digest_index: int  # position in the digests list; stable tie-break for equal-stake candidates
    module_id: int
    wc_type: int
    stake: Wei  # new - allocated: module's allocation level before this round; lower stake → deposit first
    address: str
    # Amount the StakingRouter (SR-lib) allocation algorithm decided should be allocated to this module
    # from the depositable buffer sum. Needed only for top-up; unused for deposits.
    allocation: Wei


# StakingRouter caps one top-up call at `maxDepositsPerBlock` seed deposits' worth (LIP-44).
SEED_DEPOSIT_WEI = 32 * 10**18


class TopUpPath(StrEnum):
    """How a top-up is executed, resolved from on-chain permissions each cycle.

    Below DSM v6 the permission is `TOP_UP_ROLE` on TopUpGateway; from DSM v6 (LIP-44) it is being
    `DSM.getTopUpDepositor()`. `NO_ROLE` then means neither identity is the top-up depositor.

    Derived from chain state rather than from configuration alone, so moving `TOP_UP_ROLE` from the
    bot's key onto a delegation contract (or back) needs no restart timed to the `grantRole` /
    `revokeRole` transactions — the bot follows the role. The same read also covers the case that
    exists today without any delegation: the key simply not holding the role.

    Values must stay in sync with TOPUP_EXECUTION_PATH.
    """

    DIRECT = 'direct'  # bot's own account holds TOP_UP_ROLE → call topUp() directly
    DELEGATED = 'delegated'  # delegation contract holds it and our key is its active delegate
    NOT_DELEGATE = 'not_delegate'  # delegation holds the role, but our key is not its delegate
    TERMINATED = 'terminated'  # delegation holds the role but is terminated — irreversible
    NO_ROLE = 'no_role'  # neither identity holds TOP_UP_ROLE → every top-up would revert

    @property
    def is_executable(self) -> bool:
        return self in (TopUpPath.DIRECT, TopUpPath.DELEGATED)


class QuorumState(StrEnum):
    """A StrEnum member is a plain str at runtime, so it can be passed straight into
    QUORUM_STATE.state(...) (a prometheus_client.Enum, which stores state as its string value)
    without a separate int-mapping table."""

    READY = 'ready'  # a guardian quorum exists now → deposit
    RETAINED = 'retained'  # no quorum now, but one existed within QUORUM_RETENTION_MINUTES → wait
    STALE = 'stale'  # no quorum and none recently → try the next module


class PhaseOutcome(StrEnum):
    SENT = 'sent'  # deposit/top-up tx sent ok
    TX_FAILED = 'tx_failed'  # deposit/top-up tx failed
    WAIT_DISTANCE = 'wait_distance'  # blocked by min deposit / top-up block distance
    WAIT_QUORUM = 'wait_quorum'  # quorum absent now but retained
    SKIPPED = 'skipped'  # nothing actionable in this phase → caller tries the next phase

    @property
    def is_backoff(self) -> bool:
        """Executor scheduling signal: True → +BLOCKS_BETWEEN_EXECUTION (back off), False → +1 (poll next block).

        Back off after a sent tx (give it time) and on a distance wait (the min deposit / top-up block
        distance won't clear for a while, so polling every block is wasteful). A quorum-retention wait
        polls every block instead — a quorum can re-form on any block and we want to catch it fast.
        """
        return self in (PhaseOutcome.SENT, PhaseOutcome.WAIT_DISTANCE)


class Phase(StrEnum):
    A = 'A'  # deposits: seed to 0x02, then full to 0x01 (0x01 moves to B with PHASE_A_INCLUDE_0X01=false)
    B = 'B'  # top-ups to 0x02 (+ full deposits to 0x01 with PHASE_A_INCLUDE_0X01=false)


def run_depositor(w3, keys_api: KeysAPIClient, cl: ConsensusClient):
    logger.info({'msg': 'Initialize Depositor bot.'})
    sender = Sender(w3)
    gas_price_calculator = GasPriceCalculator(w3)
    base_deposit_strategy = DefaultDepositStrategy(w3, gas_price_calculator)
    csm_strategy = CSMDepositStrategy(w3, gas_price_calculator)

    depositor_bot = DepositorBot(w3, sender, base_deposit_strategy, csm_strategy, gas_price_calculator, keys_api, cl)

    e = Executor(
        w3,
        depositor_bot.execute,
        variables.BLOCKS_BETWEEN_EXECUTION,
        variables.MAX_CYCLE_LIFETIME_IN_SECONDS,
    )
    logger.info({'msg': 'Execute depositor as daemon.'})
    e.execute_as_daemon()


class DepositorBot:
    _flashbots_works = True

    def __init__(
        self,
        w3: Web3,
        sender: Sender,
        base_deposit_strategy: DefaultDepositStrategy,
        csm_strategy: CSMDepositStrategy,
        gas_price_calculator: GasPriceCalculator,
        keys_api: KeysAPIClient,
        cl: ConsensusClient,
    ):
        self.w3 = w3
        self._sender = sender
        self._general_strategy = base_deposit_strategy
        self._csm_strategy = csm_strategy
        self._gas_price_calculator = gas_price_calculator
        self._cmv2_topup_strategy = CMv2TopUpStrategy(w3, gas_price_calculator)
        self._csm02_topup_strategy = CSM02TopUpStrategy(w3, gas_price_calculator)
        front_run = FrontRunChecker(cl.get_genesis_fork_version)
        seed_signatures = SeedSignatures()
        self._cmv2_optimistic_strategy = CMv2OptimisticTopUpStrategy(w3, gas_price_calculator, front_run, seed_signatures)
        self._csm02_optimistic_strategy = CSM02OptimisticTopUpStrategy(w3, gas_price_calculator, front_run, seed_signatures)
        self._keys_api = keys_api
        self._cl = cl
        self._consolidation_indexer = self._build_consolidation_indexer()
        # Resolved once here so it is never unset, then re-resolved every iteration.
        self._topup_path = TopUpPath.DIRECT
        self._validate_topup_delegation()
        self._last_refresh_block: int | None = None
        now = datetime.now()
        self._module_last_heart_beat: dict[int, datetime] = {module_id: now for module_id in variables.DEPOSIT_MODULES_WHITELIST}
        for module_id in variables.DEPOSIT_MODULES_WHITELIST:
            MODULE_QUORUM_LAST_SEEN_TIMESTAMP.labels(module_id).set(now.timestamp())

        self._onchain_transport_w3 = OnchainTransportProvider.create_onchain_transport_w3()
        self._transport = transport = OnchainTransportProvider(
            w3=self._onchain_transport_w3,
            onchain_address=variables.ONCHAIN_TRANSPORT_ADDRESS,
            message_schema=Schema(Or(DepositMessageSchema, PingMessageSchema)),
            parsers_providers=[DepositV1Parser, DepositV2Parser, PingParser],
            delegates_provider=self.w3.lido.get_guardian_delegates,
        )

        self.message_storage = MessageStorage(
            [transport],
            filters=[
                message_metrics_filter,
                to_check_sum_address,
            ],
        )

    def execute(self, block: BlockData) -> bool:
        logger.info({'msg': 'Depositor iteration start.', 'block_number': block.get('number')})
        result = self._execute_actual(block['number'])
        BOT_LAST_CYCLE_TIMESTAMP.set(time.time())
        logger.info({'msg': 'Depositor iteration finished.', 'value': result})
        # Ready once a cycle has run on current guardian messages: the Data Bus backfill reached the chain head.
        # Before that the bot cannot form a quorum, so it is not ready to act.
        if self._transport.synced:
            healthcheck_pulse.mark_ready()
        return result

    def _common_preconditions(self) -> bool:
        """Common gates required for ANY deposit/top-up this iteration, checked before module selection.

        On a miss the protocol state is abnormal, so the caller returns False — the Executor then
        re-checks on the very next block (+1), not the BBE backoff: we want to resume the moment the
        state recovers. Logs the failed condition.
        """
        can_deposit = self.w3.lido.lido.can_deposit()
        LIDO_CAN_DEPOSIT.set(int(can_deposit))
        if not can_deposit:
            logger.info({'msg': 'Lido.canDeposit() is false.'})
            return False
        return True

    def _execute_actual(self, block_number: int) -> bool:
        # isDepositsPaused is read before the depositable-ether guard so DEPOSITS_PAUSED is always
        # current — the pause state is important to monitor even when the buffer is empty.
        deposits_paused = self.w3.lido.deposit_security_module.is_deposits_paused()
        DEPOSITS_PAUSED.set(int(deposits_paused))

        # Top-up subsystem gates, resolved for the same reason DEPOSITS_PAUSED is read here: both hold
        # for all modules and both are what an operator watches to see the bot can still act, so they
        # must not freeze at their last value on the iterations that return early below — an empty
        # buffer is the common idle state, and it would pin them indefinitely. A delegate can be
        # rotated or revoked, and the delegation contract terminated, under a running bot; each turns
        # every top-up into a revert, and this metric is how that gets noticed. Costs at most four
        # `eth_call`s per iteration.
        # Not a gate — an unusable path still lets the tx be built and fail loudly on the dry-run,
        # which says more than skipping early.
        top_up_enabled = False
        if variables.ENABLE_TOP_UP and self.w3.lido.optimistic_top_up_active():
            # LIP-44: top-ups share the DSM pause with seed deposits; there is no gateway to read.
            TOPUP_GATEWAY_PAUSED.set(0)
            self._topup_path = self._resolve_topup_path()
            TOPUP_EXECUTION_PATH.state(self._topup_path)
            top_up_enabled = not deposits_paused
        elif variables.ENABLE_TOP_UP:
            _tg_paused = self.w3.lido.topup_gateway.is_paused()
            TOPUP_GATEWAY_PAUSED.set(int(_tg_paused))
            self._topup_path = self._resolve_topup_path()
            TOPUP_EXECUTION_PATH.state(self._topup_path)
            top_up_enabled = not _tg_paused
        else:
            TOPUP_GATEWAY_PAUSED.set(0)

        # Read depositable ether once; if 0 — nothing to do this iteration.
        depositable_ether = self.w3.lido.lido.get_depositable_ether()
        DEPOSITABLE_ETHER.set(depositable_ether)
        logger.info({'msg': 'Depositable ether.', 'value': depositable_ether})
        if self._needs_refresh(block_number):
            self._refresh_state(block_number)

        if depositable_ether == 0:
            logger.info({'msg': 'No depositable ether — skip iteration.'})
            return False

        # Abnormal protocol state — restart immediately: return False so the Executor re-checks
        # on the next block (not a backoff), to resume as soon as the state recovers.
        if not self._common_preconditions():
            return False

        if deposits_paused:
            logger.info({'msg': 'Deposits are paused in DSM contract.', 'top_ups': 'enabled' if top_up_enabled else 'disabled'})

        # Compute seed allocation once; both phases use it for module ordering.
        sr_v4 = cast(StakingRouterContractV4, self.w3.lido.staking_router)
        _total, seed_allocated, seed_new = sr_v4.get_deposit_allocations(depositable_ether, is_top_up=False)
        logger.info(
            {
                'msg': 'Seed allocations computed.',
                'is_top_up': False,
                'allocated': list(seed_allocated),
                'new': list(seed_new),
            }
        )
        digests: list[StakingModuleInfo] = self.w3.lido.staking_router.get_all_staking_module_digests()
        for digest in digests:
            if digest['module_id'] in variables.DEPOSIT_MODULES_WHITELIST:
                MODULE_STATUS.labels(digest['module_id']).set(digest['status'])
        self._publish_allocation_metrics(digests, seed_allocated, seed_new, 'seed')

        # Per-module deposit metrics from the seed (is_top_up=False) allocation — 32 ETH per validator.
        # Top-up allocations are intentionally excluded here (top-ups aren't 32-ETH deposits).
        for i, digest in enumerate(digests):
            if digest['module_id'] in variables.DEPOSIT_MODULES_WHITELIST:
                possible_deposits = seed_allocated[i] // (32 * 10**18)
                POSSIBLE_DEPOSITS_AMOUNT.labels(digest['module_id']).set(possible_deposits)
                DEPOSIT_AMOUNT_OK.labels(digest['module_id']).set(int(possible_deposits >= 1))

        # Phase A: seed deposits into 0x02 modules, then (PHASE_A_INCLUDE_0X01) full deposits into 0x01
        # modules — deposits only, skipped while deposits are paused.
        if not deposits_paused:
            logger.info({'msg': 'Phase A start: seed deposits to 0x02 modules.', 'include_0x01': variables.PHASE_A_INCLUDE_0X01})
            outcome = self._phase_seed(seed_allocated, seed_new, digests)
            logger.info({'msg': 'Phase A finished.', 'outcome': outcome.value})
            if outcome is not PhaseOutcome.SKIPPED:
                return outcome.is_backoff

        # Phase B: top-ups to 0x02 while `top_up_enabled` (resolved above). With PHASE_A_INCLUDE_0X01=false
        # it also takes full deposits to 0x01 (while deposits are not paused), merged with top-ups by stake.
        if variables.PHASE_A_INCLUDE_0X01:
            logger.info({'msg': 'Phase B start: top-up to 0x02.'})
        else:
            logger.info({'msg': 'Phase B start: full deposits to 0x01 + top-up to 0x02.'})
        outcome = self._phase_full_and_topup(depositable_ether, seed_allocated, seed_new, digests, deposits_paused, top_up_enabled)

        logger.info({'msg': 'Phase B finished.', 'outcome': outcome.value})
        return outcome.is_backoff

    def _needs_refresh(self, block_number: int) -> bool:
        """Once per BLOCKS_BETWEEN_EXECUTION: a cycle returning False retries every block, which must not refresh each time."""
        return (
            self._last_refresh_block is None
            or not self._transport.synced
            or block_number - self._last_refresh_block >= variables.BLOCKS_BETWEEN_EXECUTION
        )

    def _refresh_state(self, block_number: int) -> None:
        """Balances, guardian delegates and per-module gas/quorum state."""
        self._check_balance()
        self._check_guardian_delegates()
        self._refresh_modules_state()
        self._last_refresh_block = block_number
        STATE_REFRESH_TIMESTAMP.set(time.time())

    def _refresh_modules_state(self) -> None:
        """Update last-quorum heart_beat (cooldown source) and run gas-price probe for metrics, for all whitelisted modules."""
        logger.info(
            {
                'msg': 'Refresh modules state (quorum heartbeats + gas metrics).',
                'whitelist': list(variables.DEPOSIT_MODULES_WHITELIST),
            }
        )
        for module_id in variables.DEPOSIT_MODULES_WHITELIST:
            if not self._module_is_known(module_id):
                continue
            # Probe gas-price strategy purely for metrics — gas is re-checked right before the tx is sent.
            self._select_strategy(module_id).is_gas_price_ok(module_id)
            # Route through _resolve_quorum (not a bare _get_quorum call) so QUORUM_STATE is refreshed
            # for every whitelisted module on every refresh (see _needs_refresh) — otherwise a module that's never actually
            # attempted this cycle (top-up-only cycle, lost the priority race, zero allocation) leaves
            # QUORUM_STATE stale at whatever it last was.
            state = self._resolve_quorum(module_id)
            if state is QuorumState.READY:
                logger.info({'msg': 'Module has quorum — heartbeat refreshed.', 'module_id': module_id})
            else:
                logger.info({'msg': 'Module has no quorum right now.', 'module_id': module_id})

    def _resolve_quorum(self, module_id: int) -> QuorumState:
        """Read the guardian quorum and apply the retention window (replaces _is_in_cooldown). A quorum refreshes the heartbeat."""
        if self._get_quorum(module_id):
            now = datetime.now()
            self._module_last_heart_beat[module_id] = now
            MODULE_QUORUM_LAST_SEEN_TIMESTAMP.labels(module_id).set(now.timestamp())
            QUORUM_STATE.labels(module_id).state(QuorumState.READY)
            return QuorumState.READY
        last = self._module_last_heart_beat[module_id]
        if datetime.now() - last <= timedelta(minutes=variables.QUORUM_RETENTION_MINUTES):
            QUORUM_STATE.labels(module_id).state(QuorumState.RETAINED)
            return QuorumState.RETAINED
        QUORUM_STATE.labels(module_id).state(QuorumState.STALE)
        return QuorumState.STALE

    def _try_deposit(self, module_id: int, phase: Phase) -> PhaseOutcome:
        """One seed/full deposit attempt on a module. SKIPPED → caller tries the next candidate."""
        if not self.w3.lido.deposit_security_module.is_min_deposit_distance_passed(module_id):
            logger.info({'msg': f'Phase {phase}: min deposit distance not passed — wait next iteration.', 'module_id': module_id})
            outcome = PhaseOutcome.WAIT_DISTANCE
        else:
            state = self._resolve_quorum(module_id)
            if state is QuorumState.READY:
                outcome = PhaseOutcome.SENT if self._deposit_to_module(module_id) else PhaseOutcome.TX_FAILED
            elif state is QuorumState.RETAINED:
                logger.info({'msg': f'Phase {phase}: no quorum, retention active — wait next iteration.', 'module_id': module_id})
                outcome = PhaseOutcome.WAIT_QUORUM
            else:
                logger.info({'msg': f'Phase {phase}: no quorum, retention expired — try next module.', 'module_id': module_id})
                outcome = PhaseOutcome.SKIPPED
        now = time.time()
        PHASE_OUTCOME.labels(phase, module_id).state(outcome)
        PHASE_LAST_RUN_TIMESTAMP.labels(phase, module_id).set(now)
        return outcome

    def _try_top_up(self, candidate: ModuleCandidate, phase: Phase, ensure_beacon_state: Callable[[], BeaconStateData]) -> PhaseOutcome:
        """One top-up attempt on a 0x02 module (no quorum needed). SKIPPED → caller tries the next candidate."""
        module_id = candidate.module_id
        if self.w3.lido.optimistic_top_up_active():
            # LIP-44: the same DSM-wide distance as a seed deposit; every top-up call resets it too.
            distance_passed = self.w3.lido.deposit_security_module.is_min_deposit_distance_passed(module_id)
        else:
            distance_passed = self.w3.lido.topup_gateway.is_block_distance_passed()
        if not distance_passed:
            logger.info({'msg': f'Phase {phase}: top-up block distance not passed — wait next iteration.', 'module_id': module_id})
            outcome = PhaseOutcome.WAIT_DISTANCE
        else:
            outcome = self._top_up_to_module(module_id, candidate.address, candidate.allocation, ensure_beacon_state)
        now = time.time()
        PHASE_OUTCOME.labels(phase, module_id).state(outcome)
        PHASE_LAST_RUN_TIMESTAMP.labels(phase, module_id).set(now)
        return outcome

    def _publish_allocation_metrics(
        self, digests: list[StakingModuleInfo], allocated: list[int], new: list[int], kind: Literal['seed', 'topup']
    ) -> None:
        """Expose allocation/stake for every whitelisted module, not just ones that make it into
        candidates — a module excluded by zero allocation would otherwise keep showing whatever
        outcome it last had, which misrepresents why it isn't being deposited to."""
        for i, digest in enumerate(digests):
            module_id = digest['module_id']
            if module_id not in variables.DEPOSIT_MODULES_WHITELIST:
                continue
            MODULE_ALLOCATION.labels(module_id, kind).set(allocated[i])
            MODULE_STAKE.labels(module_id, kind).set(new[i] - allocated[i])

    def _collect_candidates(
        self,
        digests: list[StakingModuleInfo],
        wc_type: int,
        allocated: list[int],
        new: list[int],
        allow_csm_flush: bool = False,
    ) -> list[ModuleCandidate]:
        """Select whitelisted modules of one wc_type that have a non-zero allocation, and build their
        candidate entries (stake = new - allocated, used for ordering).

        Single type per call — the mixed (full + top-up) phase calls it once per type and merges.
        Sorting and logging stay in the caller.

        allow_csm_flush lets a CSM 0x02 module through even at zero allocation, so its queue can be flushed.
        """
        candidates: list[ModuleCandidate] = []
        for i, digest in enumerate(digests):
            if digest['wc_type'] != wc_type:
                continue
            if digest['module_id'] not in variables.DEPOSIT_MODULES_WHITELIST:
                continue
            if digest['status'] != 0:  # only Active modules (replaces SR.canDeposit activity check)
                continue
            if allocated[i] == 0 and not (allow_csm_flush and self._is_csm_module(digest['module_id'])):
                continue
            if not self._module_is_known(digest['module_id']):
                continue
            candidates.append(
                ModuleCandidate(
                    digest_index=i,
                    module_id=digest['module_id'],
                    wc_type=wc_type,
                    stake=Wei(new[i] - allocated[i]),
                    address=digest['address'],
                    allocation=Wei(allocated[i]),
                )
            )
        return candidates

    def _phase_seed(self, seed_allocated: list[int], seed_new: list[int], digests: list[StakingModuleInfo]) -> PhaseOutcome:
        """Seed deposits into 0x02 modules using is_top_up=False allocations.

        With PHASE_A_INCLUDE_0X01, full deposits into 0x01 modules (same allocation) join the phase,
        ordered after every 0x02 module: a 0x01 module is reached only when all 0x02 ones are stale.

        SKIPPED -> nothing actionable here, caller continues to the next phase.
        """
        candidates = self._collect_candidates(digests, wc_type=WC_TYPE_0X02, allocated=seed_allocated, new=seed_new)
        candidates.sort(key=lambda c: (c.stake, c.digest_index))
        if variables.PHASE_A_INCLUDE_0X01:
            full = self._collect_candidates(digests, wc_type=WC_TYPE_0X01, allocated=seed_allocated, new=seed_new)
            full.sort(key=lambda c: (c.stake, c.digest_index))
            candidates += full
        logger.info(
            {
                'msg': 'Phase A candidates: 0x02 by stake asc, then 0x01 by stake asc (if enabled).',
                'candidates': [{'module_id': c.module_id, 'wc_type': c.wc_type, 'stake': int(c.stake)} for c in candidates],
            }
        )

        for candidate in candidates:
            outcome = self._try_deposit(candidate.module_id, Phase.A)
            if outcome is not PhaseOutcome.SKIPPED:
                return outcome
        return PhaseOutcome.SKIPPED

    def _phase_full_and_topup(
        self,
        depositable_ether: Wei,
        seed_allocated: list[int],
        seed_new: list[int],
        digests: list[StakingModuleInfo],
        deposits_paused: bool = False,
        top_up_enabled: bool = False,
    ) -> PhaseOutcome:
        """
        Full deposits to 0x01 + top-ups to 0x02, each gated independently:
        - 0x01 (full)   candidates: from is_top_up=False (seed) allocations, only while deposits are not paused
                          and PHASE_A_INCLUDE_0X01 is off (otherwise Phase A already tried them).
        - 0x02 (top-up) candidates: from is_top_up=True allocations, only while top-up is enabled/unpaused.
        """
        candidates: list[ModuleCandidate] = []

        if not deposits_paused and not variables.PHASE_A_INCLUDE_0X01:
            candidates += self._collect_candidates(digests, wc_type=WC_TYPE_0X01, allocated=seed_allocated, new=seed_new)

        if top_up_enabled:
            sr_v4 = cast(StakingRouterContractV4, self.w3.lido.staking_router)
            _total, topup_allocated, topup_new = sr_v4.get_deposit_allocations(depositable_ether, is_top_up=True)
            self._publish_allocation_metrics(digests, topup_allocated, topup_new, 'topup')
            candidates += self._collect_candidates(
                digests, wc_type=WC_TYPE_0X02, allocated=topup_allocated, new=topup_new, allow_csm_flush=True
            )

        candidates.sort(key=lambda c: (c.stake, c.digest_index))
        logger.info(
            {
                'msg': 'Phase B candidates sorted by stake asc.',
                'candidates': [{'module_id': c.module_id, 'wc_type': c.wc_type, 'stake': int(c.stake)} for c in candidates],
            }
        )

        # Heavy beacon-state read, done at most once per iteration and reused across modules.
        # Lazy: fires on the first top-up that reaches step 4 of its strategy, so an all-deposit
        # cycle never pays the SSZ read. Loop-local — no state kept on self between iterations.
        raw_beacon_state: BeaconStateData | None = None

        def ensure_beacon_state() -> BeaconStateData:
            nonlocal raw_beacon_state
            if raw_beacon_state is None:
                raw_beacon_state = load_raw_beacon_state(self.w3, self._cl)
            return raw_beacon_state

        for candidate in candidates:
            # The consolidation indexer is guaranteed present and ready in the top-up path — validated
            # at startup when ENABLE_TOP_UP is on (otherwise the bot would not have started).
            if candidate.wc_type == WC_TYPE_0X02:
                outcome = self._try_top_up(candidate, 'Phase B', ensure_beacon_state)
            else:
                outcome = self._try_deposit(candidate.module_id, 'Phase B')
            if outcome is not PhaseOutcome.SKIPPED:
                return outcome
        return PhaseOutcome.SKIPPED

    def _deposit_to_module(self, module_id: int) -> bool:
        """New simplified deposit path: gas check (no keys-count) + send."""
        strategy = self._select_strategy(module_id)
        if not strategy.is_gas_price_ok(module_id):
            logger.info({'msg': 'Gas price too high — skip deposit.', 'module_id': module_id})
            return False

        quorum = self._get_quorum(module_id)
        if not quorum:
            logger.info({'msg': 'Quorum disappeared — skip deposit.', 'module_id': module_id})
            return False

        logger.info({'msg': 'Checks passed. Prepare deposit tx.', 'module_id': module_id})
        success = self.prepare_and_send_tx(module_id, quorum)
        self._flashbots_works = not self._flashbots_works or success
        return success

    def _top_up_to_module(
        self, module_id: int, module_address: str, module_allocation: Wei, ensure_beacon_state: Callable[[], BeaconStateData]
    ) -> PhaseOutcome:
        module = self.w3.lido.staking_module(module_id)
        if module is None:
            logger.warning({'msg': 'No contract for module, skip top-up.', 'module_id': module_id})
            return PhaseOutcome.SKIPPED

        module_type = module.get_type()
        strategy = self._select_topup_strategy(module_type)
        if strategy is None:
            logger.info(
                {
                    'msg': 'Unknown module type, skip.',
                    'module_id': module_id,
                    'type': module_type.rstrip(b'\x00').decode('ascii', errors='replace'),
                }
            )
            return PhaseOutcome.SKIPPED

        gas_ok = strategy.is_gas_price_ok()
        TOPUP_GAS_OK.labels(module_id).set(int(gas_ok))
        TOPUP_GAS_OK_LAST_RUN_TIMESTAMP.labels(module_id).set(time.time())
        if not gas_ok:
            logger.info({'msg': 'Gas price too high for top-up.', 'module_id': module_id})
            return PhaseOutcome.SKIPPED

        if isinstance(strategy, OptimisticTopUpStrategy):
            return self._optimistic_top_up(strategy, module_id, module_address, module_allocation, ensure_beacon_state)

        strategy = cast(TopUpStrategy, strategy)
        max_validators = min(
            variables.MAX_VALIDATORS_PER_TOP_UP,
            self.w3.lido.topup_gateway.get_max_validators_per_top_up(),
        )

        # SR.topUp funds a module at most min(allocation, maxTopUpPerBlockGwei) per call, and
        # getDepositAllocations does NOT apply this cap. Without capping here, a module can be handed
        # more full-fund keys than the cap covers: CSM's FIFO queue then reverts UnexpectedExtraKey
        # (a non-last key ends up partial), while CMv2 silently under-fills. Cap so both strategies
        # plan within what actually gets funded this block.
        cap_wei = Wei(cast(StakingRouterContractV4, self.w3.lido.staking_router).get_max_top_up_per_block_gwei() * 10**9)
        raw_allocation = module_allocation
        module_allocation = Wei(min(module_allocation, cap_wei))

        logger.info(
            {
                'msg': 'Top-up: collecting candidates.',
                'module_id': module_id,
                'module_allocation': int(module_allocation),
                'raw_allocation': int(raw_allocation),
                'max_top_up_per_block_wei': int(cap_wei),
                'max_validators': max_validators,
            }
        )

        proof_data = strategy.get_topup_candidates(
            self._keys_api,
            ensure_beacon_state,
            module_id,
            module_address,
            module_allocation,
            max_validators,
            cast(ConsolidationIndexer, self._consolidation_indexer),
        )
        if not proof_data:
            logger.info({'msg': 'No top-up candidates.', 'module_id': module_id})
            return PhaseOutcome.SKIPPED

        return self._send_top_up(module_id, self.w3.lido.topup_gateway.top_up(module_id, proof_data))

    def _optimistic_top_up(
        self,
        strategy: OptimisticTopUpStrategy,
        module_id: int,
        module_address: str,
        module_allocation: Wei,
        ensure_beacon_state: Callable[[], BeaconStateData],
    ) -> PhaseOutcome:
        """LIP-44: `DSM.topUpBufferedEther` with explicit per-key limits, no proofs."""
        # StakingRouter funds a top-up call with at most `maxDepositsPerBlock × 32 ETH` of the module,
        # and getDepositAllocations does not apply this cap. Plan within it, or the CSM queue reverts on
        # a key that ends up partial before the last one.
        sr = cast(StakingRouterContractV4, self.w3.lido.staking_router)
        cap_wei = sr.get_staking_module_max_deposits_per_block(module_id) * SEED_DEPOSIT_WEI
        capped_allocation = Wei(min(module_allocation, cap_wei))
        logger.info(
            {
                'msg': 'Top-up: collecting keys.',
                'module_id': module_id,
                'module_allocation': int(capped_allocation),
                'raw_allocation': int(module_allocation),
                'max_top_up_per_call_wei': int(cap_wei),
                'max_validators': variables.MAX_VALIDATORS_PER_TOP_UP,
            }
        )

        request = strategy.get_topup_request(
            self._keys_api,
            ensure_beacon_state,
            module_id,
            module_address,
            capped_allocation,
            variables.MAX_VALIDATORS_PER_TOP_UP,
            cast(ConsolidationIndexer, self._consolidation_indexer),
        )
        if request is None:
            return PhaseOutcome.SKIPPED

        # Planning reads the Keys API and the beacon state, which takes long. If the buffer shrank meanwhile, the
        # module pays less than planned without reverting — down to nothing — while the call still resets the
        # DSM-wide distance. Plan again next cycle instead. A flush-only call (planned 0) needs no budget.
        planned = min(sum(request.limits), capped_allocation)
        if planned > 0:
            budget = self._top_up_budget(module_id, cap_wei)
            if budget < planned:
                logger.info(
                    {
                        'msg': 'Top-up budget shrank while planning, skip the call.',
                        'module_id': module_id,
                        'planned_wei': planned,
                        'budget_wei': int(budget),
                    }
                )
                return PhaseOutcome.SKIPPED

        # The limits count the pending deposits of the planning state. If a reorg dropped its execution block, a counted
        # top-up may be gone, and CSM takes a limit lowered by it as complete and drops the key from its queue.
        anchor = ensure_beacon_state()
        if self.w3.eth.get_block(anchor.execution_block_number)['hash'] != anchor.execution_block_hash:
            logger.info(
                {
                    'msg': 'Top-up planning block was reorged out, skip the call.',
                    'module_id': module_id,
                    'block_number': anchor.execution_block_number,
                }
            )
            return PhaseOutcome.SKIPPED

        dsm = cast(DepositSecurityModuleContractV6, self.w3.lido.deposit_security_module)
        tx = dsm.top_up_buffered_ether(module_id, request.key_indices, request.operator_ids, request.limits)
        return self._send_top_up(module_id, tx)

    def _top_up_budget(self, module_id: int, cap_wei: int) -> Wei:
        """What StakingRouter.topUp would fund the module with now (the same allocation and per-call cap)."""
        sr = cast(StakingRouterContractV4, self.w3.lido.staking_router)
        depositable = self.w3.lido.lido.get_depositable_ether()
        _total, allocated, _new = sr.get_deposit_allocations(depositable, is_top_up=True)
        return Wei(min(allocated[sr.get_staking_module_ids().index(module_id)], cap_wei))

    def _send_top_up(self, module_id: int, tx: ContractFunction) -> PhaseOutcome:
        # When the permission sits on the delegation contract rather than on the bot's key, wrapping must
        # happen before check()/send() so the dry-run and the gas estimate cover the delegated call —
        # the unwrapped one would revert (AccessControlUnauthorizedAccount / NotTopUpDepositor).
        delegation = self.w3.lido.delegation
        if delegation is not None and self._topup_path is TopUpPath.DELEGATED:
            tx = delegation.wrap(tx)
        success = self.w3.transaction.check(tx) and self.w3.transaction.send(tx, False, 6)
        TOPUP_TX_SEND.labels('success' if success else 'failure', module_id).inc()
        logger.info({'msg': f'Top-up tx result: {success}.', 'module_id': module_id})
        return PhaseOutcome.SENT if success else PhaseOutcome.TX_FAILED

    def _select_topup_strategy(self, module_type: bytes) -> TopUpStrategy | OptimisticTopUpStrategy | None:
        optimistic = self.w3.lido.optimistic_top_up_active()
        if module_type == MODULE_TYPE_CMV2:
            return self._cmv2_optimistic_strategy if optimistic else self._cmv2_topup_strategy
        if module_type == MODULE_TYPE_CSM:
            return self._csm02_optimistic_strategy if optimistic else self._csm02_topup_strategy
        return None

    def _build_consolidation_indexer(self) -> ConsolidationIndexer | None:
        """Build the ConsolidationBus indexer and run the cold-start backfill.

        Top-up needs a ready indexer (to filter keys in pending consolidation requests). So when
        ENABLE_TOP_UP is on the indexer is mandatory: a missing Bus config or a failed cold start
        raises here and the bot does NOT start — fail fast, better than silently skipping every
        top-up until restart. When top-up is disabled the indexer is not needed and stays None.
        """
        if not variables.ENABLE_TOP_UP:
            return None

        address, deploy_block = variables.get_consolidation_bus_config(self.w3.eth.chain_id)
        if address is None or deploy_block is None:
            raise ValueError('ENABLE_TOP_UP is set but ConsolidationBus is not configured for this chain.')

        contract = cast(
            ConsolidationBusContract,
            self.w3.eth.contract(address=address, ContractFactoryClass=ConsolidationBusContract),
        )
        store = InMemoryPendingStore()
        indexer = ConsolidationIndexer(
            self.w3,
            contract,
            store,
            deploy_block,
            variables.CONSOLIDATION_GETLOGS_CHUNK,
        )
        logger.info({'msg': 'ConsolidationBus indexer cold start.', 'address': address, 'deploy_block': deploy_block})
        indexer.cold_start()
        return indexer

    def _resolve_topup_path(self) -> TopUpPath:
        """Resolves how `topUp` must be sent, from who currently holds `TOP_UP_ROLE`.

        Delegation is preferred when it is usable, and the bot's own key is the fallback — so during
        a migration either order of the `grantRole`/`revokeRole` pair keeps working, and neither
        direction needs a restart timed to a block. Re-resolved every cycle and never carried over:
        a delegate can be rotated or revoked, and the contract terminated, under a running bot, and
        each of those turns every top-up into a revert.

        At most three reads (`TOP_UP_ROLE` is a cached constant), so it runs once per iteration
        rather than once per module.

        In dry mode (no account) there is no key to compare against and nothing gets sent, so the
        identity checks are skipped rather than failing the bot.
        """
        if self.w3.lido.optimistic_top_up_active():
            return self._resolve_top_up_depositor_path()

        gateway = self.w3.lido.topup_gateway
        role = gateway.top_up_role()
        delegation = self.w3.lido.delegation
        blocked: TopUpPath | None = None

        if delegation is not None and gateway.has_role(role, delegation.address):
            if delegation.is_terminated():
                blocked = TopUpPath.TERMINATED
            elif variables.ACCOUNT is None or delegation.get_delegate() == variables.ACCOUNT.address:
                return TopUpPath.DELEGATED
            else:
                blocked = TopUpPath.NOT_DELEGATE
            logger.warning(
                {
                    'msg': 'Delegation contract holds TOP_UP_ROLE but cannot be used. Falling back to a direct call.',
                    'reason': blocked,
                    'delegation': delegation.address,
                }
            )

        if variables.ACCOUNT is None or gateway.has_role(role, variables.ACCOUNT.address):
            return TopUpPath.DIRECT

        return blocked or TopUpPath.NO_ROLE

    def _resolve_top_up_depositor_path(self) -> TopUpPath:
        """DSM v6: the one address in `getTopUpDepositor()` may top up, so the path follows it."""
        depositor = cast(DepositSecurityModuleContractV6, self.w3.lido.deposit_security_module).get_top_up_depositor()
        path = self._top_up_depositor_path(depositor)
        if path not in (TopUpPath.DIRECT, TopUpPath.DELEGATED):
            logger.warning(
                {'msg': 'No identity can call DSM.topUpBufferedEther. Top-ups will revert.', 'reason': path, 'top_up_depositor': depositor}
            )
        return path

    def _top_up_depositor_path(self, depositor: str) -> TopUpPath:
        delegation = self.w3.lido.delegation
        if delegation is not None and depositor == delegation.address:
            if delegation.is_terminated():
                return TopUpPath.TERMINATED
            if variables.ACCOUNT is None or delegation.get_delegate() == variables.ACCOUNT.address:
                return TopUpPath.DELEGATED
            return TopUpPath.NOT_DELEGATE

        if variables.ACCOUNT is None or depositor == variables.ACCOUNT.address:
            return TopUpPath.DIRECT
        return TopUpPath.NO_ROLE

    def _validate_topup_delegation(self) -> None:
        """Refuse to start when a delegation contract is configured but no path can execute a top-up.

        Same reasoning as the ConsolidationBus indexer: nothing would ever be topped up, and a crash
        loop carrying the reason is far easier to notice than a bot that keeps running quietly.

        Scoped to the case where delegation is configured. `NO_ROLE` without any delegation is the
        pre-existing "role was never granted to the key" misconfiguration — it is now visible on
        `topup_execution_path`, but it must not turn an upgrade of a running deployment into a boot
        failure, so it stays a warning.
        """
        if not variables.ENABLE_TOP_UP:
            return

        self._topup_path = self._resolve_topup_path()
        TOPUP_EXECUTION_PATH.state(self._topup_path)
        if self._topup_path.is_executable:
            logger.info({'msg': 'Top-up execution path resolved.', 'path': self._topup_path})
            return

        account = variables.ACCOUNT.address if variables.ACCOUNT else 'not configured'
        permission = 'DSM top-up depositor' if self.w3.lido.optimistic_top_up_active() else 'TOP_UP_ROLE holder'
        message = (
            f'No usable top-up path: {self._topup_path}. The {permission} must be either the '
            f'bot account ({account}) or delegation contract {variables.DELEGATION_CONTRACT_ADDRESS}, which '
            f'must then be un-terminated with that account as its active delegate.'
        )
        if variables.DELEGATION_CONTRACT_ADDRESS is None:
            logger.warning({'msg': message})
            return
        raise ValueError(message)

    def _check_balance(self):
        if variables.ACCOUNT:
            balance = self.w3.eth.get_balance(variables.ACCOUNT.address)
            ACCOUNT_BALANCE.labels(variables.ACCOUNT.address, self.w3.eth.chain_id).set(balance)
            logger.info({'msg': 'Check account balance.', 'value': balance})

        logger.info({'msg': 'Check guardians balances.'})

        guardian_contract_by_delegate_eoa = self.w3.lido.get_guardian_delegates()
        providers = [self.w3, self._onchain_transport_w3]

        new_values = {}
        for delegate_eoa, guardian_contract in guardian_contract_by_delegate_eoa.items():
            for provider in providers:
                balance = provider.eth.get_balance(delegate_eoa)
                new_values[(delegate_eoa, guardian_contract, provider.eth.chain_id)] = balance

        GUARDIAN_BALANCE.clear()
        for (delegate_eoa, guardian_contract, chain_id), balance in new_values.items():
            GUARDIAN_BALANCE.labels(address=delegate_eoa, guardian=guardian_contract, chain_id=chain_id).set(balance)

    def _check_guardian_delegates(self):
        guardian_contracts = [self.w3.to_checksum_address(g) for g in self.w3.lido.deposit_security_module.get_guardians()]
        delegate_eoa_by_guardian_contract = {
            guardian_contract: delegate_eoa for delegate_eoa, guardian_contract in self.w3.lido.get_guardian_delegates().items()
        }

        GUARDIAN_DELEGATE.clear()
        for guardian_contract in guardian_contracts:
            delegate_eoa = delegate_eoa_by_guardian_contract.get(guardian_contract)
            GUARDIAN_DELEGATE.labels(guardian=guardian_contract, delegate=delegate_eoa or ZERO_ADDRESS).set(int(delegate_eoa is not None))

    def _select_strategy(self, module_id: int) -> DepositStrategy:
        module = self.w3.lido.staking_module(module_id)
        if module is not None and module.get_type() == MODULE_TYPE_CSM:
            return self._csm_strategy
        return self._general_strategy

    def _is_csm_module(self, module_id: int) -> bool:
        module = self.w3.lido.staking_module(module_id)
        return module is not None and module.get_type() == MODULE_TYPE_CSM

    def _module_is_known(self, module_id: int) -> bool:
        known = self.w3.lido.staking_module(module_id) is not None
        MODULE_CONTRACT_MISSING.labels(module_id).set(int(not known))
        if not known:
            logger.warning(
                {
                    'msg': 'Whitelisted module has no contract — skipped. Restart the bot once it is deployed.',
                    'module_id': module_id,
                }
            )
        return known

    def _get_quorum(self, module_id: int) -> list[DepositMessage] | None:
        """
        Returns quorum messages or None if the quorum is not ready.
        """
        # Fetch messages and apply filters
        messages = self._fetch_actual_messages()

        # Apply module-specific filtering
        module_filter = self._get_module_messages_filter(module_id)
        filtered_messages = list(filter(module_filter, messages))

        # Get the required quorum size
        min_signs_to_deposit = self.w3.lido.deposit_security_module.get_guardian_quorum()
        CURRENT_QUORUM_SIZE.labels('required').set(min_signs_to_deposit)

        # Every group clears a zero threshold, so a single signature would pass as a quorum.
        if min_signs_to_deposit == 0:
            logger.warning({'msg': 'Guardian quorum is 0 in DSM contract — refusing to deposit.', 'module_id': module_id})
            QUORUM.labels(module_id).set(0)
            return None

        # Group messages by block hash and guardian address
        messages_by_block_hash = defaultdict(dict)
        for message in filtered_messages:
            messages_by_block_hash[message['blockHash']][message['guardianAddress']] = message

        # Evaluate quorum for each block hash
        max_quorum_size = 0
        for guardian_messages in messages_by_block_hash.values():
            unified_messages = list(guardian_messages.values())
            quorum_size = len(unified_messages)

            if quorum_size >= min_signs_to_deposit:
                # Cache and return the quorum
                CURRENT_QUORUM_SIZE.labels('current').set(quorum_size)
                QUORUM.labels(module_id).set(1)
                return unified_messages

            # Track the largest quorum size seen
            max_quorum_size = max(quorum_size, max_quorum_size)

        # Update metrics and indicate no quorum
        CURRENT_QUORUM_SIZE.labels('current').set(max_quorum_size)
        QUORUM.labels(module_id).set(0)
        return None

    def _get_message_actualize_filter(self) -> Callable[[DepositMessage], bool]:
        latest = self.w3.eth.get_block('latest')
        deposit_root = '0x' + self.w3.lido.deposit_contract.get_deposit_root().hex()
        guardian_filter = get_guardian_filter(self.w3.lido.get_guardian_delegates())

        def message_filter(message: DepositMessage) -> bool:
            if not guardian_filter(message):
                return False

            if message['blockNumber'] < latest['number'] - 200:
                return False

            # Message from council is newer than depositor node latest block
            if message['blockNumber'] > latest['number']:
                # can't be verified, so skip
                return True

            return message['depositRoot'] == deposit_root

        return message_filter

    def _get_module_messages_filter(self, module_id: int) -> Callable[[DepositMessage], bool]:
        nonce = self.w3.lido.staking_router.get_staking_module_nonce(module_id)
        return lambda message: message['stakingModuleId'] == module_id and message['nonce'] >= nonce

    def prepare_and_send_tx(self, module_id: int, quorum: list[DepositMessage]) -> bool:
        success = self._sender.prepare_and_send(
            quorum,
            self._flashbots_works,
        )
        logger.info({'msg': f'Tx send. Result is {success}.'})
        label = 'success' if success else 'failure'
        MODULE_TX_SEND.labels(label, module_id).inc()
        return success

    def _fetch_actual_messages(self) -> list[BotMessage]:
        # Fetch messages and apply filters
        actualize_filter = self._get_message_actualize_filter()
        prefix = self.w3.lido.deposit_security_module.get_attest_message_prefix()
        sign_filter = get_messages_sign_filter(prefix, delegated=self.w3.lido.guardian_delegation_active())

        return self.message_storage.get_messages_and_actualize(lambda x: sign_filter(x) and actualize_filter(x))
