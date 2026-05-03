"""
analysis/price_action/candle_patterns.py

Candlestick pattern recognition.

Faithfully translated from SignalGenerationService.cs:
  IdentifySingleCandlePattern()
  RecognizeCandlestickPattern()
  GetPatternContext()
  GetVolumeConfirmation()
  AnalyzeOpenType()

All 18 patterns preserved exactly:
  Three-candle: Morning Star, Evening Star, Three White Soldiers,
                Three Black Crows, Three Inside Up/Down, Three Outside Up/Down
  Two-candle:   Bullish/Bearish Engulfing, Bullish/Bearish Harami,
                Piercing Line, Dark Cloud Cover
  Single:       Doji, Hammer, Shooting Star, Bullish/Bearish Marubozu

Pattern invalidation logic preserved — active patterns are tracked
and invalidated when price moves against them.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional

from data.models import ActivePatternState, AnalysisResult, Candle


# ---------------------------------------------------------------------------
# Pattern identification — translated from IdentifySingleCandlePattern()
# ---------------------------------------------------------------------------

def identify_pattern(
    c1: Candle,   # most recent (just closed)
    c2: Candle,   # one bar prior
    c3: Candle,   # two bars prior
) -> str:
    """
    Identify candlestick pattern from last 3 candles.
    Direct 1:1 translation of IdentifySingleCandlePattern().
    c1 = latest, c2 = middle, c3 = oldest (mirrors C# parameter order).
    """
    body1  = abs(c1.open - c1.close)
    range1 = c1.high - c1.low
    if range1 == 0:
        return "N/A"
    is_c1_bull = c1.close > c1.open
    is_c1_bear = c1.close < c1.open

    body2  = abs(c2.open - c2.close)
    range2 = c2.high - c2.low
    if range2 == 0:
        return "N/A"
    is_c2_bull = c2.close > c2.open
    is_c2_bear = c2.close < c2.open

    body3  = abs(c3.open - c3.close)
    range3 = c3.high - c3.low
    if range3 == 0:
        return "N/A"
    is_c3_bull = c3.close > c3.open
    is_c3_bear = c3.close < c3.open

    # ==========================================================
    # THREE-CANDLE PATTERNS
    # ==========================================================

    # Morning Star (Bullish Reversal)
    if (is_c3_bear and body3 > range2 * 1.5
            and body2 < body3 * 0.6
            and c2.close < c3.close and c2.open < c3.close
            and is_c1_bull and c1.close > (c3.open + c3.close) / 2):
        return "Bullish Morning Star"

    # Evening Star (Bearish Reversal)
    if (is_c3_bull and body3 > range2 * 1.5
            and body2 < body3 * 0.6
            and c2.close > c3.close and c2.open > c3.close
            and is_c1_bear and c1.close < (c3.open + c3.close) / 2):
        return "Bearish Evening Star"

    # Three White Soldiers
    if (is_c1_bull and is_c2_bull and is_c3_bull
            and c1.close > c2.close > c3.close
            and c1.open > c2.open and c1.open < c2.close
            and c2.open > c3.open and c2.open < c3.close
            and body1 / range1 > 0.7
            and body2 / range2 > 0.7
            and body3 / range3 > 0.7):
        return "Three White Soldiers"

    # Three Black Crows
    if (is_c1_bear and is_c2_bear and is_c3_bear
            and c1.close < c2.close < c3.close
            and c1.open < c2.open and c1.open > c2.close
            and c2.open < c3.open and c2.open > c3.close
            and body1 / range1 > 0.7
            and body2 / range2 > 0.7
            and body3 / range3 > 0.7):
        return "Three Black Crows"

    # Three Inside Up
    if (is_c3_bear and is_c2_bull
            and body2 < body3
            and c2.close < c3.open and c2.open > c3.close
            and is_c1_bull and c1.close > c3.open):
        return "Three Inside Up"

    # Three Inside Down
    if (is_c3_bull and is_c2_bear
            and body2 < body3
            and c2.open < c3.close and c2.close > c3.open
            and is_c1_bear and c1.close < c3.open):
        return "Three Inside Down"

    # Three Outside Up
    if (is_c3_bear and is_c2_bull
            and c2.close > c3.open and c2.open < c3.close
            and is_c1_bull and c1.close > c2.close):
        return "Three Outside Up"

    # Three Outside Down
    if (is_c3_bull and is_c2_bear
            and c2.open > c3.close and c2.close < c3.open
            and is_c1_bear and c1.close < c2.close):
        return "Three Outside Down"

    # ==========================================================
    # TWO-CANDLE PATTERNS (c2 and c1)
    # ==========================================================

    # Bullish Engulfing
    if is_c2_bear and is_c1_bull and c1.close > c2.open and c1.open < c2.close:
        return "Bullish Engulfing"

    # Bearish Engulfing
    if is_c2_bull and is_c1_bear and c1.open > c2.close and c1.close < c2.open:
        return "Bearish Engulfing"

    # Bullish Harami
    if (is_c2_bear and is_c1_bull
            and body1 < body2
            and c1.close < c2.open and c1.open > c2.close):
        return "Bullish Harami"

    # Bearish Harami
    if (is_c2_bull and is_c1_bear
            and body1 < body2
            and c1.open < c2.close and c1.close > c2.open):
        return "Bearish Harami"

    # Piercing Line
    if (is_c2_bear and is_c1_bull
            and c1.open < c2.low
            and c1.close > (c2.open + c2.close) / 2
            and c1.close < c2.open):
        return "Piercing Line"

    # Dark Cloud Cover
    if (is_c2_bull and is_c1_bear
            and c1.open > c2.high
            and c1.close < (c2.open + c2.close) / 2
            and c1.close > c2.open):
        return "Dark Cloud Cover"

    # ==========================================================
    # SINGLE-CANDLE PATTERNS (c1 only)
    # ==========================================================

    upper_shadow = c1.high - max(c1.open, c1.close)
    lower_shadow = min(c1.open, c1.close) - c1.low

    # Doji
    if body1 / range1 < 0.05:
        return "Neutral Doji"

    # Hammer
    if lower_shadow > body1 * 2 and upper_shadow < body1 * 0.5:
        return "Bullish Hammer"

    # Shooting Star
    if upper_shadow > body1 * 2 and lower_shadow < body1 * 0.5:
        return "Bearish Shooting Star"

    # Marubozu
    if body1 / range1 > 0.98:
        return "Bullish Marubozu" if is_c1_bull else "Bearish Marubozu"

    return "N/A"


# ---------------------------------------------------------------------------
# Pattern recognizer with state tracking
# ---------------------------------------------------------------------------

def recognize_pattern(
    candles: List[Candle],
    result: AnalysisResult,
    active_pattern: Optional[ActivePatternState],
) -> tuple[str, Optional[ActivePatternState]]:
    """
    Full pattern recognition with invalidation tracking.
    Translated from SignalGenerationService.RecognizeCandlestickPattern()

    Returns: (signal_string, updated_active_pattern)
    Caller stores updated_active_pattern back into InstrumentState.
    """
    if len(candles) < 3:
        return "N/A", active_pattern

    c1 = candles[-1]
    c2 = candles[-2]
    c3 = candles[-3]

    # Check if active pattern has been invalidated
    if active_pattern is not None:
        invalidated = False
        if active_pattern.is_bullish:
            if c1.close < active_pattern.invalidation_level:
                invalidated = True
        else:
            if c1.close > active_pattern.invalidation_level:
                invalidated = True

        if invalidated:
            name = active_pattern.pattern_name
            return f"{name} (Invalidated)", None

    # Identify new pattern
    new_pattern = identify_pattern(c1, c2, c3)

    if new_pattern not in ("N/A", "Neutral Doji"):
        # Confirmed — set invalidation level
        body = abs(c1.close - c1.open)
        is_bullish = "Bullish" in new_pattern or new_pattern in (
            "Three White Soldiers", "Three Inside Up", "Three Outside Up",
            "Morning Star", "Piercing Line",
        )

        if is_bullish:
            invalidation = c1.open + (body / 2)
        else:
            invalidation = c1.open - (body / 2)

        new_active = ActivePatternState(
            pattern_name=new_pattern,
            confirmation_time=c1.timestamp,
            invalidation_level=invalidation,
            is_bullish=is_bullish,
        )

        context    = _get_pattern_context(result)
        vol_conf   = _get_volume_confirmation(c1, c2)
        signal_str = f"Confirmed {new_pattern}{context}{vol_conf}"
        return signal_str, new_active

    # No new pattern — show existing if still active
    if active_pattern is not None:
        return f"Active: {active_pattern.pattern_name}", active_pattern

    return "N/A", None


# ---------------------------------------------------------------------------
# Context and volume helpers — translated from SignalGenerationService.cs
# ---------------------------------------------------------------------------

def _get_pattern_context(result: AnalysisResult) -> str:
    """
    Translated from GetPatternContext() — adds structural context to pattern label.
    """
    # Layer 1: Multi-day structural context
    if (result.market_regime.value == "Trending"
            and ("Y-VAL" in result.market_profile_signal
                 or "Y-POC" in result.market_profile_signal)):
        return " at a Key Retracement Support"

    if (result.market_regime.value == "Trending"
            and ("Y-VAH" in result.market_profile_signal
                 or "Y-POC" in result.market_profile_signal)):
        return " at a Key Retracement Resistance"

    # Layer 2: Intraday extremes
    at_support = (
        "Low" in result.initial_balance_signal
        or "Y-VAL" in result.market_profile_signal
        or result.day_range_signal == "Near Low"
    )
    if at_support:
        return " at a Confluence Support Zone"

    at_resistance = (
        "High" in result.initial_balance_signal
        or "Y-VAH" in result.market_profile_signal
        or result.day_range_signal == "Near High"
    )
    if at_resistance:
        return " at a Confluence Resistance Zone"

    # Layer 3: VWAP bands
    if result.vwap_band_signal == "At Lower Band":
        return " at a Dynamic Support Level"
    if result.vwap_band_signal == "At Upper Band":
        return " at a Dynamic Resistance Level"

    return ""


def _get_volume_confirmation(current: Candle, previous: Candle) -> str:
    """Translated from GetVolumeConfirmation()"""
    if previous.volume > 0:
        vol_change = (current.volume - previous.volume) / previous.volume
        if vol_change > 0.5:
            return " (+Vol)"
    return ""


# ---------------------------------------------------------------------------
# Open type analysis
# ---------------------------------------------------------------------------

def analyze_open_type(candles_1min: List[Candle]) -> str:
    """
    Classify the market open based on the first 1-minute candle.
    Translated from AnalyzeOpenType() in SignalGenerationService.cs
    """
    if len(candles_1min) < 3:
        return "Analyzing Open..."

    first = candles_1min[0]
    body  = abs(first.close - first.open)
    rng   = first.high - first.low

    if rng == 0:
        return "Analyzing Open..."

    is_strong = body > rng * 0.7

    if is_strong and first.close > first.open:
        return "Open-Drive (Bullish)"
    if is_strong and first.close < first.open:
        return "Open-Drive (Bearish)"
    return "Open-Auction (Rotational)"
