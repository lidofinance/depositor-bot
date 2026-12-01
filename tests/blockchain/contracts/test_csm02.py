"""CSM 0x02 contract wrapper: values derived from the raw contract reads."""

from unittest.mock import Mock

import pytest

from blockchain.contracts.csm02 import CSM02Contract


@pytest.mark.unit
@pytest.mark.parametrize(('limit', 'length', 'capacity'), [(10, 3, 7), (10, 10, 0), (5, 8, 0)])
def test_top_up_queue_capacity_clamped_at_zero(limit, length, capacity):
    """The queue limit can be lowered below its length; the module then counts the queue as full."""
    csm = Mock()
    csm.functions.getTopUpQueue.return_value.call.return_value = (True, limit, length, 0)
    assert CSM02Contract.get_top_up_queue_capacity(csm) == capacity
