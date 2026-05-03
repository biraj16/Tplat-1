"""
config/settings.py

Platform-wide settings — single source of truth for every tunable parameter.

Structure:
  BrokerConfig          — credentials
  InstrumentConfig      — per-instrument properties (symbol, strike gap, lot size)
  IndicatorSettings     — EMA / RSI / ATR / OBV periods
  DataSettings          — REST poll intervals, OI snapshot cadence
  StructureSettings     — StructureEngine: swing detection, chop zone rules
  GammaTrapSettings     — GammaTrapDetector: breach margin, volume, cooldown, confidence
  ChopBreakoutSettings  — ChopBreakoutDetector: body multiplier, confidence, MTF penalty
  SessionBiasSettings   — SessionBiasFilter: per-phase multipliers, minimum confidence gate
  Settings              — top-level container

All values have documented defaults matching the original hardcoded constants.
Change any value here — no other file needs editing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional


# ---------------------------------------------------------------------------
# Broker
# ---------------------------------------------------------------------------

@dataclass
class BrokerConfig:
    """Credentials and connection settings for a broker."""
    name:         str
    client_id:    str
    access_token: str


# ---------------------------------------------------------------------------
# Instrument
# ---------------------------------------------------------------------------

@dataclass
class InstrumentConfig:
    """An instrument to track — index or option."""
    symbol:      str     # e.g. "NIFTY", "BANKNIFTY"
    security_id: str     # Dhan/broker security ID for the spot/futures feed
    strike_gap:  float   # Strike increment e.g. 50 for Nifty, 100 for BankNifty
    lot_size:    int     # Contract lot size
    atm_window:  int = 10  # Strikes each side of ATM to subscribe via WebSocket


# ---------------------------------------------------------------------------
# Indicator settings
# ---------------------------------------------------------------------------

@dataclass
class IndicatorSettings:
    """
    EMA / RSI / ATR / OBV calculation parameters.
    Used by PriceActionModule / SignalModule.
    """
    short_ema_length:        int = 9
    long_ema_length:         int = 21
    rsi_period:              int = 14
    rsi_divergence_lookback: int = 5
    atr_period:              int = 14
    iv_history_length:       int = 20

    # Market phase boundaries (IST)
    session_open_hour:     int = 9
    session_open_minute:   int = 15
    opening_phase_minutes: int = 30   # First 30 min = Opening phase
    closing_phase_hour:    int = 15
    closing_phase_minute:  int = 0
    session_close_hour:    int = 15
    session_close_minute:  int = 30


# ---------------------------------------------------------------------------
# Data settings
# ---------------------------------------------------------------------------

@dataclass
class DataSettings:
    """Data refresh and persistence intervals."""
    option_chain_poll_seconds: int = 15   # REST poll for full option chain
    oi_snapshot_seconds:       int = 60   # SQLite OI snapshot cadence
    stale_tick_threshold_secs: int = 15   # Ticks older than this are ignored


# ---------------------------------------------------------------------------
# Structure engine settings
# ---------------------------------------------------------------------------

@dataclass
class StructureSettings:
    """
    StructureEngine tuning — swing detection, chop zone, level management.

    swing_lookback_3m   : candles on EACH SIDE of pivot to confirm a 3m swing.
                          Higher = fewer but more reliable pivots.
                          Default 5 (± 5 × 3m = ±15 min confirmation window).

    swing_lookback_15m  : same for 15m pivots. Default 3 (± 3 × 15m = ±45 min).

    chop_min_candles    : minimum consecutive narrow-body candles to declare a
                          chop zone. Default 5 (= 15 min of consolidation).
                          Must stay in sync with ChopBreakoutSettings.min_chop_candles.

    chop_body_ratio     : a candle qualifies as "narrow" if
                          body / total_range < this value. Default 0.35.
                          Lower = stricter definition of chop.

    breach_margin_pct   : price must close this % beyond a level to count as a
                          clean break (not a wick). Default 0.0015 = 0.15%.
                          For Nifty at 24000 that is ~36 points.

    max_swing_levels    : max swing high (and separately swing low) entries kept
                          in the snapshot. Oldest are dropped. Default 6.
    """
    swing_lookback_3m:  int   = 5
    swing_lookback_15m: int   = 3
    chop_min_candles:   int   = 5
    chop_body_ratio:    float = 0.35
    breach_margin_pct:  float = 0.0015
    max_swing_levels:   int   = 6


# ---------------------------------------------------------------------------
# Gamma trap settings
# ---------------------------------------------------------------------------

@dataclass
class GammaTrapSettings:
    """
    GammaTrapDetector tuning — structural level breach + volume surge.

    breach_margin_pct       : 3m candle must CLOSE this % beyond the level.
                              Same default as StructureSettings.breach_margin_pct.
                              Can differ if you want tighter/looser confirmation.

    volume_surge_multiplier : candle volume must be ≥ this × recent average.
                              Default 1.8. Lower = more signals, more noise.
                              Higher = fewer signals, higher conviction.

    volume_lookback         : number of prior candles used to compute average
                              volume baseline. Default 10 (= 30 min of 3m candles).

    cooldown_candles        : after a signal fires for a given direction, suppress
                              that direction for this many 3m candles.
                              Default 4 (= 12 minutes).

    strength_confidence     : confidence score by structural level strength.
                              Strength 1 = 3m swing (weakest).
                              Strength 2 = OR, 15m swing, prev VAH/VAL/POC.
                              Strength 3 = PDH, PDL, PDC (strongest).

    oi_confidence_cap       : call/put wall signals are capped here because OI
                              data is delayed by several minutes intraday.
                              Default 0.60.
    """
    breach_margin_pct:       float = 0.0015
    volume_surge_multiplier: float = 1.8
    volume_lookback:         int   = 10
    cooldown_candles:        int   = 4
    strength_confidence:     Dict[int, float] = field(
        default_factory=lambda: {1: 0.55, 2: 0.72, 3: 0.88}
    )
    oi_confidence_cap:       float = 0.60


# ---------------------------------------------------------------------------
# Chop breakout settings
# ---------------------------------------------------------------------------

@dataclass
class ChopBreakoutSettings:
    """
    ChopBreakoutDetector tuning — stop-cascade entry setup.

    breakout_body_multiplier : the breakout candle body must be ≥ this ×
                               the average chop candle body.
                               Default 2.0. Lower = earlier entry, more false breaks.

    breach_margin_pct        : candle must close this % outside the chop zone.
                               Default 0.0015 = 0.15%.

    cooldown_candles         : suppress same-direction signals for this many
                               3m candles after a signal fires.
                               Default 5 (= 15 minutes).

    base_confidence          : raw confidence assigned to every confirmed chop
                               breakout before session bias is applied.
                               Default 0.68.

    mtf_penalty              : deducted from raw_confidence when the 15m trend
                               disagrees with the breakout direction.
                               Signal still fires — just with lower confidence.
                               Default 0.20.

    min_chop_candles         : must match StructureSettings.chop_min_candles.
                               Kept separate so both can be tuned independently
                               if needed, but should normally be equal.
    """
    breakout_body_multiplier: float = 2.0
    breach_margin_pct:        float = 0.0015
    cooldown_candles:         int   = 5
    base_confidence:          float = 0.68
    mtf_penalty:              float = 0.20
    min_chop_candles:         int   = 5


# ---------------------------------------------------------------------------
# Session bias settings
# ---------------------------------------------------------------------------

@dataclass
class SessionBiasSettings:
    """
    SessionBiasFilter tuning — time-of-day confidence multipliers.

    Phase multipliers scale every buyer signal's raw_confidence.
    final_confidence = raw_confidence × multiplier (capped at 1.0).

    phase_multipliers : dict of MarketPhase.value (str) → multiplier (float).
                        PRE_OPEN is always 0.0 (signals suppressed entirely).
                        LATE_EXPANSION = 1.4 encodes the insight that seller
                        gamma risk peaks after 14:00 IST — highest edge window.

    min_raw_confidence : signals with raw_confidence below this threshold are
                         suppressed before the multiplier is even applied.
                         Default 0.35.
    """
    phase_multipliers: Dict[str, float] = field(
        default_factory=lambda: {
            "PreOpen":       0.0,   # always suppressed
            "Opening":       0.7,   # 9:15–9:45, false breaks common
            "Normal":        1.0,   # baseline
            "LateExpansion": 1.4,   # 14:00–15:00, seller gamma peaks — best edge
            "Closing":       0.6,   # 15:00–15:30, spreads widen
        }
    )
    min_raw_confidence: float = 0.35


# ---------------------------------------------------------------------------
# Top-level settings container
# ---------------------------------------------------------------------------

@dataclass
class Settings:
    """
    Complete platform settings.
    Loaded from environment variables at startup (see main.py load_settings()).
    All sub-settings have sensible defaults — only broker credentials are required.
    """
    broker:       BrokerConfig
    instruments:  List[InstrumentConfig]  = field(default_factory=list)
    indicators:   IndicatorSettings       = field(default_factory=IndicatorSettings)
    data:         DataSettings            = field(default_factory=DataSettings)
    structure:    StructureSettings       = field(default_factory=StructureSettings)
    gamma_trap:   GammaTrapSettings       = field(default_factory=GammaTrapSettings)
    chop_breakout: ChopBreakoutSettings   = field(default_factory=ChopBreakoutSettings)
    session_bias: SessionBiasSettings     = field(default_factory=SessionBiasSettings)

    active_broker: str = "Dhan"

    telegram_bot_token: Optional[str] = None
    telegram_chat_id:   Optional[str] = None


# ---------------------------------------------------------------------------
# Default instrument configs
# ---------------------------------------------------------------------------

NIFTY_CONFIG = InstrumentConfig(
    symbol="NIFTY",
    security_id="13",
    strike_gap=50.0,
    lot_size=75,
    atm_window=10,
)

BANKNIFTY_CONFIG = InstrumentConfig(
    symbol="BANKNIFTY",
    security_id="25",
    strike_gap=100.0,
    lot_size=30,
    atm_window=10,
)
