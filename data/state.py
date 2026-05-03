"""
data/state.py

Per-instrument state manager.

Translated from AnalysisStateManager.cs — but without WPF/threading baggage.
Python's asyncio single-threaded model means we don't need ConcurrentDictionary
everywhere; regular dicts are safe within the event loop.

Each instrument gets a fully isolated InstrumentState container.
The DataEngine owns the StateManager and is the only writer.
Analysis modules are read-only consumers.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Deque, Dict, List, Optional, Set

from data.models import (
    AnalysisResult,
    AtrState,
    Candle,
    EmaState,
    IntradayIvState,
    IvSkewState,
    MarketPhase,
    MarketProfileData,
    ObvState,
    RelativeStrengthState,
    RsiState,
    TickData,
)


# ---------------------------------------------------------------------------
# Supported candle timeframes (minutes) — matches C# timeframes list
# ---------------------------------------------------------------------------

TIMEFRAMES = [1, 3, 5, 15]


# ---------------------------------------------------------------------------
# Per-instrument state container
# ---------------------------------------------------------------------------

@dataclass
class InstrumentState:
    """
    All mutable state for a single tracked instrument.

    Replaces the per-instrument entries across all ConcurrentDictionaries
    in AnalysisStateManager.cs — consolidated into one object per instrument
    for clarity and locality.
    """
    security_id:   str
    symbol:        str
    instrument_type: str    # "INDEX", "OPTION", "FUTURES"
    underlying:    str      # Parent index symbol

    # ---- Analysis result (published to dashboard) ----
    result: AnalysisResult = field(default_factory=AnalysisResult)

    # ---- Candle state per timeframe ----
    # candles[tf_minutes] = list of closed candles
    candles: Dict[int, List[Candle]] = field(default_factory=dict)

    # forming_ticks[tf_minutes] = ticks accumulating for the current open candle
    forming_ticks: Dict[int, List[TickData]] = field(default_factory=dict)

    # ---- Indicator states per timeframe ----
    price_ema:  Dict[int, EmaState] = field(default_factory=dict)
    vwap_ema:   Dict[int, EmaState] = field(default_factory=dict)
    rsi_state:  Dict[int, RsiState] = field(default_factory=dict)
    atr_state:  Dict[int, AtrState] = field(default_factory=dict)
    obv_state:  Dict[int, ObvState] = field(default_factory=dict)

    # ---- VWAP accumulator (tick-level) ----
    vwap_cumulative_pv:  float = 0.0
    vwap_cumulative_vol: int   = 0

    # ---- Recent ticks for micro-flow analysis (rolling 15s window) ----
    # Deque with maxlen keeps memory bounded
    recent_ticks: Deque[TickData] = field(
        default_factory=lambda: deque(maxlen=500)
    )

    # ---- IV state ----
    intraday_iv:    IntradayIvState  = field(default_factory=IntradayIvState)
    iv_skew:        IvSkewState      = field(default_factory=IvSkewState)
    skew_ratio_history: List[float]  = field(default_factory=list)

    # ---- Relative strength (INDEX only) ----
    rel_strength:   RelativeStrengthState = field(
        default_factory=RelativeStrengthState
    )

    # ---- Market profile ----
    # Live profile built tick-by-tick during current session
    live_profile_tpo:    Dict[float, List[str]] = field(default_factory=dict)
    live_profile_vol:    Dict[float, int]        = field(default_factory=dict)
    ib_high:             float = 0.0
    ib_low:              float = float("inf")
    ib_set:              bool  = False

    # Historical profiles (loaded from store at session start)
    historical_profiles: List[MarketProfileData] = field(default_factory=list)

    # ---- Initial balance breakout tracking ----
    ib_breakout:    bool = False
    ib_breakdown:   bool = False

    # ---- Volatility squeeze ----
    in_vol_squeeze: bool = False

    # ---- Active candlestick pattern ----
    active_pattern: Optional[object] = None   # ActivePatternState or None

    # ---- Initialised flag ----
    initialised:    bool = False

    def get_candles(self, tf_minutes: int) -> List[Candle]:
        return self.candles.get(tf_minutes, [])

    def latest_candle(self, tf_minutes: int) -> Optional[Candle]:
        candles = self.candles.get(tf_minutes, [])
        return candles[-1] if candles else None


# ---------------------------------------------------------------------------
# State manager
# ---------------------------------------------------------------------------

class StateManager:
    """
    Owns and manages all per-instrument state.

    Translated from AnalysisStateManager.cs.

    The DataEngine is the sole writer. Analysis modules and the dashboard
    are read-only consumers — they receive AnalysisResult references or
    read candle lists.
    """

    def __init__(self) -> None:
        self._instruments: Dict[str, InstrumentState] = {}
        self.current_phase: MarketPhase = MarketPhase.PRE_OPEN

        # Track which instruments have been fully initialised (backfilled)
        self._initialised: Set[str] = set()

    # ------------------------------------------------------------------
    # Instrument lifecycle
    # ------------------------------------------------------------------

    def initialise(
        self,
        security_id: str,
        symbol: str,
        instrument_type: str,
        underlying: str,
    ) -> InstrumentState:
        """
        Create and register state for a new instrument.
        Idempotent — safe to call multiple times.
        Translated from InitializeStateForInstrument() in AnalysisStateManager.cs
        """
        if security_id in self._instruments:
            return self._instruments[security_id]

        state = InstrumentState(
            security_id=security_id,
            symbol=symbol,
            instrument_type=instrument_type,
            underlying=underlying,
        )

        # Initialise per-timeframe containers
        for tf in TIMEFRAMES:
            state.candles[tf]       = []
            state.forming_ticks[tf] = []
            state.price_ema[tf]     = EmaState()
            state.vwap_ema[tf]      = EmaState()
            state.rsi_state[tf]     = RsiState()
            state.atr_state[tf]     = AtrState()
            state.obv_state[tf]     = ObvState()

        # Wire up result metadata
        state.result.security_id      = security_id
        state.result.symbol           = symbol
        state.result.instrument_group = instrument_type
        state.result.underlying_group = underlying

        self._instruments[security_id] = state
        self._initialised.add(security_id)

        return state

    def is_initialised(self, security_id: str) -> bool:
        return security_id in self._initialised

    # ------------------------------------------------------------------
    # Accessors
    # ------------------------------------------------------------------

    def get(self, security_id: str) -> Optional[InstrumentState]:
        return self._instruments.get(security_id)

    def get_or_raise(self, security_id: str) -> InstrumentState:
        state = self._instruments.get(security_id)
        if state is None:
            raise KeyError(f"No state for security_id={security_id!r}")
        return state

    def all_states(self) -> List[InstrumentState]:
        return list(self._instruments.values())

    def index_states(self) -> List[InstrumentState]:
        return [s for s in self._instruments.values() if s.instrument_type == "INDEX"]

    # ------------------------------------------------------------------
    # Session reset
    # ------------------------------------------------------------------

    def reset_intraday(self, security_id: str) -> None:
        """
        Reset intraday accumulators at session start.
        Indicator EMA states are NOT reset — they are warm-started
        from persisted state (IndicatorStateService equivalent).
        """
        state = self.get(security_id)
        if not state:
            return

        for tf in TIMEFRAMES:
            state.candles[tf].clear()
            state.forming_ticks[tf].clear()

        state.vwap_cumulative_pv  = 0.0
        state.vwap_cumulative_vol = 0
        state.recent_ticks.clear()
        state.intraday_iv         = IntradayIvState()
        state.live_profile_tpo.clear()
        state.live_profile_vol.clear()
        state.ib_high             = 0.0
        state.ib_low              = float("inf")
        state.ib_set              = False
        state.ib_breakout         = False
        state.ib_breakdown        = False
        state.in_vol_squeeze      = False
        state.active_pattern      = None
