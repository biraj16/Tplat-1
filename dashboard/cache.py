"""
dashboard/cache.py

Shared state between the async event handlers and Dash callbacks.

The problem: Dash callbacks run synchronously on HTTP requests,
but our analysis events fire asynchronously on the event loop.
We need a thread-safe bridge.

Solution: A simple dict-based cache protected by a threading.Lock.
Event handlers write into it. Dash callbacks read from it.
No complex queuing needed — callbacks always want the latest state,
not a stream of historical states.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional

from analysis.max_pain import MaxPainResult
from analysis.oi_walls import OiWallsResult
from analysis.opening_range import (
    OpeningRangeResult,
    PinDistanceResult,
    UnpinSignal,
)
from analysis.iv_skew import IvSkewResult
from data.models import BuyerSignal, Candle, StructureSnapshot


@dataclass
class DashboardCache:
    """
    Latest state for every dashboard panel.
    All fields are Optional — dashboard handles None gracefully.
    """
    # Per-symbol caches
    max_pain:      Dict[str, MaxPainResult]      = field(default_factory=dict)
    oi_walls:      Dict[str, OiWallsResult]      = field(default_factory=dict)
    opening_range: Dict[str, OpeningRangeResult] = field(default_factory=dict)
    pin_distance:  Dict[str, PinDistanceResult]  = field(default_factory=dict)
    iv_skew:       Dict[str, IvSkewResult]       = field(default_factory=dict)

    # Candles per symbol per timeframe: candles[symbol][tf] = List[Candle]
    candles:       Dict[str, Dict[int, List[Candle]]] = field(default_factory=dict)

    # Live prices: ltp[symbol] = float
    ltp:           Dict[str, float] = field(default_factory=dict)

    # Unpin alerts — rolling list, max 20
    unpin_alerts:  List[UnpinSignal] = field(default_factory=list)
    MAX_ALERTS     = 20

    # Buyer signals — rolling list, max 50 (newest first)
    buyer_signals: List[BuyerSignal] = field(default_factory=list)
    MAX_BUYER_SIGNALS = 50

    # Live structure snapshots per symbol — for Buyer View tab
    structure: Dict[str, StructureSnapshot] = field(default_factory=dict)

    # Session state
    session_phase: str      = "PRE_OPEN"
    last_updated:  Optional[datetime] = None

    # Live settings reference — set by main.py before dashboard starts.
    # Dash settings callbacks mutate these objects directly; the analysis
    # modules hold the same references, so changes take effect immediately.
    settings_ref: Optional[Any] = None

    # Internal lock
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def update_max_pain(self, result: MaxPainResult) -> None:
        with self._lock:
            self.max_pain[result.underlying_symbol] = result
            self.last_updated = datetime.utcnow()

    def update_oi_walls(self, result: OiWallsResult) -> None:
        with self._lock:
            self.oi_walls[result.underlying_symbol] = result
            self.last_updated = datetime.utcnow()

    def update_opening_range(self, result: OpeningRangeResult) -> None:
        with self._lock:
            self.opening_range[result.security_id] = result
            self.last_updated = datetime.utcnow()

    def update_pin_distance(self, result: PinDistanceResult) -> None:
        with self._lock:
            self.pin_distance[result.security_id] = result
            self.last_updated = datetime.utcnow()

    def update_iv_skew(self, result: IvSkewResult) -> None:
        with self._lock:
            self.iv_skew[result.underlying_symbol] = result
            self.last_updated = datetime.utcnow()

    def update_candles(
        self, symbol: str, tf: int, candles: List[Candle]
    ) -> None:
        with self._lock:
            if symbol not in self.candles:
                self.candles[symbol] = {}
            self.candles[symbol][tf] = list(candles)

    def update_ltp(self, symbol: str, ltp: float) -> None:
        with self._lock:
            self.ltp[symbol] = ltp

    def add_unpin_alert(self, signal: UnpinSignal) -> None:
        with self._lock:
            self.unpin_alerts.insert(0, signal)
            if len(self.unpin_alerts) > self.MAX_ALERTS:
                self.unpin_alerts.pop()

    @property
    def unpin_alerts_snapshot(self) -> List[UnpinSignal]:
        """Thread-safe copy of current unpin alerts — use this in Dash callbacks."""
        with self._lock:
            return list(self.unpin_alerts)

    def add_buyer_signal(self, signal: BuyerSignal) -> None:
        """Prepend a new buyer signal. Thread-safe."""
        with self._lock:
            self.buyer_signals.insert(0, signal)
            if len(self.buyer_signals) > self.MAX_BUYER_SIGNALS:
                self.buyer_signals.pop()
            self.last_updated = datetime.utcnow()

    @property
    def buyer_signals_snapshot(self) -> List[BuyerSignal]:
        """Thread-safe copy — use in Dash callbacks."""
        with self._lock:
            return list(self.buyer_signals)

    def update_structure(self, snap: StructureSnapshot) -> None:
        """Update live structure level map for a symbol. Thread-safe."""
        with self._lock:
            self.structure[snap.symbol] = snap
            self.last_updated = datetime.utcnow()

    def get_structure(self, symbol: str) -> Optional[StructureSnapshot]:
        with self._lock:
            return self.structure.get(symbol)

    def get_snapshot(self, symbol: str) -> Dict[str, Any]:
        """Thread-safe snapshot of all data for one symbol."""
        with self._lock:
            return {
                "max_pain":      self.max_pain.get(symbol),
                "oi_walls":      self.oi_walls.get(symbol),
                "opening_range": self.opening_range.get(symbol),
                "pin_distance":  self.pin_distance.get(symbol),
                "iv_skew":       self.iv_skew.get(symbol),
                "candles":       dict(self.candles.get(symbol, {})),
                "ltp":           self.ltp.get(symbol, 0.0),
                "session_phase": self.session_phase,
                "unpin_alerts":  list(self.unpin_alerts),
                "last_updated":  self.last_updated,
            }


# Singleton cache instance shared across the whole process
cache = DashboardCache()
