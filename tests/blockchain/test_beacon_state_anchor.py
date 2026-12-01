from unittest.mock import MagicMock

import pytest

from blockchain.beacon_state.constants import FAR_FUTURE_EPOCH
from blockchain.beacon_state.proofs import build_beacon_block_header
from blockchain.beacon_state.state import load_raw_beacon_state


def _sources(fixtures, parent_beacon_block_root: bytes):
    slot, proposer_index, parent_root, state_root, body_root = fixtures['beacon_block_header']
    w3 = MagicMock()
    w3.eth.get_block.return_value = {
        'parentBeaconBlockRoot': parent_beacon_block_root,
        'timestamp': 0,
        'number': 100,
        'hash': b'\x0b' * 32,
    }
    cl = MagicMock()
    cl.get_block_header.return_value = {
        'slot': str(slot),
        'proposer_index': str(proposer_index),
        'parent_root': '0x' + parent_root.hex(),
        'state_root': '0x' + state_root.hex(),
        'body_root': '0x' + body_root.hex(),
    }
    cl.get_gloas_fork_epoch.return_value = FAR_FUTURE_EPOCH
    cl.get_beacon_state_ssz.return_value = fixtures['beacon_state_ssz']
    return w3, cl


def _block_root(fixtures) -> bytes:
    return bytes(build_beacon_block_header(fixtures['spec'], fixtures['beacon_block_header']).hash_tree_root())


@pytest.mark.unit
def test_state_anchored_to_execution_block(top_up_proof_fixtures):
    root = _block_root(top_up_proof_fixtures)
    raw = load_raw_beacon_state(*_sources(top_up_proof_fixtures, root))
    assert raw.parent_beacon_block_root == root
    assert (raw.execution_block_number, raw.execution_block_hash) == (100, b'\x0b' * 32)


@pytest.mark.unit
def test_header_from_another_block_rejected(top_up_proof_fixtures):
    # The CL answers with a consistent header and state, but not the ones the execution block points to.
    other_root = bytes(32)
    w3, cl = _sources(top_up_proof_fixtures, other_root)
    with pytest.raises(ValueError, match='beacon_block_root mismatch'):
        load_raw_beacon_state(w3, cl)
    cl.get_beacon_state_ssz.assert_not_called()
