import os
from typing import Any, Final

from eth_account import Account
from eth_account.signers.local import LocalAccount
from eth_typing import URI, ChecksumAddress
from logmask import masked_config
from web3 import Web3

from blockchain.constants import SLOT_TIME
from utils.build_info import load_build_info
from utils.env import from_file_or_env


def _split_list(value: str | None) -> list[str]:
    """Parse a comma-separated value into a list of non-empty, stripped items.

    Unset/empty → [], and blank or whitespace-only items (stray commas, trailing spaces, newlines) are dropped.
    """
    return [item for raw in (value or '').split(',') if (item := raw.strip())]


def _env_list(name: str) -> list[str]:
    return _split_list(os.getenv(name))


def _secret_list(name: str) -> list[str]:
    """A comma-separated secret list from `<name>_FILE` or, when it is not set, from `name`."""
    return _split_list(from_file_or_env(name))


# Secrets can come from a file: `<NAME>_FILE` holds the path and wins over `<NAME>`. The files are read once at startup.
# EL node
WEB3_RPC_ENDPOINTS = _secret_list('WEB3_RPC_ENDPOINTS')

TESTNET_WEB3_RPC_ENDPOINTS = _env_list('TESTNET_WEB3_RPC_ENDPOINTS')

# Account private key
WALLET_PRIVATE_KEY = from_file_or_env('WALLET_PRIVATE_KEY')

# Without the key (unset variable or empty file) the bot runs in dry mode: no transactions are sent.
# Logged in main, after logging is configured.
ACCOUNT: LocalAccount | None = Account.from_key(WALLET_PRIVATE_KEY) if WALLET_PRIVATE_KEY else None

# App specific
# LIDO_LOCATOR ADDRESS
# Mainnet: 0xC1d0b3DE6792Bf6b4b37EccdcC24e45978Cfd2Eb
# Holesky: 0x28FAB2059C713A7F9D8c86Db49f9bb0e96Af1ef8
LIDO_LOCATOR = Web3.to_checksum_address(os.getenv('LIDO_LOCATOR', '0xC1d0b3DE6792Bf6b4b37EccdcC24e45978Cfd2Eb'))

# DEPOSIT_CONTRACT ADDRESS
# Mainnet: 0x00000000219ab540356cBB839Cbe05303d7705Fa
# Holesky: 0x4242424242424242424242424242424242424242
DEPOSIT_CONTRACT = Web3.to_checksum_address(os.getenv('DEPOSIT_CONTRACT', '0x00000000219ab540356cBB839Cbe05303d7705Fa'))

QUORUM_RETENTION_MINUTES: int = int(os.getenv('QUORUM_RETENTION_MINUTES', 30))
DEPOSIT_TO_FIRST_HEALTHY_MODULE_ONLY: bool = os.getenv('DEPOSIT_TO_FIRST_HEALTHY_MODULE_ONLY', 'true') == 'true'

# data bus
# gnosis nodes
ONCHAIN_TRANSPORT_RPC_ENDPOINTS = _secret_list('ONCHAIN_TRANSPORT_RPC_ENDPOINTS')

ONCHAIN_TRANSPORT_ADDRESS = os.getenv('ONCHAIN_TRANSPORT_ADDRESS')
if ONCHAIN_TRANSPORT_ADDRESS:
    # bot will throw exception if there is unexpected str and it's ok
    # Expecting onchain databus contract address
    ONCHAIN_TRANSPORT_ADDRESS = Web3.to_checksum_address(ONCHAIN_TRANSPORT_ADDRESS)

# Seconds to cache the resolved {delegate: guardian} map (DSMv5). Bounds EL-provider load: the map is
# rebuilt at most once per this window instead of on every module/quorum pass. Staleness is safe —
# the on-chain ERC-1271 / getDelegate() check at deposit time is the real freshness backstop, so a
# stale delegate only risks a wasted (reverted) tx, never an invalid deposit. 0 disables the cache.
GUARDIAN_DELEGATES_CACHE_TTL = int(os.getenv('GUARDIAN_DELEGATES_CACHE_TTL', 60))

# Transactions settings
CREATE_TRANSACTIONS = os.getenv('CREATE_TRANSACTIONS') == 'true'

MIN_PRIORITY_FEE = Web3.to_wei(*os.getenv('MIN_PRIORITY_FEE', '50 mwei').split(' '))
MAX_PRIORITY_FEE = Web3.to_wei(*os.getenv('MAX_PRIORITY_FEE', '10 gwei').split(' '))

MAX_GAS_FEE = Web3.to_wei(*os.getenv('MAX_GAS_FEE', '100 gwei').split(' '))
CONTRACT_GAS_LIMIT = int(os.getenv('CONTRACT_GAS_LIMIT', 15 * 10**6))

# Mainnet: "https://relay.flashbots.net",
# Holesky: "https://relay-holesky.flashbots.net",
RELAY_RPC = URI(os.getenv('RELAY_RPC', os.getenv('FLASHBOTS_RPC', '')))
_auction_bundler_private_key = from_file_or_env('AUCTION_BUNDLER_PRIVATE_KEY')
AUCTION_BUNDLER_PRIVATE_KEY = (
    from_file_or_env('FLASHBOT_SIGNATURE') if _auction_bundler_private_key is None else _auction_bundler_private_key
)

# Curated module strategy
GAS_FEE_PERCENTILE_1: int = int(os.getenv('GAS_FEE_PERCENTILE_1', 20))
GAS_FEE_PERCENTILE_DAYS_HISTORY_1: int = int(os.getenv('GAS_FEE_PERCENTILE_DAYS_HISTORY_1', 1))

GAS_PRIORITY_FEE_PERCENTILE = int(os.getenv('GAS_PRIORITY_FEE_PERCENTILE', 25))

MAX_BUFFERED_ETHERS = Web3.to_wei(*os.getenv('MAX_BUFFERED_ETHERS', '5000 ether').split(' '))

# Same as min deposit block distance on mainnet for all modules
# https://etherscan.io/address/0xFdDf38947aFB03C621C71b06C9C70bce73f12999#readProxyContract#F38
BLOCKS_BETWEEN_EXECUTION = int(os.getenv('BLOCKS_BETWEEN_EXECUTION', 25))

# Metrics
PROMETHEUS_PORT = int(os.getenv('PROMETHEUS_PORT', '9000'))
PROMETHEUS_PREFIX = os.getenv('PROMETHEUS_PREFIX', 'depositor_bot')
# All interfaces by default, so that the health check is reachable from outside the container (Kubernetes probes).
# The bot pulses the server through localhost, so the address must accept loopback connections.
HEALTHCHECK_SERVER_HOST = os.getenv('HEALTHCHECK_SERVER_HOST', '0.0.0.0')
HEALTHCHECK_SERVER_PORT = int(os.getenv('HEALTHCHECK_SERVER_PORT', os.getenv('PULSE_SERVER_PORT', '9010')))
MAX_CYCLE_LIFETIME_IN_SECONDS = int(os.getenv('MAX_CYCLE_LIFETIME_IN_SECONDS', '1200')) + BLOCKS_BETWEEN_EXECUTION * SLOT_TIME

# List of ids of staking modules in which the depositor bot will make deposits
_env_whitelist = os.getenv('DEPOSIT_MODULES_WHITELIST', '').strip()
DEPOSIT_MODULES_WHITELIST = [int(module_id) for module_id in _env_whitelist.split(',')] if _env_whitelist else []

"""
GAS_ADDENDUM is used to increase number of deposits during to calm market. The value should be increased if bot
wants to deposit more often.
The value 6 was calculated this way:
profit_per_val = 32 * 10**9 * 0.03(APR) / 12 / 30
gas_per_validator = 112176
x = profit_per_val / gas_per_validator

x / 4(we assume that chances of significant gas drop during 8 hours are low)
"""
GAS_ADDENDUM = Web3.to_wei(*os.getenv('GAS_ADDENDUM', '6 gwei').split(' '))

# Top-up settings
ENABLE_TOP_UP = os.getenv('ENABLE_TOP_UP', 'false').lower() == 'true'
MAX_VALIDATORS_PER_TOP_UP = int(os.getenv('MAX_VALIDATORS_PER_TOP_UP', 32))

# Phase A also deposits to 0x01 modules, after every 0x02 module (0x02 keep priority). Phase B then
# carries only top-ups, so 0x01 deposits are no longer interleaved with them by stake.
PHASE_A_INCLUDE_0X01 = os.getenv('PHASE_A_INCLUDE_0X01', 'true').lower() == 'true'

# EDF delegation contract (LIP-37) that can hold TOP_UP_ROLE on TopUpGateway, with this bot's account
# as its delegate. Keeping the role on a stable address is what lets the hot key be rotated without an
# ACL change on TopUpGateway.
# This is a candidate, not a switch: which identity actually sends topUp() is resolved from who holds
# the role on-chain each cycle (DepositorBot._resolve_topup_path), so the role can be migrated in
# either direction without a restart. Unset → always a direct call, and the role must be on the
# bot's own account.
# Only top-ups are routed this way: deposits, pause and unvet are authorised by guardian signatures
# in calldata, so DSM does not care who sends them.
_delegation_contract_address = os.getenv('DELEGATION_CONTRACT_ADDRESS')
DELEGATION_CONTRACT_ADDRESS: ChecksumAddress | None = (
    Web3.to_checksum_address(_delegation_contract_address) if _delegation_contract_address else None
)

# Consolidation indexer (ConsolidationBus).
# Top-up filters out keys that participate in a pending ConsolidationBus request.
# LidoLocator does not expose the Bus, so its address + deploy block are hardcoded per chain
# (env can override for devnet/tests). deploy_block must be exact-or-earlier, never later.
CONSOLIDATION_BUS_BY_CHAIN_ID: dict[int, dict] = {
    # TODO: change block, when will know enactment time
    1: {'address': '0xd907CE33B4Be423823d1CFFe80BD147E8b8554C8', 'deploy_block': 25603586},
    560048: {'address': '0xe09fBcE63826468867eE66Eda491E444829E022A', 'deploy_block': 2681949},  # Hoodi
}
CONSOLIDATION_BUS_ADDRESS = os.getenv('CONSOLIDATION_BUS_ADDRESS')
CONSOLIDATION_BUS_DEPLOY_BLOCK = os.getenv('CONSOLIDATION_BUS_DEPLOY_BLOCK')
CONSOLIDATION_GETLOGS_CHUNK = int(os.getenv('CONSOLIDATION_GETLOGS_CHUNK', 10_000))
ONCHAIN_TRANSPORT_GETLOGS_CHUNK = int(os.getenv('ONCHAIN_TRANSPORT_GETLOGS_CHUNK', 10_000))


def get_consolidation_bus_config(chain_id: int) -> tuple[ChecksumAddress | None, int | None]:
    """Resolve (address, deploy_block) for ConsolidationBus on the given chain.

    Env overrides win; otherwise look up the hardcoded per-chain table.
    Returns (None, None) when not configured — indexer stays disabled, top-up is skipped.
    """
    if CONSOLIDATION_BUS_ADDRESS and CONSOLIDATION_BUS_DEPLOY_BLOCK is not None:
        return Web3.to_checksum_address(CONSOLIDATION_BUS_ADDRESS), int(CONSOLIDATION_BUS_DEPLOY_BLOCK)
    cfg = CONSOLIDATION_BUS_BY_CHAIN_ID.get(chain_id)
    if cfg:
        return Web3.to_checksum_address(cfg['address']), int(cfg['deploy_block'])
    return None, None


# Providers
KEYS_API_URL = from_file_or_env('KEYS_API_URL') or ''
CL_API_URLS = _secret_list('CL_API_URLS')
HTTP_REQUEST_TIMEOUT_CONSENSUS: Final = int(os.getenv('HTTP_REQUEST_TIMEOUT_CONSENSUS', 5 * 60))
HTTP_REQUEST_RETRY_COUNT_CONSENSUS: Final = int(os.getenv('HTTP_REQUEST_RETRY_COUNT_CONSENSUS', 5))
HTTP_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS_CONSENSUS: Final = int(os.getenv('HTTP_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS_CONSENSUS', 5))

# Logging
LOG_LEVEL = os.getenv('LOG_LEVEL', 'INFO').upper()

# No logging here: logging is configured after this module is imported. main() logs BUILD_INFO_ERROR.
BUILD_INFO, BUILD_INFO_ERROR = load_build_info()
# Sent with every outgoing HTTP request (EL/Gnosis RPC, CL, Keys API, private relay), so partners can spot old versions.
USER_AGENT = f'depositor-bot/{BUILD_INFO["version"]}'

_SECRET_NAMES = (
    'WALLET_PRIVATE_KEY',
    'AUCTION_BUNDLER_PRIVATE_KEY',
    'WEB3_RPC_ENDPOINTS',
    'ONCHAIN_TRANSPORT_RPC_ENDPOINTS',
    'CL_API_URLS',
    'KEYS_API_URL',
)

# All non-private env variables to the logs in main
PUBLIC_ENV_VARS = {
    'LOG_LEVEL': LOG_LEVEL,
    'HEALTHCHECK_SERVER_HOST': HEALTHCHECK_SERVER_HOST,
    'HTTP_REQUEST_TIMEOUT_CONSENSUS': HTTP_REQUEST_TIMEOUT_CONSENSUS,
    'HTTP_REQUEST_RETRY_COUNT_CONSENSUS': HTTP_REQUEST_RETRY_COUNT_CONSENSUS,
    'HTTP_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS_CONSENSUS': HTTP_REQUEST_SLEEP_BEFORE_RETRY_IN_SECONDS_CONSENSUS,
    'CONTRACT_GAS_LIMIT': CONTRACT_GAS_LIMIT,
    'GAS_ADDENDUM': GAS_ADDENDUM,
    # The paths show which source the secrets came from; the values themselves stay in PRIVATE_ENV_VARS.
    **{f'{name}_FILE': os.getenv(f'{name}_FILE', '') for name in _SECRET_NAMES},
    'LIDO_LOCATOR': LIDO_LOCATOR,
    'DEPOSIT_CONTRACT': DEPOSIT_CONTRACT,
    'CREATE_TRANSACTIONS': CREATE_TRANSACTIONS,
    'MIN_PRIORITY_FEE': MIN_PRIORITY_FEE,
    'MAX_PRIORITY_FEE': MAX_PRIORITY_FEE,
    'MAX_GAS_FEE': MAX_GAS_FEE,
    'RELAY_RPC': RELAY_RPC,
    'GAS_FEE_PERCENTILE_1': GAS_FEE_PERCENTILE_1,
    'GAS_FEE_PERCENTILE_DAYS_HISTORY_1': GAS_FEE_PERCENTILE_DAYS_HISTORY_1,
    'GAS_PRIORITY_FEE_PERCENTILE': GAS_PRIORITY_FEE_PERCENTILE,
    'MAX_BUFFERED_ETHERS': MAX_BUFFERED_ETHERS,
    'PROMETHEUS_PORT': PROMETHEUS_PORT,
    'PROMETHEUS_PREFIX': PROMETHEUS_PREFIX,
    'HEALTHCHECK_SERVER_PORT': HEALTHCHECK_SERVER_PORT,
    'MAX_CYCLE_LIFETIME_IN_SECONDS': MAX_CYCLE_LIFETIME_IN_SECONDS,
    'DEPOSIT_MODULES_WHITELIST': DEPOSIT_MODULES_WHITELIST,
    'ACCOUNT': '' if ACCOUNT is None else ACCOUNT.address,
    'ONCHAIN_TRANSPORT_ADDRESS': ONCHAIN_TRANSPORT_ADDRESS,
    'GUARDIAN_DELEGATES_CACHE_TTL': GUARDIAN_DELEGATES_CACHE_TTL,
    'BLOCKS_BETWEEN_EXECUTION': BLOCKS_BETWEEN_EXECUTION,
    'QUORUM_RETENTION_MINUTES': QUORUM_RETENTION_MINUTES,
    'DEPOSIT_TO_FIRST_HEALTHY_MODULE_ONLY': DEPOSIT_TO_FIRST_HEALTHY_MODULE_ONLY,
    'ENABLE_TOP_UP': ENABLE_TOP_UP,
    'MAX_VALIDATORS_PER_TOP_UP': MAX_VALIDATORS_PER_TOP_UP,
    'PHASE_A_INCLUDE_0X01': PHASE_A_INCLUDE_0X01,
    'DELEGATION_CONTRACT_ADDRESS': DELEGATION_CONTRACT_ADDRESS,
    'CONSOLIDATION_BUS_ADDRESS': CONSOLIDATION_BUS_ADDRESS,
    'CONSOLIDATION_BUS_DEPLOY_BLOCK': CONSOLIDATION_BUS_DEPLOY_BLOCK,
    'CONSOLIDATION_GETLOGS_CHUNK': CONSOLIDATION_GETLOGS_CHUNK,
    'ONCHAIN_TRANSPORT_GETLOGS_CHUNK': ONCHAIN_TRANSPORT_GETLOGS_CHUNK,
}

PRIVATE_ENV_VARS = {
    'WEB3_RPC_ENDPOINTS': WEB3_RPC_ENDPOINTS,
    'ONCHAIN_TRANSPORT_RPC_ENDPOINTS': ONCHAIN_TRANSPORT_RPC_ENDPOINTS,
    'WALLET_PRIVATE_KEY': WALLET_PRIVATE_KEY,
    'AUCTION_BUNDLER_PRIVATE_KEY': AUCTION_BUNDLER_PRIVATE_KEY,
    'CL_API_URLS': CL_API_URLS,
    'KEYS_API_URL': KEYS_API_URL,
}

assert not set(PRIVATE_ENV_VARS.keys()).intersection(set(PUBLIC_ENV_VARS.keys()))


def env_vars_for_log() -> dict[str, Any]:
    """All bot variables for the startup log. Secret values are masked, unset ones stay empty."""
    return masked_config(PUBLIC_ENV_VARS, PRIVATE_ENV_VARS)
