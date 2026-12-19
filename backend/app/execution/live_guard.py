"""There is no live order path in this release. This class exists so that any accidental wiring of a
'live' broker fails loudly instead of silently doing something."""
from __future__ import annotations

from app.core.config import LiveTradingNotSupportedError
from app.execution.interfaces import BrokerExecutionInterface


class LiveBrokerDisabled(BrokerExecutionInterface):
    def _refuse(self, *a, **k):
        raise LiveTradingNotSupportedError("Live order submission is disabled in this release (paper only).")

    submit_order = _refuse
    cancel_order = _refuse
    modify_order = _refuse
    open_positions = _refuse
