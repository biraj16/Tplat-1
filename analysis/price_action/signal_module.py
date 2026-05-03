"""
analysis/price_action/signal_module.py

Price Action Signal Module — event-driven orchestrator.

This is the Phase 2 equivalent of AnalysisService.cs.
It subscribes to CandleClosedEvent and TickEvent and runs
all price action analysis in the correct order.

Processing pipeline on CandleClosedEvent (5-min):
  1. Update indicators (EMA, RSI, ATR, OBV)
  2. Update market profile
  3. Run candle pattern recognition
  4. Calculate all price action signals
  5. Run thesis synthesis
  6. Publish AnalysisResultEvent

Processing pipeline on TickEvent:
  1. Update micro flow
  2. Update live EMA signal (using forming-candle price)
  3. Update LTP-dependent signals (VWAP bands, day range)

Subscribes to: CandleClosedEvent, TickEvent, SessionEvent
Publishes:     AnalysisResultEvent
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Dict, List, Optional
from zoneinfo import ZoneInfo

from data.events import (
    AnalysisResultEvent,
    CandleClosedEvent,
    EventBus,
    SessionEvent,
    TickEvent,
)
from data.models import MarketPhase
from data.state import TIMEFRAMES, StateManager

from analysis.price_action.indicators import (
    calculate_atr,
    calculate_atr_signal,
    calculate_obv,
    calculate_rsi,
    detect_obv_divergence,
    detect_rsi_divergence,
    update_ema_state,
    calculate_ema_signal,
    warmup_ema_from_candles,
)
from analysis.price_action.candle_patterns import (
    analyze_open_type,
    recognize_pattern,
)
from analysis.price_action.market_profile import (
    LiveMarketProfile,
    daily_bias_from_profiles,
    get_tick_size,
    price_vs_yesterday,
)
from analysis.price_action.signals import (
    analyze_micro_flow,
    calculate_oi_signal,
    calculate_price_action_signals,
    calculate_volume_signal,
    calculate_vwap_bands,
    calculate_market_regime,
    calculate_volatility_state,
    calculate_institutional_intent,
)
from analysis.price_action.thesis import ThesisSynthesizer

logger = logging.getLogger(__name__)
IST = ZoneInfo("Asia/Kolkata")

# Timeframes on which heavier analysis runs
_HEAVY_TF  = 5    # 5-minute: full analysis + thesis
_LIGHT_TF  = 1    # 1-minute: indicators + patterns only


class PriceActionModule:
    """
    Event-driven Phase 2 price action analysis.

    One instance serves all tracked instruments.
    Per-instrument state lives in StateManager.
    """

    def __init__(
        self,
        bus: EventBus,
        state: StateManager,
        short_ema: int = 9,
        long_ema:  int = 21,
        rsi_period: int = 14,
        atr_period: int = 14,
        rsi_lookback: int = 5,
        obv_lookback: int = 5,
        vol_history_len: int = 20,
        vol_burst_mult: float = 2.0,
    ) -> None:
        self._bus      = bus
        self._state    = state
        self._synth    = ThesisSynthesizer()

        # Indicator params
        self._short_ema      = short_ema
        self._long_ema       = long_ema
        self._rsi_period     = rsi_period
        self._atr_period     = atr_period
        self._rsi_lookback   = rsi_lookback
        self._obv_lookback   = obv_lookback
        self._vol_history    = vol_history_len
        self._vol_burst      = vol_burst_mult

        # Live Market Profiles — one per instrument
        self._profiles: Dict[str, LiveMarketProfile] = {}

        # Subscribe to events
        bus.subscribe(CandleClosedEvent, self.on_candle_closed)
        bus.subscribe(TickEvent,         self.on_tick)
        bus.subscribe(SessionEvent,      self.on_session)

    # ------------------------------------------------------------------
    # Session reset
    # ------------------------------------------------------------------

    async def on_session(self, event: SessionEvent) -> None:
        if event.event_type == "OPEN":
            for sid, inst_state in self._state._instruments.items():
                # Reset intraday state
                self._state.reset_intraday(sid)
                # New live profile for this session
                tick_sz = get_tick_size(inst_state.instrument_type)
                self._profiles[sid] = LiveMarketProfile(tick_size=tick_sz)
                # Run daily bias from historical profiles
                if inst_state.historical_profiles:
                    structure, bias = daily_bias_from_profiles(
                        inst_state.historical_profiles
                    )
                    inst_state.result.market_narrative = (
                        f"Daily bias: {bias} | Structure: {structure}"
                    )
                    # Warm up EMAs from any available candles
                    for tf in TIMEFRAMES:
                        candles = inst_state.get_candles(tf)
                        if candles:
                            warmup_ema_from_candles(
                                candles, self._short_ema, self._long_ema,
                                inst_state.price_ema[tf], use_vwap=False
                            )
                            warmup_ema_from_candles(
                                candles, self._short_ema, self._long_ema,
                                inst_state.vwap_ema[tf], use_vwap=True
                            )
            logger.info("[PriceAction] Session reset complete.")

    # ------------------------------------------------------------------
    # Tick handler — lightweight, runs on every tick
    # ------------------------------------------------------------------

    async def on_tick(self, event: TickEvent) -> None:
        tick  = event.tick
        inst  = self._state.get(tick.security_id)
        if not inst:
            return

        # Update micro flow
        inst.result.micro_flow_signal = analyze_micro_flow(inst.recent_ticks)

        # Live forming-candle price for EMA signal
        forming_ticks = inst.forming_ticks.get(_HEAVY_TF, [])
        if forming_ticks:
            cum_pv  = sum(t.price * t.volume for t in forming_ticks)
            cum_vol = sum(t.volume for t in forming_ticks)
            forming_price = (cum_pv / cum_vol) if cum_vol > 0 else tick.ltp
        else:
            forming_price = tick.ltp

        # Update live EMA signals using forming price
        for tf in [1, 5]:
            candles = inst.get_candles(tf)
            if candles:
                inst.result.ema_signal_5min = calculate_ema_signal(
                    candles, inst.price_ema[tf],
                    self._short_ema, self._long_ema,
                    use_vwap=False,
                    forming_ticks_price=forming_price,
                )
                inst.result.vwap_ema_5min = calculate_ema_signal(
                    candles, inst.vwap_ema[tf],
                    self._short_ema, self._long_ema,
                    use_vwap=True,
                    forming_ticks_price=inst.result.vwap,
                )

        # Day range + VWAP band (needs LTP)
        candles_5 = inst.get_candles(5)
        if candles_5:
            inst.result.price_vs_vwap, inst.result.price_vs_close, inst.result.day_range_signal = \
                calculate_price_action_signals(
                    ltp=tick.ltp,
                    vwap=inst.result.vwap,
                    prev_close=candles_5[0].open if candles_5 else 0.0,
                    day_high=max(c.high for c in candles_5),
                    day_low=min(c.low  for c in candles_5),
                )

            band_signal, upper_band, lower_band = calculate_vwap_bands(
                tick.ltp, candles_5
            )
            inst.result.vwap_band_signal  = band_signal
            inst.result.vwap_upper_band   = upper_band
            inst.result.vwap_lower_band   = lower_band

    # ------------------------------------------------------------------
    # Candle closed — full analysis pipeline
    # ------------------------------------------------------------------

    async def on_candle_closed(self, event: CandleClosedEvent) -> None:
        sid = event.security_id
        tf  = event.tf_minutes
        inst = self._state.get(sid)
        if not inst:
            return

        candles = inst.get_candles(tf)
        if not candles:
            return

        closed = candles[-1]

        # ---- 1. Update market profile (all timeframes feed it) ----
        profile = self._profiles.get(sid)
        if not profile:
            tick_sz = get_tick_size(inst.instrument_type)
            profile = LiveMarketProfile(tick_size=tick_sz)
            self._profiles[sid] = profile

        if tf == 5:
            # Profile is fed from 5-min candles
            profile.update(closed)

        # ---- 2. Indicators ----
        # EMA
        update_ema_state(
            closed, inst.price_ema[tf],
            self._short_ema, self._long_ema, use_vwap=False
        )
        update_ema_state(
            closed, inst.vwap_ema[tf],
            self._short_ema, self._long_ema, use_vwap=True
        )

        # RSI
        rsi = calculate_rsi(candles, inst.rsi_state[tf], self._rsi_period)

        # ATR
        calculate_atr(candles, inst.atr_state[tf], self._atr_period)

        # OBV
        calculate_obv(candles, inst.obv_state[tf])

        # ---- 3. Signals onto result ----
        result = inst.result

        if tf == 1:
            result.rsi_1min = rsi
            result.atr_1min = inst.atr_state[tf].current_atr
            result.obv_1min = inst.obv_state[tf].current_obv
            result.rsi_signal_1min = detect_rsi_divergence(
                candles, inst.rsi_state[tf], self._rsi_lookback
            )
            result.obv_div_1min = detect_obv_divergence(
                candles, inst.obv_state[tf], self._obv_lookback
            )
            result.ema_signal_1min  = calculate_ema_signal(
                candles, inst.price_ema[tf],
                self._short_ema, self._long_ema,
            )
            result.vwap_ema_1min = calculate_ema_signal(
                candles, inst.vwap_ema[tf],
                self._short_ema, self._long_ema, use_vwap=True,
            )
            result.candle_signal_1min, inst.active_pattern = recognize_pattern(
                candles, result, inst.active_pattern
            )
            result.open_type_signal = analyze_open_type(candles)

        elif tf == 5:
            result.rsi_5min = rsi
            result.atr_5min = inst.atr_state[tf].current_atr
            result.obv_5min = inst.obv_state[tf].current_obv
            result.rsi_signal_5min = detect_rsi_divergence(
                candles, inst.rsi_state[tf], self._rsi_lookback
            )
            result.obv_div_5min = detect_obv_divergence(
                candles, inst.obv_state[tf], self._obv_lookback
            )
            result.ema_signal_5min = calculate_ema_signal(
                candles, inst.price_ema[tf],
                self._short_ema, self._long_ema,
            )
            result.vwap_ema_5min = calculate_ema_signal(
                candles, inst.vwap_ema[tf],
                self._short_ema, self._long_ema, use_vwap=True,
            )
            result.atr_signal_5min = calculate_atr_signal(inst.atr_state[tf])
            result.candle_signal_5min, inst.active_pattern = recognize_pattern(
                candles, result, inst.active_pattern
            )

            # Volume
            vol_sig, cur_vol, avg_vol = calculate_volume_signal(
                candles, self._vol_history, self._vol_burst
            )
            result.volume_signal  = vol_sig
            result.current_volume = cur_vol
            result.avg_volume     = avg_vol

            # OI signal
            result.oi_signal = calculate_oi_signal(candles)

            # Market regime
            regime_str = calculate_market_regime(inst.atr_state[tf])
            result.market_narrative = regime_str   # temporary — overwritten by thesis

            # Volatility state
            result.set_signal(
                "iv_signal",
                calculate_volatility_state(result.atr_signal_5min, result.iv_rank),
            )

            # Market profile signals
            result.initial_balance_signal = profile.get_ib_signal(result.ltp)

            # Yesterday's profile reference
            prev_day = (
                inst.historical_profiles[0]
                if inst.historical_profiles else None
            )
            result.market_profile_signal = price_vs_yesterday(result.ltp, prev_day)

            # Developing POC/VAH/VAL from live profile
            result.market_profile_signal = (
                result.market_profile_signal or
                f"POC:{profile.poc:.0f} VAH:{profile.vah:.0f} VAL:{profile.val:.0f}"
            )

            # Daily bias
            if inst.historical_profiles:
                structure, bias = daily_bias_from_profiles(inst.historical_profiles)
                # Store on result for thesis driver evaluation
                inst.result.__dict__["market_structure"] = structure
                inst.result.__dict__["daily_bias"]       = bias

            # ---- 4. Thesis synthesis (5-min only) ----
            is_opening = self._state.current_phase == MarketPhase.OPENING
            self._synth.synthesize(result, is_opening_phase=is_opening)

            # ---- 5. Publish ----
            await self._bus.publish(AnalysisResultEvent(result=result))
            logger.debug(
                f"[PriceAction] {result.symbol} 5m: "
                f"thesis={result.final_trade_signal} "
                f"conviction={result.conviction_score}"
            )

        elif tf == 15:
            result.ema_signal_15min = calculate_ema_signal(
                candles, inst.price_ema[tf],
                self._short_ema, self._long_ema,
            )
            result.vwap_ema_15min = calculate_ema_signal(
                candles, inst.vwap_ema[tf],
                self._short_ema, self._long_ema, use_vwap=True,
            )
