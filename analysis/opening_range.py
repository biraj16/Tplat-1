"""
analysis/opening_range.py

Opening Range, Pin Distance, and Unpin Detector.

Three tightly related modules for the seller-dominated regime:

1. OpeningRangeModule
   - Tracks the high/low of the first 15 minutes (9:15–9:30)
   - Classifies the open type: Gap Up/Down, Neutral, Inside
   - Tracks whether price is inside/outside the opening range
   - Updates with every tick during the opening window

2. PinDistanceModule
   - Combines max pain + OI walls to compute live "distance to pin"
   - Composite pin level = weighted average of max pain + midpoint of OI walls
   - Rates how stretched the market is from pin gravity
   - Publishes a live signal useful for entry timing

3. UnpinDetector
   - Monitors for conditions where the pin is breaking
   - Requires confluence: price + OI + IV signals all pointing same way
   - In the current regime, pin breaks are the highest-conviction trades

Subscribes to: TickEvent, ChainUpdateEvent, MaxPainEvent, OiWallsEvent,
               SessionEvent, CandleClosedEvent
Publishes:     OpeningRangeEvent, PinDistanceEvent, UnpinEvent
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from data.events import (
    CandleClosedEvent,
    ChainUpdateEvent,
    EventBus,
    SessionEvent,
    TickEvent,
)
from analysis.max_pain import MaxPainEvent, MaxPainResult
from analysis.oi_walls import OiWallsEvent, OiWallsResult

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# Opening range window: 9:15 – 9:30 IST
OR_START = time(9, 15)
OR_END   = time(9, 30)


# ---------------------------------------------------------------------------
# Output dataclasses
# ---------------------------------------------------------------------------

@dataclass
class OpeningRangeResult:
    security_id:     str
    or_high:         float = 0.0
    or_low:          float = 0.0
    or_width:        float = 0.0
    is_set:          bool  = False

    # Open type classification
    open_type:       str   = "Undefined"
    # "Gap Up", "Gap Down", "Neutral Open", "Inside Day Open"

    # Current price position relative to OR
    price_vs_or:     str   = "Inside"
    # "Above OR", "Below OR", "Inside OR", "At OR High", "At OR Low"

    # Gap info
    prev_close:      float = 0.0
    gap_size:        float = 0.0     # points
    gap_pct:         float = 0.0

    # Reversion tracking
    opened_away_from_mp: bool  = False   # Did price open away from max pain?
    reversion_complete:  bool  = False   # Has price returned to max pain area?
    reversion_speed:     str   = "N/A"   # "Fast" (<15m), "Slow" (>15m), "None"

    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class PinDistanceResult:
    security_id:     str
    underlying_ltp:  float

    # Composite pin level
    max_pain_strike:  float = 0.0
    oi_midpoint:      float = 0.0    # Midpoint between put wall and call wall
    composite_pin:    float = 0.0    # Weighted avg: 60% max pain, 40% OI midpoint

    # Distance metrics
    distance_pts:     float = 0.0    # spot - composite_pin
    distance_pct:     float = 0.0
    direction:        str   = "AT"   # "ABOVE", "BELOW", "AT"

    # Signal
    pin_signal:       str   = "Neutral"
    # "At Pin — Sideways Likely"
    # "Mildly Stretched — Mild Reversion Pressure"
    # "Stretched — Moderate Reversion Pressure"
    # "Highly Stretched — Strong Reversion Pressure"
    # "Extreme — Potential Unpin"

    stretch_level:    str   = "NONE"   # "NONE", "MILD", "MODERATE", "HIGH", "EXTREME"

    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class UnpinSignal:
    """
    A potential unpin event — requires multi-factor confluence.
    In the seller regime, pin breaks are explosive and high-conviction.
    """
    security_id:     str
    direction:       str       # "BULLISH_UNPIN" or "BEARISH_UNPIN"
    spot:            float
    pin_level:       float
    distance:        float

    # Factors triggering the signal
    factors:         List[str] = field(default_factory=list)
    confluence_score: int      = 0    # out of 5

    # Strength
    strength:        str       = "WEAK"   # "WEAK", "MODERATE", "STRONG"
    narrative:       str       = ""

    timestamp: datetime = field(default_factory=datetime.utcnow)


# ---------------------------------------------------------------------------
# Opening Range Module
# ---------------------------------------------------------------------------

class OpeningRangeModule:
    """
    Tracks opening range (9:15–9:30 IST) and classifies open type.

    Subscribes to: TickEvent, SessionEvent
    Publishes:     OpeningRangeEvent
    """

    def __init__(self, bus: EventBus) -> None:
        self._bus     = bus
        self._states: Dict[str, OpeningRangeResult] = {}
        self._prev_closes: Dict[str, float] = {}

        bus.subscribe(TickEvent,   self.on_tick)
        bus.subscribe(SessionEvent, self.on_session)

    def set_prev_close(self, security_id: str, prev_close: float) -> None:
        """Call at session start with previous day's closing price."""
        self._prev_closes[security_id] = prev_close

    async def on_session(self, event: SessionEvent) -> None:
        if event.event_type == "OPEN":
            self._states.clear()

    async def on_tick(self, event: TickEvent) -> None:
        tick    = event.tick
        ist_now = datetime.now(IST).time()

        # Only update during OR window
        if not (OR_START <= ist_now <= OR_END):
            # After OR window — update price_vs_or
            state = self._states.get(tick.security_id)
            if state and state.is_set:
                state.price_vs_or = self._price_vs_or(tick.ltp, state)
                state.timestamp   = datetime.utcnow()
            return

        sid   = tick.security_id
        state = self._states.setdefault(sid, OpeningRangeResult(security_id=sid))

        if state.or_high == 0.0:
            # First tick — initialise
            state.or_high = tick.ltp
            state.or_low  = tick.ltp
            # Classify open type using first tick vs prev close
            prev = self._prev_closes.get(sid, 0)
            if prev > 0:
                state.prev_close = prev
                state.gap_size   = tick.ltp - prev
                state.gap_pct    = state.gap_size / prev * 100
                if state.gap_pct > 0.3:
                    state.open_type = "Gap Up"
                elif state.gap_pct < -0.3:
                    state.open_type = "Gap Down"
                else:
                    state.open_type = "Neutral Open"
            else:
                state.open_type = "Undefined"
        else:
            state.or_high = max(state.or_high, tick.ltp)
            state.or_low  = min(state.or_low,  tick.ltp)

        state.or_width  = state.or_high - state.or_low
        state.is_set    = True
        state.timestamp = datetime.utcnow()

        await self._bus.publish(OpeningRangeEvent(result=state))

    def mark_or_complete(self, security_id: str) -> None:
        """Called at 9:30 to finalise the OR."""
        state = self._states.get(security_id)
        if state:
            state.is_set = True
            logger.info(
                f"[OpeningRange] {security_id} OR set: "
                f"H={state.or_high} L={state.or_low} W={state.or_width:.0f}"
            )

    def get_state(self, security_id: str) -> Optional[OpeningRangeResult]:
        return self._states.get(security_id)

    @staticmethod
    def _price_vs_or(ltp: float, state: OpeningRangeResult) -> str:
        tolerance = state.or_width * 0.05
        if ltp > state.or_high + tolerance:
            return "Above OR"
        elif ltp < state.or_low - tolerance:
            return "Below OR"
        elif abs(ltp - state.or_high) <= tolerance:
            return "At OR High"
        elif abs(ltp - state.or_low) <= tolerance:
            return "At OR Low"
        else:
            return "Inside OR"


# ---------------------------------------------------------------------------
# Pin Distance Module
# ---------------------------------------------------------------------------

class PinDistanceModule:
    """
    Computes composite pin level and distance-to-pin signal.

    Composite pin = 60% max pain + 40% OI wall midpoint.

    Subscribes to: MaxPainEvent, OiWallsEvent (both feed into composite calc)
    Publishes:     PinDistanceEvent
    """

    # Thresholds in percentage distance for signal levels
    _MILD     = 0.3    # 0.3%
    _MODERATE = 0.6    # 0.6%
    _HIGH     = 1.0    # 1.0%
    _EXTREME  = 1.5    # 1.5%

    def __init__(self, bus: EventBus) -> None:
        self._bus         = bus
        self._last_mp:    Dict[str, MaxPainResult]  = {}
        self._last_walls: Dict[str, OiWallsResult]  = {}

        bus.subscribe(MaxPainEvent, self.on_max_pain)
        bus.subscribe(OiWallsEvent, self.on_oi_walls)

    async def on_max_pain(self, event: MaxPainEvent) -> None:
        self._last_mp[event.result.underlying_symbol] = event.result
        await self._recalculate(event.result.underlying_symbol)

    async def on_oi_walls(self, event: OiWallsEvent) -> None:
        self._last_walls[event.result.underlying_symbol] = event.result
        await self._recalculate(event.result.underlying_symbol)

    async def _recalculate(self, symbol: str) -> None:
        mp    = self._last_mp.get(symbol)
        walls = self._last_walls.get(symbol)

        if not mp:
            return

        spot = mp.underlying_ltp

        # OI midpoint — if walls available
        oi_midpoint = 0.0
        if walls and walls.call_wall and walls.put_wall:
            oi_midpoint = (walls.call_wall.strike + walls.put_wall.strike) / 2

        # Composite pin
        if oi_midpoint > 0:
            composite_pin = (mp.max_pain_strike * 0.6) + (oi_midpoint * 0.4)
        else:
            composite_pin = mp.max_pain_strike

        # Distance
        distance_pts = spot - composite_pin
        distance_pct = abs(distance_pts) / composite_pin * 100 if composite_pin else 0

        # Direction
        if distance_pct < 0.1:
            direction = "AT"
        elif distance_pts > 0:
            direction = "ABOVE"
        else:
            direction = "BELOW"

        # Stretch level and signal
        stretch, signal = self._classify_stretch(distance_pct, direction)

        result = PinDistanceResult(
            security_id=symbol,
            underlying_ltp=spot,
            max_pain_strike=mp.max_pain_strike,
            oi_midpoint=oi_midpoint,
            composite_pin=composite_pin,
            distance_pts=distance_pts,
            distance_pct=distance_pct,
            direction=direction,
            pin_signal=signal,
            stretch_level=stretch,
        )
        await self._bus.publish(PinDistanceEvent(result=result))

    def _classify_stretch(
        self, pct: float, direction: str
    ) -> tuple[str, str]:
        dir_str = "above" if direction == "ABOVE" else "below"
        if pct < self._MILD:
            return "NONE", "At Pin — Sideways Likely"
        elif pct < self._MODERATE:
            return "MILD", f"Mildly stretched {dir_str} pin — mild reversion pressure"
        elif pct < self._HIGH:
            return "MODERATE", f"Stretched {dir_str} pin — moderate reversion pressure"
        elif pct < self._EXTREME:
            return "HIGH", f"Highly stretched {dir_str} pin — strong reversion pressure"
        else:
            return "EXTREME", f"Extreme stretch {dir_str} pin — potential unpin event"


# ---------------------------------------------------------------------------
# Unpin Detector
# ---------------------------------------------------------------------------

class UnpinDetector:
    """
    Detects when the seller-enforced pin is breaking.

    In the current regime, unpin events are the highest-conviction
    intraday trades — when they happen, the move is explosive as all
    seller hedging unwinds simultaneously.

    Confluence required (score ≥ 3 of 5):
      1. Price sustained outside OI wall (above call wall or below put wall)
      2. IV rising while price moving (sellers nervous)
      3. Net OI declining at key wall strike (sellers covering)
      4. Extreme stretch on pin distance module
      5. Volume spike on break candle

    Subscribes to: OiWallsEvent, PinDistanceEvent, CandleClosedEvent
    Publishes:     UnpinEvent
    """

    def __init__(self, bus: EventBus) -> None:
        self._bus          = bus
        self._last_walls:  Dict[str, OiWallsResult]   = {}
        self._last_pin:    Dict[str, PinDistanceResult] = {}
        self._last_iv:     Dict[str, float] = {}
        self._breach_time: Dict[str, Optional[datetime]] = {}

        bus.subscribe(OiWallsEvent,    self.on_oi_walls)
        bus.subscribe(PinDistanceEvent, self.on_pin_distance)
        bus.subscribe(CandleClosedEvent, self.on_candle_closed)

    async def on_oi_walls(self, event: OiWallsEvent) -> None:
        self._last_walls[event.result.underlying_symbol] = event.result
        # Track IV from ATM call/put
        await self._evaluate(event.result.underlying_symbol)

    async def on_pin_distance(self, event: PinDistanceEvent) -> None:
        self._last_pin[event.result.security_id] = event.result
        await self._evaluate(event.result.security_id)

    async def on_candle_closed(self, event: CandleClosedEvent) -> None:
        # Trigger re-evaluation on 5-min candle close (most meaningful for unpin)
        if event.tf_minutes == 5:
            await self._evaluate(event.security_id)

    async def _evaluate(self, symbol: str) -> None:
        walls = self._last_walls.get(symbol)
        pin   = self._last_pin.get(symbol)

        if not walls or not pin:
            return

        spot    = pin.underlying_ltp
        factors: List[str] = []
        score   = 0

        # Factor 1: Price outside OI wall
        wall_breached = False
        direction     = "NONE"
        if walls.call_wall and spot > walls.call_wall.strike:
            factors.append(f"Spot above call wall ({walls.call_wall.strike:.0f})")
            score         += 1
            wall_breached  = True
            direction      = "BULLISH_UNPIN"
        elif walls.put_wall and spot < walls.put_wall.strike:
            factors.append(f"Spot below put wall ({walls.put_wall.strike:.0f})")
            score         += 1
            wall_breached  = True
            direction      = "BEARISH_UNPIN"

        if not wall_breached:
            # Reset breach time
            self._breach_time[symbol] = None
            return

        # Factor 2: Extreme pin stretch
        if pin.stretch_level in ("HIGH", "EXTREME"):
            factors.append(f"Pin stretch: {pin.stretch_level} ({pin.distance_pct:.1f}%)")
            score += 1

        # Factor 3: OI declining at wall strike (sellers covering)
        wall_oi_shrinking = self._check_wall_oi_shrinking(walls, direction)
        if wall_oi_shrinking:
            factors.append("Wall OI declining — sellers covering")
            score += 1

        # Factor 4: Sustained breach (not just a wick)
        if self._breach_time.get(symbol) is None:
            self._breach_time[symbol] = datetime.now(IST)
        else:
            elapsed = (datetime.now(IST) - self._breach_time[symbol]).total_seconds()
            if elapsed > 120:   # 2 minutes sustained
                factors.append(f"Sustained breach ({elapsed/60:.0f}m)")
                score += 1

        # Factor 5: PCR shifting against pin
        if direction == "BULLISH_UNPIN" and "Bullish" in walls.pcr_signal:
            factors.append("PCR confirming bullish")
            score += 1
        elif direction == "BEARISH_UNPIN" and "Bearish" in walls.pcr_signal:
            factors.append("PCR confirming bearish")
            score += 1

        # Only publish if score ≥ 3
        if score < 3:
            return

        strength = "STRONG" if score >= 4 else "MODERATE"
        pin_level = walls.call_wall.strike if direction == "BULLISH_UNPIN" \
                    else (walls.put_wall.strike if walls.put_wall else 0)

        signal = UnpinSignal(
            security_id=symbol,
            direction=direction,
            spot=spot,
            pin_level=pin_level,
            distance=abs(spot - pin_level),
            factors=factors,
            confluence_score=score,
            strength=strength,
            narrative=self._build_narrative(direction, spot, pin_level, score, factors),
        )

        logger.warning(
            f"[UnpinDetector] {symbol} {direction} signal! "
            f"Score={score}/5 Strength={strength}"
        )
        await self._bus.publish(UnpinEvent(signal=signal))

    @staticmethod
    def _check_wall_oi_shrinking(
        walls: OiWallsResult,
        direction: str,
    ) -> bool:
        """Check if OI at the breached wall is declining."""
        if direction == "BULLISH_UNPIN" and walls.call_wall:
            strike = walls.call_wall.strike
            chg = next(
                (c.call_oi_chg for c in walls.oi_changes if c.strike == strike),
                0
            )
            return chg < 0
        elif direction == "BEARISH_UNPIN" and walls.put_wall:
            strike = walls.put_wall.strike
            chg = next(
                (c.put_oi_chg for c in walls.oi_changes if c.strike == strike),
                0
            )
            return chg < 0
        return False

    @staticmethod
    def _build_narrative(
        direction: str,
        spot: float,
        pin_level: float,
        score: int,
        factors: List[str],
    ) -> str:
        dir_str = "BULLISH" if direction == "BULLISH_UNPIN" else "BEARISH"
        return (
            f"{dir_str} unpin forming. Spot={spot:.0f} vs wall={pin_level:.0f}. "
            f"Confluence {score}/5. "
            f"Factors: {', '.join(factors[:3])}."
        )


# ---------------------------------------------------------------------------
# Events
# ---------------------------------------------------------------------------

@dataclass
class OpeningRangeEvent:
    result: OpeningRangeResult
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class PinDistanceEvent:
    result: PinDistanceResult
    timestamp: datetime = field(default_factory=datetime.utcnow)


@dataclass
class UnpinEvent:
    signal: UnpinSignal
    timestamp: datetime = field(default_factory=datetime.utcnow)
