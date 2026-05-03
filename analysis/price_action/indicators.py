"""
analysis/price_action/indicators.py

Core indicator calculations.

Faithfully translated from:
  TradingConsole.Wpf/Services/Analysis/IndicatorService.cs

Methods translated 1:1:
  UpdateEmaState()         → update_ema_state()
  CalculateEmaSignal()     → calculate_ema_signal()
  CalculateFullEma()       → calculate_full_ema()
  CalculateRsi()           → calculate_rsi()
  DetectRsiDivergence()    → detect_rsi_divergence()
  CalculateAtr()           → calculate_atr()
  CalculateObv()           → calculate_obv()
  DetectObvDivergence()    → detect_obv_divergence()
  WarmupIndicators()       → warmup_indicators()

These are pure calculation functions — no event bus, no state management.
They operate directly on List[Candle] and the state dataclasses from data/models.py.
The SignalModule wires them into the event-driven pipeline.
"""

from __future__ import annotations

import math
from typing import List, Optional

from data.models import (
    AtrState,
    Candle,
    EmaState,
    ObvState,
    RsiState,
)
from data.state import InstrumentState


# ---------------------------------------------------------------------------
# EMA
# ---------------------------------------------------------------------------

def update_ema_state(
    candle: Candle,
    state: EmaState,
    short_period: int,
    long_period: int,
    use_vwap: bool = False,
) -> None:
    """
    Incremental EMA update on a newly closed candle.
    Translated from IndicatorService.UpdateEmaState()

    Modifies state in-place.
    """
    price = candle.vwap if use_vwap else candle.close
    if price == 0:
        return

    short_mult = 2.0 / (short_period + 1)
    long_mult  = 2.0 / (long_period  + 1)

    if state.short_ema == 0:
        state.short_ema = price
    if state.long_ema == 0:
        state.long_ema = price

    state.short_ema = (price - state.short_ema) * short_mult + state.short_ema
    state.long_ema  = (price - state.long_ema)  * long_mult  + state.long_ema


def calculate_ema_signal(
    candles: List[Candle],
    state: EmaState,
    short_period: int,
    long_period: int,
    use_vwap: bool = False,
    forming_ticks_price: float = 0.0,
) -> str:
    """
    Live EMA signal using last closed state + current forming-candle price.
    Translated from IndicatorService.CalculateEmaSignal()

    forming_ticks_price: VWAP of current forming candle ticks
                         (replaces GetSmoothedLivePrice() from C#)
    """
    if not candles:
        return "Building History..."

    if state.short_ema == 0 or state.long_ema == 0:
        return "Warming Up..."

    live_price = forming_ticks_price or (candles[-1].close if candles else 0)
    if live_price == 0:
        return "Awaiting Price..."

    live_short = (live_price - state.short_ema) * (2.0 / (short_period + 1)) + state.short_ema
    live_long  = (live_price - state.long_ema)  * (2.0 / (long_period  + 1)) + state.long_ema

    if live_short > live_long:
        return "Bullish Cross"
    if live_short < live_long:
        return "Bearish Cross"
    return "Neutral"


def calculate_full_ema(prices: List[float], period: int) -> float:
    """
    Full EMA recalculation from a price series.
    Used for warm-starting from persisted state.
    Translated from IndicatorService.CalculateFullEma()
    """
    if len(prices) < period:
        return 0.0

    mult = 2.0 / (period + 1)
    ema  = sum(prices[:period]) / period

    for price in prices[period:]:
        ema = (price - ema) * mult + ema

    return ema


def warmup_ema_from_candles(
    candles: List[Candle],
    short_period: int,
    long_period: int,
    state: EmaState,
    use_vwap: bool = False,
) -> None:
    """
    Warm-start EMA state from a historical candle list.
    Translated from IndicatorService.WarmupIndicators()
    Called at session open to avoid cold-start bias.
    """
    if not candles:
        return

    prices = [c.vwap if use_vwap else c.close for c in candles]
    prices = [p for p in prices if p > 0]

    if len(prices) >= long_period:
        state.short_ema = calculate_full_ema(prices, short_period)
        state.long_ema  = calculate_full_ema(prices, long_period)


# ---------------------------------------------------------------------------
# RSI
# ---------------------------------------------------------------------------

RSI_HISTORY_MAX = 50


def calculate_rsi(
    candles: List[Candle],
    state: RsiState,
    period: int = 14,
) -> float:
    """
    Wilder RSI with incremental smoothing.
    Translated from IndicatorService.CalculateRsi()
    Returns 0.0 if insufficient history.
    """
    if len(candles) <= period:
        return 0.0

    last   = candles[-1]
    prev   = candles[-2]
    change = last.close - prev.close
    gain   = max(0.0, change)
    loss   = max(0.0, -change)

    if state.avg_gain == 0 and state.avg_loss == 0:
        # Cold start — seed from first `period` changes
        changes    = [candles[i].close - candles[i-1].close for i in range(1, len(candles))]
        seed       = changes[:period]
        state.avg_gain = sum(c for c in seed if c > 0) / period if seed else 0.0
        state.avg_loss = sum(-c for c in seed if c < 0) / period if seed else 0.0
    else:
        state.avg_gain = (state.avg_gain * (period - 1) + gain) / period
        state.avg_loss = (state.avg_loss * (period - 1) + loss) / period

    if state.avg_loss == 0:
        rsi = 100.0
    else:
        rs  = state.avg_gain / state.avg_loss
        rsi = 100.0 - (100.0 / (1.0 + rs))

    rsi = round(rsi, 2)
    state.rsi_values.append(rsi)
    if len(state.rsi_values) > RSI_HISTORY_MAX:
        state.rsi_values.pop(0)

    return rsi


def detect_rsi_divergence(
    candles: List[Candle],
    state: RsiState,
    lookback: int = 5,
) -> str:
    """
    RSI divergence detection.
    Translated 1:1 from IndicatorService.DetectRsiDivergence()
    """
    if len(candles) < lookback or len(state.rsi_values) < lookback:
        return "N/A"

    recent_candles = candles[-lookback:]
    recent_rsi     = state.rsi_values[-lookback:]

    lows    = [c.low  for c in recent_candles]
    highs   = [c.high for c in recent_candles]

    lowest_price  = min(lows)
    lowest_idx    = len(lows) - 1 - lows[::-1].index(lowest_price)

    highest_price = max(highs)
    highest_idx   = len(highs) - 1 - highs[::-1].index(highest_price)

    # Bullish divergence: price makes new low at end, RSI does not
    if lowest_idx == lookback - 1 and lowest_idx > 0:
        prev_lows = lows[:lowest_idx]
        if prev_lows:
            prev_low     = min(prev_lows)
            prev_low_idx = len(prev_lows) - 1 - prev_lows[::-1].index(prev_low)
            if lowest_price < prev_low:
                if recent_rsi[lowest_idx] > recent_rsi[prev_low_idx]:
                    return "Bullish Divergence"

    # Bearish divergence: price makes new high at end, RSI does not
    if highest_idx == lookback - 1 and highest_idx > 0:
        prev_highs = highs[:highest_idx]
        if prev_highs:
            prev_high     = max(prev_highs)
            prev_high_idx = len(prev_highs) - 1 - prev_highs[::-1].index(prev_high)
            if highest_price > prev_high:
                if recent_rsi[highest_idx] < recent_rsi[prev_high_idx]:
                    return "Bearish Divergence"

    return "No Divergence"


# ---------------------------------------------------------------------------
# ATR
# ---------------------------------------------------------------------------

ATR_HISTORY_MAX = 20


def calculate_atr(
    candles: List[Candle],
    state: AtrState,
    period: int = 14,
) -> float:
    """
    Wilder ATR.
    Translated from IndicatorService.CalculateAtr()
    """
    if len(candles) < period:
        return 0.0

    true_ranges = []
    for i in range(1, len(candles)):
        h  = candles[i].high
        l  = candles[i].low
        pc = candles[i-1].close
        tr = max(h - l, abs(h - pc), abs(l - pc))
        true_ranges.append(tr)

    if not true_ranges:
        return 0.0

    if state.current_atr == 0:
        state.current_atr = sum(true_ranges[:period]) / period
    else:
        last_tr = true_ranges[-1]
        state.current_atr = ((state.current_atr * (period - 1)) + last_tr) / period

    state.current_atr = round(state.current_atr, 2)
    state.atr_values.append(state.current_atr)
    if len(state.atr_values) > ATR_HISTORY_MAX:
        state.atr_values.pop(0)

    return state.current_atr


def calculate_atr_signal(state: AtrState) -> str:
    """
    Classify ATR relative to its recent average.
    Translated from CalculateMarketRegime() in SignalGenerationService.cs
    """
    if len(state.atr_values) < 10:
        return "Calculating..."

    current_atr = state.current_atr
    avg_atr     = sum(state.atr_values[-10:]) / 10

    if avg_atr == 0:
        return "N/A"

    if current_atr > avg_atr * 1.5:
        return "Vol Expanding"
    if current_atr < avg_atr * 0.7:
        return "Vol Contracting"
    return "Vol Normal"


# ---------------------------------------------------------------------------
# OBV
# ---------------------------------------------------------------------------

OBV_HISTORY_MAX = 50
OBV_MA_PERIOD   = 20


def calculate_obv(
    candles: List[Candle],
    state: ObvState,
) -> float:
    """
    On Balance Volume.
    Translated from IndicatorService.CalculateObv()
    """
    if len(candles) < 2:
        return 0.0

    last = candles[-1]
    prev = candles[-2]

    if last.close > prev.close:
        state.current_obv += last.volume
    elif last.close < prev.close:
        state.current_obv -= last.volume
    # equal close = no change

    state.obv_values.append(state.current_obv)
    if len(state.obv_values) > OBV_HISTORY_MAX:
        state.obv_values.pop(0)

    if len(state.obv_values) >= OBV_MA_PERIOD:
        state.moving_avg = sum(state.obv_values[-OBV_MA_PERIOD:]) / OBV_MA_PERIOD

    return state.current_obv


def detect_obv_divergence(
    candles: List[Candle],
    state: ObvState,
    lookback: int = 5,
) -> str:
    """
    OBV divergence detection.
    Translated 1:1 from IndicatorService.DetectObvDivergence()
    Identical structure to RSI divergence.
    """
    if len(candles) < lookback or len(state.obv_values) < lookback:
        return "N/A"

    recent_candles = candles[-lookback:]
    recent_obv     = state.obv_values[-lookback:]

    lows   = [c.low  for c in recent_candles]
    highs  = [c.high for c in recent_candles]

    lowest_price  = min(lows)
    lowest_idx    = len(lows) - 1 - lows[::-1].index(lowest_price)

    highest_price = max(highs)
    highest_idx   = len(highs) - 1 - highs[::-1].index(highest_price)

    # Bullish
    if lowest_idx == lookback - 1 and lowest_idx > 0:
        prev_lows = lows[:lowest_idx]
        if prev_lows:
            prev_low     = min(prev_lows)
            prev_low_idx = len(prev_lows) - 1 - prev_lows[::-1].index(prev_low)
            if lowest_price < prev_low:
                if recent_obv[lowest_idx] > recent_obv[prev_low_idx]:
                    return "Bullish Divergence"

    # Bearish
    if highest_idx == lookback - 1 and highest_idx > 0:
        prev_highs = highs[:highest_idx]
        if prev_highs:
            prev_high     = max(prev_highs)
            prev_high_idx = len(prev_highs) - 1 - prev_highs[::-1].index(prev_high)
            if highest_price > prev_high:
                if recent_obv[highest_idx] < recent_obv[prev_high_idx]:
                    return "Bearish Divergence"

    return "No Divergence"
