"""
analysis/price_action/signals.py

All price-action signal functions.

Translated from:
  MicroFlowService.cs        → MicroFlowAnalyser
  SignalGenerationService.cs →
      CalculateVolumeSignal()
      CalculatePriceActionSignals()
      CalculateOiSignal()
      CalculateVwapBandSignal()
      CalculateAnchoredVwap()
      CalculateMarketRegime()
      GenerateVolatilityStateSignal()
      RunTier1InstitutionalIntentAnalysis()

All functions are pure or near-pure — they take data, return signals.
No event bus wiring here — that belongs in the SignalModule.
"""

from __future__ import annotations

import math
from collections import deque
from datetime import datetime, timedelta
from typing import Deque, Dict, List, Optional, Tuple

from data.models import AtrState, Candle, TickData


# ---------------------------------------------------------------------------
# Micro Flow — translated from MicroFlowService.cs
# ---------------------------------------------------------------------------

TIME_WINDOW_SECONDS   = 15
DOMINANCE_THRESHOLD   = 0.65


def analyze_micro_flow(recent_ticks: Deque[TickData]) -> str:
    """
    Classify tick-level buy/sell pressure within last 15 seconds.
    Translated from MicroFlowService.AnalyzeMicroFlow()

    Uses price direction of each tick vs prior tick to classify as
    buying (up-tick) or selling (down-tick).
    """
    # Prune stale ticks
    cutoff = datetime.utcnow() - timedelta(seconds=TIME_WINDOW_SECONDS)
    ticks  = [t for t in recent_ticks if t.timestamp >= cutoff]

    if len(ticks) < 2:
        return "Building..."

    buying   = 0
    selling  = 0
    neutral  = 0
    last_price = 0.0

    for tick in ticks:
        if last_price == 0:
            last_price = tick.price
            continue

        if tick.price > last_price:
            buying  += tick.volume
        elif tick.price < last_price:
            selling += tick.volume
        else:
            neutral += tick.volume

        last_price = tick.price

    total = buying + selling + neutral
    if total == 0:
        return "Neutral Flow"

    buy_dom  = buying  / total
    sell_dom = selling / total

    if buy_dom  >= DOMINANCE_THRESHOLD:
        return "Aggressive Buying"
    if sell_dom >= DOMINANCE_THRESHOLD:
        return "Aggressive Selling"
    return "Neutral Flow"


# ---------------------------------------------------------------------------
# Volume signal — translated from CalculateVolumeSignal()
# ---------------------------------------------------------------------------

def calculate_volume_signal(
    candles: List[Candle],
    history_length: int = 20,
    burst_multiplier: float = 2.0,
) -> Tuple[str, int, int]:
    """
    Returns: (signal, current_volume, avg_volume)
    Translated from CalculateVolumeSignal() in SignalGenerationService.cs
    """
    if not candles:
        return "N/A", 0, 0

    current_vol = candles[-1].volume

    if len(candles) < 2:
        return "Building History...", current_vol, 0

    history = candles[:-1]
    if len(history) > history_length:
        history = history[-history_length:]

    if not history:
        return "Building History...", current_vol, 0

    avg_vol = int(sum(c.volume for c in history) / len(history))

    if avg_vol > 0 and current_vol > avg_vol * burst_multiplier:
        return "Volume Burst", current_vol, avg_vol

    return "Neutral", current_vol, avg_vol


# ---------------------------------------------------------------------------
# Price action signals — translated from CalculatePriceActionSignals()
# ---------------------------------------------------------------------------

def calculate_price_action_signals(
    ltp: float,
    vwap: float,
    prev_close: float,
    day_high: float,
    day_low: float,
) -> Tuple[str, str, str]:
    """
    Returns: (price_vs_vwap, price_vs_close, day_range_signal)
    Translated from CalculatePriceActionSignals() in SignalGenerationService.cs
    """
    # Price vs VWAP
    if vwap > 0:
        price_vs_vwap = "Above VWAP" if ltp > vwap else "Below VWAP"
    else:
        price_vs_vwap = "Neutral"

    # Price vs previous close
    if prev_close > 0:
        price_vs_close = "Above Close" if ltp > prev_close else "Below Close"
    else:
        price_vs_close = "Neutral"

    # Day range position
    day_range = "Mid-Range"
    rng = day_high - day_low
    if rng > 0:
        position = (ltp - day_low) / rng
        if position > 0.8:
            day_range = "Near High"
        elif position < 0.2:
            day_range = "Near Low"

    return price_vs_vwap, price_vs_close, day_range


# ---------------------------------------------------------------------------
# OI signal — translated from CalculateOiSignal()
# ---------------------------------------------------------------------------

def calculate_oi_signal(
    candles: List[Candle],
    lookback: int = 5,
) -> str:
    """
    Price + OI combination for Long Buildup / Short Buildup / etc.
    Translated from CalculateOiSignal() in SignalGenerationService.cs
    """
    if len(candles) < lookback:
        return "Building History..."

    relevant = candles[-lookback:]
    first    = relevant[0]
    last     = relevant[-1]

    if first.open_interest == 0 or last.open_interest == 0:
        return "Building History..."

    price_up = last.close > first.open
    price_dn = last.close < first.open
    oi_up    = last.open_interest > first.open_interest
    oi_dn    = last.open_interest < first.open_interest

    if price_up and oi_up:   return "Long Buildup"
    if price_up and oi_dn:   return "Short Covering"
    if price_dn and oi_up:   return "Short Buildup"
    if price_dn and oi_dn:   return "Long Unwinding"
    return "Neutral"


# ---------------------------------------------------------------------------
# VWAP bands — translated from CalculateVwapBandSignal()
# ---------------------------------------------------------------------------

def calculate_vwap_bands(
    ltp: float,
    candles: List[Candle],
    upper_multiplier: float = 2.0,
    lower_multiplier: float = 2.0,
) -> Tuple[str, float, float]:
    """
    Returns: (signal, upper_band, lower_band)
    Translated from CalculateVwapBandSignal() in SignalGenerationService.cs
    """
    if len(candles) < 2:
        return "N/A", 0.0, 0.0

    vwap = candles[-1].vwap
    if vwap == 0:
        return "N/A", 0.0, 0.0

    sum_sq = sum((c.close - vwap) ** 2 for c in candles)
    std_dev = math.sqrt(sum_sq / len(candles))

    upper_band = vwap + (std_dev * upper_multiplier)
    lower_band = vwap - (std_dev * lower_multiplier)

    if ltp > upper_band:
        signal = "At Upper Band"
    elif ltp < lower_band:
        signal = "At Lower Band"
    else:
        signal = "Inside Bands"

    return signal, upper_band, lower_band


# ---------------------------------------------------------------------------
# Anchored VWAP — translated from CalculateAnchoredVwap()
# ---------------------------------------------------------------------------

def calculate_anchored_vwap(candles: List[Candle]) -> float:
    """
    Session VWAP anchored to 9:15. Translates CalculateAnchoredVwap().
    """
    if not candles:
        return 0.0

    cum_pv  = sum(c.close * c.volume for c in candles)
    cum_vol = sum(c.volume for c in candles)

    return cum_pv / cum_vol if cum_vol > 0 else 0.0


# ---------------------------------------------------------------------------
# Market regime — translated from CalculateMarketRegime()
# ---------------------------------------------------------------------------

def calculate_market_regime(atr_state: AtrState) -> str:
    """
    Classify market regime by ATR relative to its 10-period average.
    Translated from CalculateMarketRegime() in SignalGenerationService.cs
    """
    if len(atr_state.atr_values) < 10:
        return "Calculating..."

    current_atr = atr_state.current_atr
    avg_atr     = sum(atr_state.atr_values[-10:]) / 10

    if avg_atr == 0:
        return "Normal Volatility"

    if current_atr > avg_atr * 1.5:
        return "High Volatility"
    if current_atr < avg_atr * 0.7:
        return "Low Volatility"
    return "Normal Volatility"


# ---------------------------------------------------------------------------
# Volatility squeeze — translated from GenerateVolatilityStateSignal()
# ---------------------------------------------------------------------------

def calculate_volatility_state(
    atr_signal: str,
    iv_rank: float,
) -> str:
    """
    Translated from GenerateVolatilityStateSignal() in SignalGenerationService.cs
    """
    is_atr_contracting = atr_signal == "Vol Contracting"
    is_iv_rank_low     = iv_rank < 30

    if is_atr_contracting and is_iv_rank_low:
        return "IV Squeeze Setup"
    return "Normal Volatility"


# ---------------------------------------------------------------------------
# Institutional intent — translated from RunTier1InstitutionalIntentAnalysis()
# ---------------------------------------------------------------------------

def calculate_institutional_intent(
    futures_candles: List[Candle],
    spot_candles: List[Candle],
    futures_avg_volume: int,
) -> str:
    """
    Basis expansion/contraction analysis: futures vs spot.
    Translated from RunTier1InstitutionalIntentAnalysis()

    Bullish: futures premium expanding with above-avg volume.
    Bearish: futures discount expanding with above-avg volume.
    """
    if (not futures_candles or not spot_candles
            or len(futures_candles) < 2 or len(spot_candles) < 2):
        return "Neutral (Building History)"

    last_fut  = futures_candles[-1]
    prev_fut  = futures_candles[-2]
    last_spot = spot_candles[-1]
    prev_spot = spot_candles[-2]

    curr_basis = last_fut.close - last_spot.close
    prev_basis = prev_fut.close - prev_spot.close

    is_vol_high = (
        last_fut.volume > futures_avg_volume * 1.2
        if futures_avg_volume > 0
        else False
    )

    if is_vol_high:
        if curr_basis > prev_basis and last_fut.close > prev_fut.close:
            return "Bullish (Premium Expansion)"
        if curr_basis < prev_basis and last_fut.close < prev_fut.close:
            return "Bearish (Discount Expansion)"

    return "Neutral"
