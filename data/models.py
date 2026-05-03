"""
data/models.py

Normalised internal data models for the trading platform.
Translated faithfully from TradingConsole.Core and TradingConsole.DhanApi.

These models are broker-agnostic. Every broker adapter translates its
own response format into these structures before publishing to the data engine.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Dict, List, Optional


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------

class OptionState(Enum):
    ITM = "ITM"
    OTM = "OTM"
    ATM = "ATM"


class MarketPhase(Enum):
    PRE_OPEN       = "PreOpen"
    OPENING        = "Opening"        # 9:15–9:45 — de-weighted signals
    NORMAL         = "Normal"         # 9:45–14:00
    LATE_EXPANSION = "LateExpansion"  # 14:00–15:00 — seller gamma risk peaks
    CLOSING        = "Closing"        # 15:00–15:30


class MarketThesis(Enum):
    # Bullish
    BULLISH_TREND_CONTINUATION    = "Bullish Trend Continuation"
    BULLISH_REVERSAL_AT_SUPPORT   = "Bullish Reversal At Support"
    BULLISH_BREAKOUT_ATTEMPT      = "Bullish Breakout Attempt"
    # Bearish
    BEARISH_TREND_CONTINUATION    = "Bearish Trend Continuation"
    BEARISH_REVERSAL_AT_RESISTANCE = "Bearish Reversal At Resistance"
    BEARISH_BREAKDOWN_ATTEMPT     = "Bearish Breakdown Attempt"
    # Neutral
    BALANCING_RANGE_BOUND         = "Balancing Range Bound"
    HIGH_VOLATILITY_CHOPPY        = "High Volatility Choppy"
    INDETERMINATE                 = "Indeterminate"


class DominantPlayer(Enum):
    BUYERS       = "Buyers"
    SELLERS      = "Sellers"
    BALANCE      = "Balance"
    INDETERMINATE = "Indeterminate"


class MarketRegime(Enum):
    TRENDING     = "Trending"
    RANGING      = "Ranging"
    VOLATILE     = "Volatile"
    BREAKOUT     = "Breakout"


# ---------------------------------------------------------------------------
# Greeks
# ---------------------------------------------------------------------------

@dataclass
class Greeks:
    """
    Option Greeks — translated from TradingConsole.DhanApi/Models/OptionChainModels.cs
    """
    delta: float = 0.0
    gamma: float = 0.0
    theta: float = 0.0
    vega:  float = 0.0


# ---------------------------------------------------------------------------
# Option chain models
# ---------------------------------------------------------------------------

@dataclass
class OptionDetails:
    """
    Single option contract details (CE or PE side of a strike).
    Translated from OptionDetails in TradingConsole.Core/Models/OptionChainRow.cs
    and OptionData in TradingConsole.DhanApi/Models/OptionChainModels.cs
    """
    security_id:        str   = ""
    ltp:                float = 0.0
    previous_close:     float = 0.0
    iv:                 float = 0.0
    oi:                 int   = 0
    previous_oi:        int   = 0
    volume:             int   = 0
    greeks:             Greeks = field(default_factory=Greeks)

    @property
    def ltp_change(self) -> float:
        return self.ltp - self.previous_close

    @property
    def ltp_change_pct(self) -> float:
        if self.previous_close == 0:
            return 0.0
        return self.ltp_change / self.previous_close

    @property
    def oi_change(self) -> int:
        return self.oi - self.previous_oi

    @property
    def oi_change_pct(self) -> float:
        if self.previous_oi == 0:
            return 0.0
        return self.oi_change / self.previous_oi

    # Convenience accessors for greeks at top level
    @property
    def delta(self) -> float:
        return self.greeks.delta

    @property
    def gamma(self) -> float:
        return self.greeks.gamma

    @property
    def theta(self) -> float:
        return self.greeks.theta

    @property
    def vega(self) -> float:
        return self.greeks.vega


@dataclass
class OptionChainRow:
    """
    One row in the option chain — a strike price with its CE and PE details.
    Translated from TradingConsole.Core/Models/OptionChainRow.cs
    """
    strike_price: float
    call:         OptionDetails = field(default_factory=OptionDetails)
    put:          OptionDetails = field(default_factory=OptionDetails)
    is_atm:       bool          = False
    call_state:   OptionState   = OptionState.OTM
    put_state:    OptionState   = OptionState.OTM


@dataclass
class OptionChainSnapshot:
    """
    Full option chain snapshot from a REST poll.
    Normalised from DhanApi OptionChainResponse.
    """
    underlying_symbol:  str
    underlying_ltp:     float
    expiry:             str
    timestamp:          datetime
    rows:               List[OptionChainRow] = field(default_factory=list)

    def get_atm_row(self) -> Optional[OptionChainRow]:
        return next((r for r in self.rows if r.is_atm), None)

    def get_row(self, strike: float) -> Optional[OptionChainRow]:
        return next((r for r in self.rows if r.strike_price == strike), None)


# ---------------------------------------------------------------------------
# Live instrument / tick models
# ---------------------------------------------------------------------------

@dataclass
class Tick:
    """
    Normalised WebSocket tick.
    Translated from TickerPacket / QuotePacket in
    TradingConsole.DhanApi/Models/WebSocketModels.cs
    """
    security_id:         str
    ltp:                 float
    open:                float = 0.0
    high:                float = 0.0
    low:                 float = 0.0
    close:               float = 0.0          # Previous day close
    volume:              int   = 0
    last_traded_qty:     int   = 0
    avg_trade_price:     float = 0.0
    total_buy_qty:       int   = 0
    total_sell_qty:      int   = 0
    timestamp:           datetime = field(default_factory=datetime.utcnow)

    @property
    def change(self) -> float:
        return self.ltp - self.close if self.close else 0.0

    @property
    def change_pct(self) -> float:
        return self.change / self.close if self.close else 0.0


@dataclass
class OiUpdate:
    """
    OI update from WebSocket.
    Translated from OiPacket in TradingConsole.DhanApi/Models/OiPacket.cs
    """
    security_id:   str
    open_interest: int
    timestamp:     datetime = field(default_factory=datetime.utcnow)


# ---------------------------------------------------------------------------
# Candle (OHLCV + derived)
# ---------------------------------------------------------------------------

@dataclass
class Candle:
    """
    A single OHLCV candlestick with derived fields.
    Translated from Candle in TradingConsole.Wpf/Services/AnalysisDataModels.cs
    """
    timestamp:          datetime
    open:               float
    high:               float
    low:                float
    close:              float
    volume:             int   = 0
    open_interest:      int   = 0
    vwap:               float = 0.0
    anchored_vwap:      float = 0.0
    security_id:        str   = ""
    timeframe_minutes:  int   = 1

    # Internal VWAP accumulators — not for external use
    _cumulative_pv:     float = field(default=0.0, repr=False)
    _cumulative_vol:    int   = field(default=0,   repr=False)

    def __str__(self) -> str:
        return (
            f"T:{self.timestamp:%H:%M} "
            f"O:{self.open} H:{self.high} L:{self.low} C:{self.close} "
            f"V:{self.volume}"
        )


@dataclass
class TickData:
    """
    Individual tick for micro-flow analysis within a forming candle.
    Translated from TickData struct in AnalysisStateManager.cs
    """
    price:     float
    volume:    int
    timestamp: datetime = field(default_factory=datetime.utcnow)


# ---------------------------------------------------------------------------
# Market Profile
# ---------------------------------------------------------------------------

@dataclass
class TpoInfo:
    """
    TPO-derived levels: POC, VAH, VAL.
    Translated from TpoInfo in TradingConsole.Core/Models/MarketProfileCore.cs
    """
    point_of_control: float = 0.0
    value_area_high:  float = 0.0
    value_area_low:   float = 0.0


@dataclass
class VolumeProfileInfo:
    """
    Volume Profile POC.
    Translated from VolumeProfileInfo in TradingConsole.Core/Models/MarketProfileCore.cs
    """
    volume_poc: float = 0.0


@dataclass
class MarketProfileData:
    """
    Serialisable snapshot of a single day's market profile.
    Translated from MarketProfileData in TradingConsole.Core/Models/MarketProfileCore.cs
    """
    date:               datetime
    tpo:                TpoInfo           = field(default_factory=TpoInfo)
    volume_profile:     VolumeProfileInfo = field(default_factory=VolumeProfileInfo)
    tpo_counts:         Optional[Dict[float, int]]  = None   # None when pruned
    volume_levels:      Optional[Dict[float, int]]  = None   # None when pruned


# ---------------------------------------------------------------------------
# Indicator states (used by IndicatorService)
# ---------------------------------------------------------------------------

@dataclass
class EmaState:
    """Translated from EmaState in AnalysisDataModels.cs"""
    short_ema: float = 0.0
    long_ema:  float = 0.0


@dataclass
class RsiState:
    """Translated from RsiState in AnalysisDataModels.cs"""
    avg_gain:   float        = 0.0
    avg_loss:   float        = 0.0
    rsi_values: List[float]  = field(default_factory=list)


@dataclass
class AtrState:
    """Translated from AtrState in AnalysisDataModels.cs"""
    current_atr: float       = 0.0
    atr_values:  List[float] = field(default_factory=list)


@dataclass
class ObvState:
    """Translated from ObvState in AnalysisDataModels.cs"""
    current_obv: float       = 0.0
    obv_values:  List[float] = field(default_factory=list)
    moving_avg:  float       = 0.0


@dataclass
class IvSkewState:
    """Translated from IvSkewState in AnalysisDataModels.cs"""
    atm_call_iv_history:  List[float] = field(default_factory=list)
    atm_put_iv_history:   List[float] = field(default_factory=list)
    otm_call_iv_history:  List[float] = field(default_factory=list)
    otm_put_iv_history:   List[float] = field(default_factory=list)
    put_skew_slope:       List[float] = field(default_factory=list)
    call_skew_slope:      List[float] = field(default_factory=list)


@dataclass
class IntradayIvState:
    """Translated from IntradayIvState in AnalysisDataModels.cs"""
    day_high_iv:       float       = 0.0
    day_low_iv:        float       = float("inf")
    iv_percentile_history: List[float] = field(default_factory=list)
    iv_history:        List[float] = field(default_factory=list)


@dataclass
class RelativeStrengthState:
    """Translated from RelativeStrengthState in AnalysisDataModels.cs"""
    basis_delta_history:    List[float] = field(default_factory=list)
    options_delta_history:  List[float] = field(default_factory=list)
    institutional_intent:   str         = "Neutral"


# ---------------------------------------------------------------------------
# Persisted indicator state (cross-session)
# ---------------------------------------------------------------------------

@dataclass
class IndicatorState:
    """
    Persisted indicator state for warm-starting EMAs/RSI/ATR at session open.
    Translated from IndicatorState in TradingConsole.Core/Models/IndicatorState.cs
    Key format: "{security_id}_{timeframe_minutes}" e.g. "2885_5"
    """
    last_price_short_ema: float = 0.0
    last_price_long_ema:  float = 0.0
    last_vwap_short_ema:  float = 0.0
    last_vwap_long_ema:   float = 0.0
    last_rsi_avg_gain:    float = 0.0
    last_rsi_avg_loss:    float = 0.0
    last_atr:             float = 0.0
    last_obv:             float = 0.0
    last_obv_ma:          float = 0.0


# ---------------------------------------------------------------------------
# Signal driver (for thesis synthesis)
# ---------------------------------------------------------------------------

@dataclass
class SignalDriver:
    """
    A named, weighted signal driver for thesis synthesis.
    Translated from SignalDriver in TradingConsole.Core/Models/AppSettings.cs
    """
    name:       str
    weight:     int
    is_enabled: bool = True


# ---------------------------------------------------------------------------
# Active pattern state
# ---------------------------------------------------------------------------

@dataclass
class ActivePatternState:
    """Translated from ActivePatternState in AnalysisDataModels.cs"""
    pattern_name:        str
    confirmation_time:   datetime
    invalidation_level:  float
    is_bullish:          bool


# ---------------------------------------------------------------------------
# Analysis result
# ---------------------------------------------------------------------------

@dataclass
class SignalStability:
    """Tracks when a signal last changed — preserves the 'stability' UX from C#"""
    last_changed: datetime = field(default_factory=datetime.utcnow)

    def label(self) -> str:
        elapsed = datetime.utcnow() - self.last_changed
        secs = elapsed.total_seconds()
        if secs < 60:
            return "(Just Flipped)"
        if secs < 3600:
            return f"(Stable {int(secs // 60)}m)"
        return f"(Stable {int(secs // 3600)}h)"


@dataclass
class AnalysisResult:
    """
    Full analysis result for one instrument.
    Translated from TradingConsole.Wpf/ViewModels/AnalysisResult.cs

    WPF INotifyPropertyChanged bindings are replaced by plain Python fields.
    The dashboard layer reads these directly.
    """
    security_id:         str   = ""
    symbol:              str   = ""
    instrument_group:    str   = ""   # "INDEX" or "OPTION" etc.
    underlying_group:    str   = ""

    # Price
    ltp:                 float = 0.0
    price_change:        float = 0.0
    price_change_pct:    float = 0.0
    vwap:                float = 0.0
    anchored_vwap:       float = 0.0
    vwap_upper_band:     float = 0.0
    vwap_lower_band:     float = 0.0

    # Volume
    current_volume:      int   = 0
    avg_volume:          int   = 0

    # IV
    current_iv:          float = 0.0
    avg_iv:              float = 0.0
    iv_signal:           str   = "N/A"

    # ATR
    atr_1min:            float = 0.0
    atr_5min:            float = 0.0
    atr_signal_5min:     str   = "N/A"

    # RSI
    rsi_1min:            float = 0.0
    rsi_5min:            float = 0.0
    rsi_signal_1min:     str   = "N/A"
    rsi_signal_5min:     str   = "N/A"

    # OBV
    obv_1min:            float = 0.0
    obv_5min:            float = 0.0
    obv_div_1min:        str   = "N/A"
    obv_div_5min:        str   = "N/A"

    # Signals
    volume_signal:       str   = "Neutral"
    oi_signal:           str   = "N/A"
    micro_flow_signal:   str   = "Building..."
    price_vs_vwap:       str   = "Neutral"
    price_vs_close:      str   = "Neutral"
    day_range_signal:    str   = "Neutral"
    vwap_band_signal:    str   = "Neutral"
    open_type_signal:    str   = "N/A"

    # EMA signals — multi-timeframe
    ema_signal_1min:     str   = "N/A"
    ema_signal_5min:     str   = "N/A"
    ema_signal_15min:    str   = "N/A"
    vwap_ema_1min:       str   = "N/A"
    vwap_ema_5min:       str   = "N/A"
    vwap_ema_15min:      str   = "N/A"

    # Candlestick patterns
    candle_signal_1min:  str   = "N/A"
    candle_signal_5min:  str   = "N/A"

    # Market profile
    market_profile_signal: str = "N/A"
    initial_balance_signal: str = "N/A"

    # Market regime + thesis
    market_regime:       MarketRegime  = MarketRegime.RANGING
    market_thesis:       MarketThesis  = MarketThesis.INDETERMINATE
    dominant_player:     DominantPlayer = DominantPlayer.INDETERMINATE
    conviction_score:    int           = 0
    primary_signal:      str           = "Initializing"
    final_trade_signal:  str           = "N/A"
    market_narrative:    str           = ""
    active_thesis:       str           = "Neutral"
    active_thesis_entry: float         = 0.0

    # GEX
    net_gex:             float = 0.0
    max_gex_level:       float = 0.0
    gex_flip_point:      float = 0.0

    # Thesis drivers
    bullish_drivers:     List[str] = field(default_factory=list)
    bearish_drivers:     List[str] = field(default_factory=list)

    # Signal stability tracking (maps signal field name → stability tracker)
    _stability:          Dict[str, SignalStability] = field(
        default_factory=dict, repr=False
    )

    def set_signal(self, field_name: str, value: str) -> None:
        """
        Update a signal field and record the change time for stability display.
        Equivalent to SetSignalProperty<T> in AnalysisResult.cs
        """
        if getattr(self, field_name, None) != value:
            setattr(self, field_name, value)
            self._stability[field_name] = SignalStability()

    def stability_label(self, field_name: str) -> str:
        tracker = self._stability.get(field_name)
        return tracker.label() if tracker else "(Initial)"

    @property
    def key_signal_drivers(self) -> List[str]:
        return self.bullish_drivers + self.bearish_drivers


# ---------------------------------------------------------------------------
# Buyer strategy models — StructureEngine / GammaTrap / ChopBreakout
# ---------------------------------------------------------------------------

class StructureLevelType(Enum):
    """Classification of a structural price level."""
    # Prior session levels (loaded from SQLite at open)
    PREV_DAY_HIGH    = "PDH"
    PREV_DAY_LOW     = "PDL"
    PREV_DAY_CLOSE   = "PDC"
    PREV_SESSION_VAH = "Prev VAH"   # Value Area High from prior Market Profile
    PREV_SESSION_VAL = "Prev VAL"
    PREV_SESSION_POC = "Prev POC"
    # Intraday levels (computed live from candles)
    OR_HIGH          = "OR High"    # Opening Range high (9:15–9:45)
    OR_LOW           = "OR Low"
    SWING_HIGH       = "Swing High" # 3m / 15m swing pivot
    SWING_LOW        = "Swing Low"
    CONSOL_HIGH      = "Chop High"  # Top of consolidation zone
    CONSOL_LOW       = "Chop Low"
    # OI-derived (context only — not entry triggers)
    CALL_WALL        = "Call Wall"
    PUT_WALL         = "Put Wall"


@dataclass
class StructureLevel:
    """
    A single named price level that StructureEngine tracks.
    Levels from previous session are loaded at startup; intraday levels
    are detected and updated in real-time as candles close.
    """
    level_type:  StructureLevelType
    price:       float
    timeframe:   int                  = 0       # 0 = session-level, else tf minutes
    formed_at:   Optional[datetime]   = None    # When the level was identified
    strength:    int                  = 1       # 1–3: how many touches confirmed it
    is_broken:   bool                 = False   # True once cleanly breached

    @property
    def label(self) -> str:
        return f"{self.level_type.value} @ {self.price:.0f}"


@dataclass
class StructureSnapshot:
    """
    Complete live level map for one instrument, published after every update.
    Consumers (GammaTrapDetector, ChopBreakoutDetector, Dashboard) read from this.
    """
    security_id:     str
    symbol:          str
    timestamp:       datetime
    levels:          List[StructureLevel]      = field(default_factory=list)
    # 15m trend direction: +1 bullish, -1 bearish, 0 neutral
    trend_15m:       int                       = 0
    # Current session chop zone (None if market is trending)
    chop_high:       Optional[float]           = None
    chop_low:        Optional[float]           = None
    chop_candle_count: int                     = 0

    def levels_near(self, price: float, tolerance_pts: float = 30.0) -> List[StructureLevel]:
        """Return all active levels within tolerance_pts of price."""
        return [
            lv for lv in self.levels
            if not lv.is_broken and abs(lv.price - price) <= tolerance_pts
        ]

    def nearest_resistance(self, price: float) -> Optional[StructureLevel]:
        """Nearest unbroken level above current price."""
        above = [lv for lv in self.levels if not lv.is_broken and lv.price > price]
        return min(above, key=lambda lv: lv.price) if above else None

    def nearest_support(self, price: float) -> Optional[StructureLevel]:
        """Nearest unbroken level below current price."""
        below = [lv for lv in self.levels if not lv.is_broken and lv.price < price]
        return max(below, key=lambda lv: lv.price) if below else None


class BuyerSignalType(Enum):
    GAMMA_TRAP_BULL    = "Gamma Trap — Bullish"
    GAMMA_TRAP_BEAR    = "Gamma Trap — Bearish"
    CHOP_BREAKOUT_BULL = "Chop Breakout — Bullish"
    CHOP_BREAKOUT_BEAR = "Chop Breakout — Bearish"


@dataclass
class BuyerSignal:
    """
    An actionable entry signal for an ATM option buyer.
    Consumed by the dashboard Buyer View tab and the event bus.
    """
    signal_type:       BuyerSignalType
    security_id:       str
    symbol:            str
    timestamp:         datetime
    triggered_price:   float              # Index price at signal time
    trigger_level:     StructureLevel     # The structural level that was breached
    phase:             MarketPhase
    raw_confidence:    float              # 0.0–1.0 before session bias
    session_multiplier: float             # From SessionBiasFilter
    final_confidence:  float             # raw × multiplier, capped at 1.0
    direction:         str               = ""   # "CE" or "PE"
    chop_duration_candles: int           = 0    # For CHOP_BREAKOUT signals
    chop_range_pts:    float             = 0.0
    mtf_aligned:       bool              = True  # 15m confirms direction
    notes:             str               = ""

    def __post_init__(self):
        self.direction = "CE" if "Bull" in self.signal_type.value else "PE"

    @property
    def confidence_label(self) -> str:
        if self.final_confidence >= 0.75:
            return "HIGH"
        if self.final_confidence >= 0.50:
            return "MEDIUM"
        return "LOW"


@dataclass
class DailyOhlc:
    """Previous day OHLC — used to seed StructureEngine at session open."""
    date:   str
    open:   float = 0.0
    high:   float = 0.0
    low:    float = 0.0
    close:  float = 0.0
