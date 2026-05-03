"""
analysis/chop_breakout_detector.py

ChopBreakoutDetector — detects the stop-cascade entry setup.

The setup (from seller panel):
  Option sellers tighten their stop-losses in choppy markets (e.g. 100% → 30%
  of premium). When the market breaks out of the chop zone and the 15m
  structure aligns, those tightened stops trigger in cascade — generating
  an accelerated, high-probability directional burst.

Two-stage detection
-------------------
Stage 1 (chop regime) — declared by StructureEngine when:
  - ≥ 5 consecutive 3m candles with body < 35% of range
  - Total zone range < 1.5× avg candle range

Stage 2 (breakout confirmation) — fired when:
  - A 3m candle BODY (not just wick) exceeds 2× the average chop candle body
  - The candle CLOSES outside the chop zone with self._cfg.breach_margin_pct clearance
  - 15m trend direction is confirmed by MultiTimeframeAligner

Cooldown: 5 candles (15 minutes) per direction after a signal fires.

MultiTimeframeAligner
---------------------
Bundled in this file — a simple check that the 15m candle structure
(trend_15m from StructureEngine) agrees with the breakout direction.
When it doesn't agree, raw_confidence is penalised by 0.2 and the signal
is noted as mtf_aligned=False. The signal still fires (markets can break
against the 15m trend) but with lower confidence.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Dict, Optional, Tuple

from zoneinfo import ZoneInfo

from data.events import BuyerSignalEvent, EventBus, StructureUpdateEvent
from data.models import (
    BuyerSignal,
    BuyerSignalType,
    Candle,
    MarketPhase,
    StructureLevel,
    StructureLevelType,
    StructureSnapshot,
)
from data.state import StateManager
from analysis.session_bias_filter import SessionBiasFilter
from config.settings import ChopBreakoutSettings, SessionBiasSettings

IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Tuning
# ------------------------------------------------------------------
# Constants loaded from ChopBreakoutSettings at __init__ time.


class MultiTimeframeAligner:
    """
    Stateless helper.
    Checks whether the 15m structure (from StructureSnapshot.trend_15m)
    agrees with the proposed trade direction.
    Returns (aligned: bool, adjusted_confidence: float).
    """

    @staticmethod
    def check(
        snap: StructureSnapshot,
        signal_type: BuyerSignalType,
        raw_confidence: float,
        mtf_penalty: float = 0.20,
    ) -> Tuple[bool, float]:
        """
        +1 trend_15m = bullish, -1 = bearish, 0 = neutral.
        Neutral is treated as agreeing with either direction (no penalty).
        mtf_penalty comes from ChopBreakoutSettings.mtf_penalty.
        """
        is_bull = signal_type == BuyerSignalType.CHOP_BREAKOUT_BULL
        trend   = snap.trend_15m

        if trend == 0:
            return True, raw_confidence   # neutral — no penalty

        aligned = (is_bull and trend == 1) or (not is_bull and trend == -1)
        adjusted = raw_confidence if aligned else max(raw_confidence - mtf_penalty, 0.0)
        return aligned, adjusted


class ChopBreakoutDetector:
    """
    Subscribes to StructureUpdateEvent.
    Fires BuyerSignalEvent when a confirmed chop breakout is detected.
    """

    def __init__(
        self,
        bus: EventBus,
        state: StateManager,
        cfg: ChopBreakoutSettings = None,
        bias_cfg: SessionBiasSettings = None,
    ) -> None:
        self._bus      = bus
        self._state    = state
        self._cfg      = cfg or ChopBreakoutSettings()
        self._bias_cfg = bias_cfg

        # Cooldown: (security_id, direction) → timestamp of last signal
        self._last_signal: Dict[Tuple[str, str], datetime] = {}

        bus.subscribe(StructureUpdateEvent, self._on_structure_update)

    async def _on_structure_update(self, event: StructureUpdateEvent) -> None:
        snap = event.snapshot
        state = self._state.get(snap.security_id)
        if not state:
            return

        # Stage 1: is there an active chop zone?
        if not snap.chop_high or not snap.chop_low:
            return
        if snap.chop_candle_count < self._cfg.min_chop_candles:
            return

        candles_3m = state.candles.get(3, [])
        if len(candles_3m) < self._cfg.min_chop_candles + 2:
            return

        last_candle = candles_3m[-1]

        # Stage 2: is this candle a breakout?
        signal = self._check_breakout(snap, last_candle, candles_3m)
        if signal is None:
            return

        # Multi-timeframe alignment check
        aligned, adj_conf = MultiTimeframeAligner.check(
            snap, signal.signal_type, signal.raw_confidence,
            mtf_penalty=self._cfg.mtf_penalty,
        )
        signal.mtf_aligned    = aligned
        signal.raw_confidence = adj_conf

        if not aligned:
            logger.debug(
                f"[ChopBreakout] {snap.symbol} 15m trend disagrees — "
                f"confidence penalised to {adj_conf:.0%}"
            )

        # Session bias gate
        if not SessionBiasFilter.apply(signal, cfg=self._bias_cfg):
            logger.debug(
                f"[ChopBreakout] {snap.symbol} suppressed by session bias "
                f"(phase={signal.phase.value})"
            )
            return

        # Cooldown gate
        cooldown_key = (snap.security_id, signal.direction)
        last_ts = self._last_signal.get(cooldown_key)
        if last_ts:
            elapsed = self._candles_since(candles_3m, last_ts)
            if elapsed < self._cfg.cooldown_candles:
                logger.debug(
                    f"[ChopBreakout] {snap.symbol} cooldown "
                    f"({elapsed}/{self._cfg.cooldown_candles})"
                )
                return

        self._last_signal[cooldown_key] = last_candle.timestamp
        logger.info(
            f"[ChopBreakout] *** {signal.signal_type.value} *** "
            f"{snap.symbol} @ {signal.triggered_price:.0f} | "
            f"chop {snap.chop_low:.0f}–{snap.chop_high:.0f} "
            f"({snap.chop_candle_count} candles, "
            f"{signal.chop_range_pts:.0f} pts) | "
            f"MTF={'✓' if aligned else '✗'} | "
            f"conf={signal.final_confidence:.0%} ({signal.confidence_label}) | "
            f"phase={signal.phase.value}"
        )
        await self._bus.publish(BuyerSignalEvent(signal=signal))

    # ------------------------------------------------------------------

    def _check_breakout(
        self,
        snap: StructureSnapshot,
        candle: Candle,
        candles_3m: list,
    ) -> Optional[BuyerSignal]:
        """
        Returns BuyerSignal if last candle breaks out of chop zone, else None.
        """
        chop_candles = candles_3m[-(snap.chop_candle_count + 1):-1]
        if not chop_candles:
            return None

        avg_chop_body = sum(
            abs(c.close - c.open) for c in chop_candles
        ) / len(chop_candles)

        this_body  = abs(candle.close - candle.open)
        margin     = snap.chop_high * self._cfg.breach_margin_pct
        chop_range = snap.chop_high - snap.chop_low

        body_surge = avg_chop_body > 0 and this_body >= avg_chop_body * self._cfg.breakout_body_multiplier

        # Determine the chop zone level that was breached
        breakout_level: Optional[StructureLevel] = None
        signal_type: Optional[BuyerSignalType] = None

        if candle.close > snap.chop_high + margin and body_surge:
            signal_type = BuyerSignalType.CHOP_BREAKOUT_BULL
            # Find the CONSOL_HIGH level in snapshot
            breakout_level = next(
                (lv for lv in snap.levels
                 if lv.level_type == StructureLevelType.CONSOL_HIGH),
                StructureLevel(
                    level_type=StructureLevelType.CONSOL_HIGH,
                    price=snap.chop_high,
                ),
            )

        elif candle.close < snap.chop_low - margin and body_surge:
            signal_type = BuyerSignalType.CHOP_BREAKOUT_BEAR
            breakout_level = next(
                (lv for lv in snap.levels
                 if lv.level_type == StructureLevelType.CONSOL_LOW),
                StructureLevel(
                    level_type=StructureLevelType.CONSOL_LOW,
                    price=snap.chop_low,
                ),
            )

        if signal_type is None or breakout_level is None:
            return None

        notes = (
            f"Chop {snap.chop_low:.0f}–{snap.chop_high:.0f} "
            f"({snap.chop_candle_count} candles, {chop_range:.0f} pts) | "
            f"breakout body {this_body:.0f} vs avg {avg_chop_body:.0f} "
            f"({this_body/max(avg_chop_body,1):.1f}×)"
        )

        return BuyerSignal(
            signal_type=signal_type,
            security_id=snap.security_id,
            symbol=snap.symbol,
            timestamp=candle.timestamp,
            triggered_price=candle.close,
            trigger_level=breakout_level,
            phase=SessionBiasFilter.current_phase(),
            raw_confidence=self._cfg.base_confidence,
            session_multiplier=1.0,
            final_confidence=self._cfg.base_confidence,
            chop_duration_candles=snap.chop_candle_count,
            chop_range_pts=chop_range,
            notes=notes,
        )

    @staticmethod
    def _candles_since(candles: list, ts: datetime) -> int:
        return sum(1 for c in candles if c.timestamp > ts)
