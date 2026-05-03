"""
analysis/price_action/thesis.py

Market thesis synthesis — combines all signals into a playbook,
conviction score, dominant player, and market narrative.

Faithfully translated from:
  TradingConsole.Wpf/Services/Analysis/ThesisSynthesizer.cs

The logic is a prioritised playbook system:
  1. Reversal at key level (highest priority)
  2. Breakout / Breakdown
  3. Trend continuation
  4. High volatility / choppy
  5. Balancing / range-bound (default)

Signal drivers are evaluated against the current AnalysisResult,
same as IsSignalActive() in C#.

One important adaptation: the C# version notified via Telegram and
SignalLoggerService directly. Here those side effects are removed —
the module publishes a ThesisEvent which the platform can act on.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import List, Optional, Tuple

from data.models import (
    AnalysisResult,
    DominantPlayer,
    MarketThesis,
    SignalDriver,
)

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Default signal driver sets — translated from SettingsViewModel strategy config
# ---------------------------------------------------------------------------

RANGE_BOUND_BULLISH_DRIVERS: List[SignalDriver] = [
    SignalDriver("Bullish Pattern at Key Support",             weight=3),
    SignalDriver("Bullish Pattern with Volume Confirmation",   weight=2),
    SignalDriver("Bullish Pattern (Standalone)",               weight=1),
    SignalDriver("Aggressive Buying Pressure",                 weight=2),
    SignalDriver("Bullish RSI Div at range low",               weight=2),
    SignalDriver("Bullish OBV Div at range low",               weight=2),
]

RANGE_BOUND_BEARISH_DRIVERS: List[SignalDriver] = [
    SignalDriver("Bearish Pattern at Key Resistance",          weight=-3),
    SignalDriver("Bearish Pattern with Volume Confirmation",   weight=-2),
    SignalDriver("Bearish Pattern (Standalone)",               weight=-1),
    SignalDriver("Aggressive Selling Pressure",                weight=-2),
    SignalDriver("Bearish RSI Div at range high",              weight=-2),
    SignalDriver("Bearish OBV Div at range high",              weight=-2),
]

BREAKOUT_BULLISH_DRIVERS: List[SignalDriver] = [
    SignalDriver("Bullish Breakout on Volume Burst",           weight=3),
    SignalDriver("IB breakout is extending",                   weight=2),
    SignalDriver("True Acceptance Above Y-VAH",                weight=3),
    SignalDriver("Option Breakout Setup",                      weight=2),
    SignalDriver("Price above VWAP",                           weight=1),
    SignalDriver("5m EMA confirms bullish trend",              weight=1),
]

BREAKOUT_BEARISH_DRIVERS: List[SignalDriver] = [
    SignalDriver("Bearish Breakdown on Volume Burst",          weight=-3),
    SignalDriver("IB breakdown is extending",                  weight=-2),
    SignalDriver("True Acceptance Below Y-VAL",                weight=-3),
    SignalDriver("Option Breakout Setup",                      weight=-2),
    SignalDriver("Price below VWAP",                           weight=-1),
    SignalDriver("5m EMA confirms bearish trend",              weight=-1),
]

TRENDING_BULL_DRIVERS: List[SignalDriver] = [
    SignalDriver("Bullish Trend Continuation",                 weight=3),
    SignalDriver("Price above VWAP",                           weight=1),
    SignalDriver("5m EMA confirms bullish trend",              weight=2),
    SignalDriver("OI confirms new longs",                      weight=2),
    SignalDriver("Institutional Intent is Bullish",            weight=2),
    SignalDriver("Price Above GEX Flip Point (Bullish Hedging Flow)", weight=1),
]

TRENDING_BEAR_DRIVERS: List[SignalDriver] = [
    SignalDriver("Bearish Trend Continuation",                 weight=-3),
    SignalDriver("Price below VWAP",                           weight=-1),
    SignalDriver("5m EMA confirms bearish trend",              weight=-2),
    SignalDriver("OI confirms new shorts",                     weight=-2),
    SignalDriver("Institutional Intent is Bearish",            weight=-2),
    SignalDriver("Price Below GEX Flip Point (Bearish Hedging Flow)", weight=-1),
]


# ---------------------------------------------------------------------------
# Thesis synthesizer
# ---------------------------------------------------------------------------

class ThesisSynthesizer:
    """
    Synthesises a market playbook from all active signals in AnalysisResult.

    Translated from ThesisSynthesizer.SynthesizeTradeSignal().

    Call synthesize(result, market_phase) once per CandleClosedEvent
    on the 5-minute timeframe. Modifies result in-place.
    """

    def synthesize(
        self,
        result: AnalysisResult,
        is_opening_phase: bool = False,
    ) -> None:
        """
        Main entry point. Modifies result in-place.
        Translated from SynthesizeTradeSignal().
        """
        if result.instrument_group != "INDEX":
            return

        # Dominant player
        result.dominant_player = self._determine_dominant_player(result)

        # Playbook
        thesis, drivers = self._determine_playbook(result)
        result.market_thesis   = thesis
        result.bullish_drivers = [
            f"{d.name} (+{d.weight})" for d in drivers if d.weight > 0
        ]
        result.bearish_drivers = [
            f"{d.name} ({d.weight})" for d in drivers if d.weight < 0
        ]

        # Conviction score
        conviction = self._confidence_score(drivers)
        if is_opening_phase:
            conviction = int(round(conviction * 0.6))
        result.conviction_score = conviction

        # Primary signal
        if conviction >= 3:
            new_primary = "Bullish"
        elif conviction <= -3:
            new_primary = "Bearish"
        else:
            new_primary = "Neutral"

        # Active thesis latching
        if (conviction >= 7 and result.active_thesis != thesis.value) or \
           (conviction <= -7 and result.active_thesis != thesis.value):
            result.active_thesis       = thesis.value
            result.active_thesis_entry = result.ltp
        elif -3 < conviction < 3:
            result.active_thesis       = "Neutral"
            result.active_thesis_entry = 0.0

        result.primary_signal     = new_primary
        result.final_trade_signal = thesis.value.replace("_", " ")
        result.market_narrative   = self._narrative(result)

    # ------------------------------------------------------------------
    # Playbook determination — translated from DetermineMarketPlaybook()
    # ------------------------------------------------------------------

    def _determine_playbook(
        self,
        r: AnalysisResult,
    ) -> Tuple[MarketThesis, List[SignalDriver]]:

        # --- Reversal (highest priority) ---
        bull_rev = self._active_drivers(r, RANGE_BOUND_BULLISH_DRIVERS)
        if any(d.name == "Bullish Pattern at Key Support" for d in bull_rev) \
                and len(bull_rev) >= 2:
            return MarketThesis.BULLISH_REVERSAL_AT_SUPPORT, bull_rev

        bear_rev = self._active_drivers(r, RANGE_BOUND_BEARISH_DRIVERS)
        if any(d.name == "Bearish Pattern at Key Resistance" for d in bear_rev) \
                and len(bear_rev) >= 2:
            return MarketThesis.BEARISH_REVERSAL_AT_RESISTANCE, bear_rev

        # --- Breakout / Breakdown ---
        bull_bo = self._active_drivers(r, BREAKOUT_BULLISH_DRIVERS)
        if bull_bo and (
            r.initial_balance_signal == "IB Breakout"
            or "Acceptance Above" in r.market_profile_signal
        ):
            return MarketThesis.BULLISH_BREAKOUT_ATTEMPT, bull_bo

        bear_bo = self._active_drivers(r, BREAKOUT_BEARISH_DRIVERS)
        if bear_bo and (
            r.initial_balance_signal == "IB Breakdown"
            or "Acceptance Below" in r.market_profile_signal
        ):
            return MarketThesis.BEARISH_BREAKDOWN_ATTEMPT, bear_bo

        # --- Trend continuation ---
        bull_tr = self._active_drivers(r, TRENDING_BULL_DRIVERS)
        if getattr(r, "market_structure", "") == "Trending Up" and len(bull_tr) > 2:
            return MarketThesis.BULLISH_TREND_CONTINUATION, bull_tr

        bear_tr = self._active_drivers(r, TRENDING_BEAR_DRIVERS)
        if getattr(r, "market_structure", "") == "Trending Down" and len(bear_tr) > 2:
            return MarketThesis.BEARISH_TREND_CONTINUATION, bear_tr

        # --- Default fallbacks ---
        if (getattr(r, "market_regime_str", "") == "High Volatility"
                or (bull_tr and bear_tr)):
            return MarketThesis.HIGH_VOLATILITY_CHOPPY, bull_tr + bear_tr

        if getattr(r, "market_structure", "") == "Balancing":
            return MarketThesis.BALANCING_RANGE_BOUND, []

        return MarketThesis.INDETERMINATE, []

    # ------------------------------------------------------------------
    # Signal active check — translated from IsSignalActive()
    # ------------------------------------------------------------------

    @staticmethod
    def _is_signal_active(r: AnalysisResult, name: str) -> bool:
        """
        Translated 1:1 from IsSignalActive() in ThesisSynthesizer.cs.
        All 30 driver evaluations preserved exactly.
        """
        is_bull_pattern   = "Bullish" in r.candle_signal_5min
        is_bear_pattern   = "Bearish" in r.candle_signal_5min
        at_support        = (r.day_range_signal == "Near Low"
                             or r.vwap_band_signal == "At Lower Band"
                             or "VAL" in r.market_profile_signal)
        at_resistance     = (r.day_range_signal == "Near High"
                             or r.vwap_band_signal == "At Upper Band"
                             or "VAH" in r.market_profile_signal)
        vol_confirmed     = r.volume_signal == "Volume Burst"
        not_strong_trend  = "Trend" not in r.market_thesis.value

        match name:
            case "Bullish Pattern at Key Support":
                return is_bull_pattern and at_support
            case "Bearish Pattern at Key Resistance":
                return is_bear_pattern and at_resistance
            case "Bullish Pattern with Volume Confirmation":
                return is_bull_pattern and vol_confirmed
            case "Bearish Pattern with Volume Confirmation":
                return is_bear_pattern and vol_confirmed
            case "Bullish Pattern (Standalone)":
                return is_bull_pattern and not at_support and not vol_confirmed
            case "Bearish Pattern (Standalone)":
                return is_bear_pattern and not at_resistance and not vol_confirmed
            case "Aggressive Buying Pressure":
                return r.micro_flow_signal == "Aggressive Buying"
            case "Aggressive Selling Pressure":
                return r.micro_flow_signal == "Aggressive Selling"
            case "Institutional Intent is Bullish":
                return "Bullish" in getattr(r, "institutional_intent", "")
            case "Institutional Intent is Bearish":
                return "Bearish" in getattr(r, "institutional_intent", "")
            case "Price above VWAP":
                return r.price_vs_vwap == "Above VWAP"
            case "Price below VWAP":
                return r.price_vs_vwap == "Below VWAP"
            case "5m EMA confirms bullish trend":
                return r.ema_signal_5min == "Bullish Cross"
            case "5m EMA confirms bearish trend":
                return r.ema_signal_5min == "Bearish Cross"
            case "Bullish Trend Continuation":
                return (r.active_thesis == "Bullish_Trend_Continuation"
                        and r.ltp > r.active_thesis_entry
                        and r.price_vs_vwap == "Above VWAP")
            case "Bearish Trend Continuation":
                return (r.active_thesis == "Bearish_Trend_Continuation"
                        and r.ltp < r.active_thesis_entry
                        and r.price_vs_vwap == "Below VWAP")
            case "OI confirms new longs":
                return r.oi_signal == "Long Buildup"
            case "OI confirms new shorts":
                return r.oi_signal == "Short Buildup"
            case "High OTM Call Gamma":
                return getattr(r, "gamma_signal", "") == "High OTM Call Gamma"
            case "High OTM Put Gamma":
                return getattr(r, "gamma_signal", "") == "High OTM Put Gamma"
            case "Bullish Skew Divergence (Full)":
                return "Bullish" in r.iv_signal and not not_strong_trend
            case "Bearish Skew Divergence (Full)":
                return "Bearish" in r.iv_signal and not not_strong_trend
            case "True Acceptance Above Y-VAH":
                return r.market_profile_signal == "True Acceptance Above Y-VAH"
            case "True Acceptance Below Y-VAL":
                return r.market_profile_signal == "True Acceptance Below Y-VAL"
            case "Look Above and Fail at Y-VAH":
                return r.market_profile_signal == "Look Above and Fail at Y-VAH"
            case "Look Below and Fail at Y-VAL":
                return r.market_profile_signal == "Look Below and Fail at Y-VAL"
            case "IB breakout is extending":
                return r.initial_balance_signal == "IB Extension Up"
            case "IB breakdown is extending":
                return r.initial_balance_signal == "IB Extension Down"
            case "Bullish Breakout on Volume Burst":
                return vol_confirmed
            case "Bearish Breakdown on Volume Burst":
                return vol_confirmed
            case "Option Breakout Setup":
                return getattr(r, "volatility_state_signal", "") == "IV Squeeze Setup"
            case "Range Contraction":
                return r.atr_signal_5min == "Vol Contracting"
            case "Bullish OBV Div at range low":
                return ("Bullish" in r.obv_div_5min
                        and at_support and not not_strong_trend)
            case "Bearish OBV Div at range high":
                return ("Bearish" in r.obv_div_5min
                        and at_resistance and not not_strong_trend)
            case "Bullish RSI Div at range low":
                return ("Bullish" in r.rsi_signal_5min
                        and at_support and not not_strong_trend)
            case "Bearish RSI Div at range high":
                return ("Bearish" in r.rsi_signal_5min
                        and at_resistance and not not_strong_trend)
            case "Price Above GEX Flip Point (Bullish Hedging Flow)":
                return r.gex_flip_point > 0 and r.ltp > r.gex_flip_point
            case "Price Below GEX Flip Point (Bearish Hedging Flow)":
                return r.gex_flip_point > 0 and r.ltp < r.gex_flip_point
            case "Net GEX is Negative (Market Makers are Short Gamma, Volatility Amplified)":
                return r.net_gex < 0
            case "Net GEX is Positive (Volatility Dampened)":
                return r.net_gex > 0
            case "Price Approaching Max GEX Level (Pinning Risk)":
                return (r.max_gex_level > 0
                        and abs(r.ltp - r.max_gex_level) < r.ltp * 0.001)
            case _:
                return False

    def _active_drivers(
        self,
        r: AnalysisResult,
        drivers: List[SignalDriver],
    ) -> List[SignalDriver]:
        return [
            d for d in drivers
            if d.is_enabled and self._is_signal_active(r, d.name)
        ]

    # ------------------------------------------------------------------
    # Dominant player — translated from DetermineDominantPlayer()
    # ------------------------------------------------------------------

    @staticmethod
    def _determine_dominant_player(r: AnalysisResult) -> DominantPlayer:
        buyers   = 0
        sellers  = 0

        if r.price_vs_vwap == "Above VWAP":    buyers  += 2
        if r.price_vs_vwap == "Below VWAP":    sellers += 2
        if r.ema_signal_5min == "Bullish Cross": buyers += 1
        if r.ema_signal_5min == "Bearish Cross": sellers += 1
        if r.rsi_5min > 60:                    buyers  += 1
        if r.rsi_5min < 40:                    sellers += 1
        if r.oi_signal == "Long Buildup":      buyers  += 2
        if r.oi_signal == "Short Buildup":     sellers += 2
        if r.oi_signal == "Short Covering":    buyers  += 1
        if r.oi_signal == "Long Unwinding":    sellers += 1

        if buyers > sellers * 1.5:   return DominantPlayer.BUYERS
        if sellers > buyers * 1.5:   return DominantPlayer.SELLERS
        return DominantPlayer.BALANCE

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _confidence_score(drivers: List[SignalDriver]) -> int:
        if not drivers:
            return 0
        return sum(d.weight for d in drivers)

    @staticmethod
    def _narrative(r: AnalysisResult) -> str:
        return (
            f"Playbook: {r.final_trade_signal}. "
            f"Drivers: {len(r.bullish_drivers)} bullish vs "
            f"{len(r.bearish_drivers)} bearish. "
            f"Confidence: {r.conviction_score}."
        )
