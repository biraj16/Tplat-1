"""
adapters/base.py

Abstract broker adapter interface.

Every broker (Dhan, Fyers, Upstox, etc.) implements this interface.
The data engine and analysis engine never see broker-specific code —
they only interact with this interface and the normalised models it produces.

Design principle: add a new broker = add one file in adapters/.
Nothing else changes.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Callable, List, Optional

from data.models import (
    OptionChainSnapshot,
    Tick,
    OiUpdate,
)


# ---------------------------------------------------------------------------
# Callback type aliases — for clarity at call sites
# ---------------------------------------------------------------------------

OnTickCallback    = Callable[[Tick], None]
OnOiCallback      = Callable[[OiUpdate], None]
OnConnectCallback = Callable[[], None]
OnErrorCallback   = Callable[[Exception], None]


# ---------------------------------------------------------------------------
# Abstract adapter
# ---------------------------------------------------------------------------

class BrokerAdapter(ABC):
    """
    Abstract base class for all broker adapters.

    Lifecycle:
        1. Instantiate with credentials
        2. Register callbacks (on_tick, on_oi_update, etc.)
        3. Call connect() — starts WebSocket
        4. Call subscribe_ticks() for instruments
        5. Call get_option_chain() / get_expiry_list() for REST data
        6. Call disconnect() on shutdown

    All data returned is in normalised internal model format.
    No broker-specific types leak beyond the adapter boundary.
    """

    def __init__(self) -> None:
        self._on_tick:       Optional[OnTickCallback]    = None
        self._on_oi_update:  Optional[OnOiCallback]      = None
        self._on_connect:    Optional[OnConnectCallback] = None
        self._on_error:      Optional[OnErrorCallback]   = None

    # ------------------------------------------------------------------
    # Callback registration
    # ------------------------------------------------------------------

    def on_tick(self, callback: OnTickCallback) -> None:
        """Register callback for live tick updates (LTP, OHLCV, volume)."""
        self._on_tick = callback

    def on_oi_update(self, callback: OnOiCallback) -> None:
        """Register callback for OI updates from WebSocket."""
        self._on_oi_update = callback

    def on_connect(self, callback: OnConnectCallback) -> None:
        """Register callback fired when WebSocket connects successfully."""
        self._on_connect = callback

    def on_error(self, callback: OnErrorCallback) -> None:
        """Register callback fired on WebSocket or API errors."""
        self._on_error = callback

    # ------------------------------------------------------------------
    # Connection management
    # ------------------------------------------------------------------

    @abstractmethod
    async def connect(self) -> None:
        """
        Establish WebSocket connection.
        Must call self._on_connect() when connected.
        """

    @abstractmethod
    async def disconnect(self) -> None:
        """Close WebSocket connection cleanly."""

    # ------------------------------------------------------------------
    # WebSocket subscriptions
    # ------------------------------------------------------------------

    @abstractmethod
    async def subscribe_ticks(self, security_ids: List[str]) -> None:
        """
        Subscribe to live tick feed for a list of security IDs.
        Ticks are delivered via the on_tick callback.

        Called dynamically as the ATM window slides — the adapter must
        handle incremental adds efficiently (not reconnect from scratch).
        """

    @abstractmethod
    async def unsubscribe_ticks(self, security_ids: List[str]) -> None:
        """
        Unsubscribe from tick feed for a list of security IDs.
        Called when strikes move out of the ATM window.
        """

    # ------------------------------------------------------------------
    # REST data
    # ------------------------------------------------------------------

    @abstractmethod
    async def get_option_chain(
        self,
        underlying_symbol: str,
        expiry: str,
    ) -> Optional[OptionChainSnapshot]:
        """
        Fetch full option chain for the given underlying and expiry.
        Returns a normalised OptionChainSnapshot or None on failure.

        Called on a polling interval (typically every 15 seconds).
        """

    @abstractmethod
    async def get_expiry_list(
        self,
        underlying_symbol: str,
    ) -> List[str]:
        """
        Fetch list of available expiry dates for the underlying.
        Returns list of date strings e.g. ["2025-01-16", "2025-01-23", ...]
        """

    @abstractmethod
    async def get_quote(
        self,
        security_id: str,
    ) -> Optional[Tick]:
        """
        Fetch a single quote snapshot via REST.
        Used for initialising state on startup before WebSocket connects.
        """

    # ------------------------------------------------------------------
    # Broker metadata
    # ------------------------------------------------------------------

    @property
    @abstractmethod
    def name(self) -> str:
        """Human-readable broker name e.g. 'Dhan', 'Fyers'"""

    @property
    @abstractmethod
    def max_ws_subscriptions(self) -> int:
        """
        Maximum number of instruments per WebSocket connection.
        Used by the subscription manager to stay within broker limits.
        Dhan = 100, Fyers = 200, Upstox = 100
        """
