"""
analysis/gamma_trap_detector.py

GammaTrapDetector — detects the Gamma Trap entry setup.

The setup (from seller panel):
  When price cleanly clears a critical resistance/support level, option sellers
  are forced to "firefight" by aggressively buying back their short legs.
  The resulting wave of forced short-covering generates a rapid 15–20 point
  ATM premium spike — the exact entry window for an ATM option buyer.

Detection logic
---------------
Trigger: a 3m candle CLOSES beyond a structural level by ≥ self._cfg.breach_margin_pct
         with volume ≥ VOLUME_SURGE_MULTIPLIER × recent average.

Level priority (highest conviction first):
  1. PDH / PDL / PDC           — prior session, strength = 3
  2. OR High / OR Low          — intraday, strength = 2
  3. Prev VAH / VAL / POC      — prior session profile, strength = 2
  4. 15m Swing High / Low      — intraday, strength = 2
  5. 3m Swing High / Low       — intraday, strength = 1
  6. Call Wall / Put Wall      — OI context only, lowest weight

Cooldown: after a signal fires for an instrument, suppress the same direction
for self._cfg.cooldown_candles × 3 minutes to avoid double-entries on the same move.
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
from config.settings import GammaTrapSettings, SessionBiasSettings

IST = ZoneInfo("Asia/Kolkata")
logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# Tuning
# ------------------------------------------------------------------
# Constants loaded from GammaTrapSettings at __init__ time.
_OI_LEVEL_TYPES = {StructureLevelType.CALL_WALL, StructureLevelType.PUT_WALL}


class GammaTrapDetector:
    """
    Subscribes to StructureUpdateEvent.
    On each update, checks the most recent 3m candle against all active
    structural levels. Fires BuyerSignalEvent when a clean breach + volume
    surge is detected.
    """

    def __init__(
        self,
        bus: EventBus,
        state: StateManager,
        cfg: GammaTrapSettings = None,
        bias_cfg: SessionBiasSettings = None,
    ) -> None:
        self._bus      = bus
        self._state    = state
        self._cfg      = cfg or GammaTrapSettings()
        self._bias_cfg = bias_cfg

        # Last signal timestamp per (security_id, direction) for cooldown
        self._last_signal: Dict[Tuple[str, str], datetime] = {}

        bus.subscribe(StructureUpdateEvent, self._on_structure_update)

    async def _on_structure_update(self, event: StructureUpdateEvent) -> None:
        snap = event.snapshot
        state = self._state.get(snap.security_id)
        if not state:
            return

        candles_3m = state.candles.get(3, [])
        if len(candles_3m) < self._cfg.volume_lookback + 1:
            return  # not enough history yet

        last_candle = candles_3m[-1]
        avg_volume  = self._avg_volume(candles_3m[-(self._cfg.volume_lookback + 1):-1])

        for level in snap.levels:
            if level.is_broken:
                continue

            signal = self._check_breach(
                snap, last_candle, level, avg_volume
            )
            if signal is None:
                continue

            # Session bias gate
            if not SessionBiasFilter.apply(signal, cfg=self._bias_cfg):
                logger.debug(
                    f"[GammaTrap] {snap.symbol} signal suppressed by "
                    f"session bias (phase={signal.phase.value})"
                )
                continue

            # Cooldown gate
            cooldown_key = (snap.security_id, signal.direction)
            last_ts = self._last_signal.get(cooldown_key)
            if last_ts:
                elapsed_candles = self._candles_since(candles_3m, last_ts)
                if elapsed_candles < self._cfg.cooldown_candles:
                    logger.debug(
                        f"[GammaTrap] {snap.symbol} cooldown active "
                        f"({elapsed_candles}/{self._cfg.cooldown_candles} candles)"
                    )
                    continue

            self._last_signal[cooldown_key] = last_candle.timestamp
            logger.info(
                f"[GammaTrap] *** {signal.signal_type.value} *** "
                f"{snap.symbol} @ {signal.triggered_price:.0f} | "
                f"level={level.label} | "
                f"conf={signal.final_confidence:.0%} ({signal.confidence_label}) | "
                f"phase={signal.phase.value}"
            )
            await self._bus.publish(BuyerSignalEvent(signal=signal))

    # ------------------------------------------------------------------
    # Breach check
    # ------------------------------------------------------------------

    def _check_breach(
        self,
        snap: StructureSnapshot,
        candle: Candle,
        level: StructureLevel,
        avg_volume: float,
    ) -> Optional[BuyerSignal]:
        """
        Returns a BuyerSignal if this candle constitutes a clean breach
        of the level, else None.
        """
        margin = level.price * self._cfg.breach_margin_pct
        volume_ok = avg_volume == 0 or candle.volume >= avg_volume * self._cfg.volume_surge_multiplier

        # Bullish breach — candle closes cleanly above a resistance level
        bullish_level_types = {
            StructureLevelType.PREV_DAY_HIGH,
            StructureLevelType.PREV_SESSION_VAH,
            StructureLevelType.OR_HIGH,
            StructureLevelType.SWING_HIGH,
            StructureLevelType.CONSOL_HIGH,
            StructureLevelType.CALL_WALL,
        }
        # Bearish breach — candle closes cleanly below a support level
        bearish_level_types = {
            StructureLevelType.PREV_DAY_LOW,
            StructureLevelType.PREV_SESSION_VAL,
            StructureLevelType.OR_LOW,
            StructureLevelType.SWING_LOW,
            StructureLevelType.CONSOL_LOW,
            StructureLevelType.PUT_WALL,
        }
        # PDC and POC act as both support and resistance
        neutral_types = {
            StructureLevelType.PREV_DAY_CLOSE,
            StructureLevelType.PREV_SESSION_POC,
        }

        signal_type: Optional[BuyerSignalType] = None

        if level.level_type in bullish_level_types or level.level_type in neutral_types:
            if candle.close > level.price + margin and volume_ok:
                signal_type = BuyerSignalType.GAMMA_TRAP_BULL

        if signal_type is None and (
            level.level_type in bearish_level_types or level.level_type in neutral_types
        ):
            if candle.close < level.price - margin and volume_ok:
                signal_type = BuyerSignalType.GAMMA_TRAP_BEAR

        if signal_type is None:
            return None

        # Confidence from level strength, capped for OI levels
        raw_conf = self._cfg.strength_confidence.get(level.strength, 0.5)
        if level.level_type in _OI_LEVEL_TYPES:
            raw_conf = min(raw_conf, self._cfg.oi_confidence_cap)

        return BuyerSignal(
            signal_type=signal_type,
            security_id=snap.security_id,
            symbol=snap.symbol,
            timestamp=candle.timestamp,
            triggered_price=candle.close,
            trigger_level=level,
            phase=SessionBiasFilter.current_phase(),
            raw_confidence=raw_conf,
            session_multiplier=1.0,   # filled by SessionBiasFilter.apply()
            final_confidence=raw_conf,
            mtf_aligned=(
                (signal_type == BuyerSignalType.GAMMA_TRAP_BULL and snap.trend_15m >= 0)
                or
                (signal_type == BuyerSignalType.GAMMA_TRAP_BEAR and snap.trend_15m <= 0)
            ),
            notes=(
                f"3m close {candle.close:.0f} vs {level.label} | "
                f"vol {candle.volume:,} ({candle.volume/max(avg_volume,1):.1f}× avg)"
            ),
        )

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _avg_volume(candles: list) -> float:
        if not candles:
            return 0.0
        return sum(c.volume for c in candles) / len(candles)

    @staticmethod
    def _candles_since(candles: list, ts: datetime) -> int:
        """Count candles that closed after ts."""
        return sum(1 for c in candles if c.timestamp > ts)
