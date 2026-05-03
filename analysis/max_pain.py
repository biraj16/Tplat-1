"""
analysis/max_pain.py

Real-time Max Pain tracker.

Max pain = the strike price at which the total value of all
outstanding options (calls + puts) is minimised at expiry.
This is the strike where option sellers collectively lose the least —
and in the current seller-dominated regime, it acts as strong
intraday gravitational pull.

Key difference from traditional max pain:
  - Not calculated once at day start
  - Recalculated on EVERY chain poll (every 15 seconds)
  - Tracks how max pain migrates through the session
  - Distance-to-pin is published as a live signal

Subscribes to: ChainUpdateEvent
Publishes:     MaxPainResult via EventBus (AnalysisResultEvent-style)
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional

from data.events import ChainUpdateEvent, EventBus
from data.models import OptionChainSnapshot, OptionChainRow

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Output dataclass
# ---------------------------------------------------------------------------

@dataclass
class MaxPainResult:
    """
    Full max pain analysis result — published after every chain update.
    """
    underlying_symbol:    str
    underlying_ltp:       float
    expiry:               str
    timestamp:            datetime

    # Core output
    max_pain_strike:      float = 0.0
    distance_to_pin:      float = 0.0       # Points: spot - max_pain
    distance_pct:         float = 0.0       # % distance from max pain
    direction:            str   = "AT"      # "ABOVE", "BELOW", "AT"

    # Pain values at each strike (for charting)
    strike_pain:          Dict[float, float] = field(default_factory=dict)

    # Migration tracking
    previous_max_pain:    Optional[float] = None
    migration_direction:  str = "STABLE"    # "UP", "DOWN", "STABLE"

    # Regime context
    pin_strength:         str = "MODERATE"  # "STRONG", "MODERATE", "WEAK"
    narrative:            str = ""


# ---------------------------------------------------------------------------
# Max Pain module
# ---------------------------------------------------------------------------

class MaxPainModule:
    """
    Calculates real-time max pain from live option chain data.

    Algorithm (same for all strikes):
        pain_at_strike_K = Σ (calls) max(0, K - strike) * OI
                         + Σ (puts)  max(0, strike - K) * OI

    The strike with minimum total pain = max pain strike.
    """

    def __init__(self, bus: EventBus) -> None:
        self._bus = bus
        # Per-symbol history for migration tracking
        self._previous: Dict[str, float] = {}
        self._history:  Dict[str, List[float]] = {}   # rolling last 10 values
        self._max_history = 10

        # Register on bus
        bus.subscribe(ChainUpdateEvent, self.on_chain_update)

    async def on_chain_update(self, event: ChainUpdateEvent) -> None:
        """Triggered every 15 seconds when a new chain snapshot arrives."""
        result = self.calculate(event.snapshot)
        if result:
            logger.debug(
                f"[MaxPain] {result.underlying_symbol} "
                f"MP={result.max_pain_strike} "
                f"LTP={result.underlying_ltp} "
                f"Dist={result.distance_to_pin:+.0f} ({result.direction})"
            )
            # Publish to bus for dashboard consumption
            await self._bus.publish(MaxPainEvent(result=result))

    def calculate(
        self,
        snapshot: OptionChainSnapshot,
    ) -> Optional[MaxPainResult]:
        """
        Core max pain calculation from an option chain snapshot.
        Returns None if chain is empty or OI is all zero.
        """
        rows = snapshot.rows
        if not rows:
            return None

        strikes = [r.strike_price for r in rows]

        # Calculate total pain value at each strike
        strike_pain: Dict[float, float] = {}
        for test_strike in strikes:
            total_pain = 0.0
            for row in rows:
                s = row.strike_price
                # Call pain: how much do call holders lose if expiry = test_strike?
                # Call holders lose when test_strike < strike (OTM calls expire worthless)
                call_pain = max(0.0, test_strike - s) * row.call.oi
                # Put holders lose when test_strike > strike (OTM puts expire worthless)
                put_pain  = max(0.0, s - test_strike) * row.put.oi
                total_pain += call_pain + put_pain

            strike_pain[test_strike] = total_pain

        if not strike_pain or all(v == 0 for v in strike_pain.values()):
            return None

        # Max pain = strike with minimum total pain
        max_pain_strike = min(strike_pain, key=lambda k: strike_pain[k])
        spot = snapshot.underlying_ltp
        distance = spot - max_pain_strike
        distance_pct = (distance / max_pain_strike * 100) if max_pain_strike else 0.0

        # Direction
        if abs(distance) <= snapshot.underlying_ltp * 0.001:
            direction = "AT"
        elif distance > 0:
            direction = "ABOVE"
        else:
            direction = "BELOW"

        # Migration tracking
        sym = snapshot.underlying_symbol
        previous = self._previous.get(sym)
        migration = "STABLE"
        if previous is not None:
            if max_pain_strike > previous:
                migration = "UP"
            elif max_pain_strike < previous:
                migration = "DOWN"

        # Update history
        history = self._history.setdefault(sym, [])
        history.append(max_pain_strike)
        if len(history) > self._max_history:
            history.pop(0)
        self._previous[sym] = max_pain_strike

        # Pin strength — based on pain differential between MP and nearest strikes
        pin_strength = self._calculate_pin_strength(
            max_pain_strike, strike_pain, rows
        )

        result = MaxPainResult(
            underlying_symbol=snapshot.underlying_symbol,
            underlying_ltp=spot,
            expiry=snapshot.expiry,
            timestamp=snapshot.timestamp,
            max_pain_strike=max_pain_strike,
            distance_to_pin=distance,
            distance_pct=distance_pct,
            direction=direction,
            strike_pain=strike_pain,
            previous_max_pain=previous,
            migration_direction=migration,
            pin_strength=pin_strength,
            narrative=self._build_narrative(
                max_pain_strike, spot, distance, direction,
                migration, pin_strength
            ),
        )
        return result

    def get_history(self, symbol: str) -> List[float]:
        """Return max pain migration history for charting."""
        return self._history.get(symbol, [])

    @staticmethod
    def _calculate_pin_strength(
        mp_strike: float,
        strike_pain: Dict[float, float],
        rows: List[OptionChainRow],
    ) -> str:
        """
        Assess pin strength by comparing total OI at and around MP strike.
        High combined OI at MP = stronger seller interest = stronger pin.
        """
        if not rows:
            return "WEAK"

        mp_row = next((r for r in rows if r.strike_price == mp_strike), None)
        if not mp_row:
            return "MODERATE"

        mp_combined_oi = mp_row.call.oi + mp_row.put.oi
        avg_oi = sum(r.call.oi + r.put.oi for r in rows) / len(rows)

        if avg_oi == 0:
            return "MODERATE"

        ratio = mp_combined_oi / avg_oi
        if ratio >= 2.0:
            return "STRONG"
        elif ratio >= 1.2:
            return "MODERATE"
        else:
            return "WEAK"

    @staticmethod
    def _build_narrative(
        mp: float,
        spot: float,
        distance: float,
        direction: str,
        migration: str,
        strength: str,
    ) -> str:
        dist_str = f"{abs(distance):.0f} pts"
        if direction == "AT":
            return (
                f"Spot is AT max pain ({mp:.0f}). "
                f"{strength} pin — sellers in full control."
            )
        elif direction == "ABOVE":
            return (
                f"Spot is {dist_str} ABOVE max pain ({mp:.0f}). "
                f"Expect pull-down pressure. Pin {strength.lower()}. "
                f"Max pain migrating {migration.lower()}."
            )
        else:
            return (
                f"Spot is {dist_str} BELOW max pain ({mp:.0f}). "
                f"Expect recovery pressure. Pin {strength.lower()}. "
                f"Max pain migrating {migration.lower()}."
            )


# ---------------------------------------------------------------------------
# Max pain event (published to bus for dashboard)
# ---------------------------------------------------------------------------

@dataclass
class MaxPainEvent:
    result: MaxPainResult
    timestamp: datetime = field(default_factory=datetime.utcnow)
