"""
analysis/session_bias_filter.py

SessionBiasFilter — time-of-day confidence multiplier for buyer signals.

The seller panel confirmed that gamma risk peaks after 14:00 IST, making
late-afternoon structural breaks the most explosive and easiest to ride.
This filter encodes that edge as a multiplier applied to every raw buyer
signal before it is published.

Phase multipliers
-----------------
  PRE_OPEN       → 0.0   (no trading)
  OPENING        → 0.7   (9:15–9:45, false breakouts common, de-weighted)
  NORMAL         → 1.0   (baseline)
  LATE_EXPANSION → 1.4   (14:00–15:00, seller gamma peaks — highest edge)
  CLOSING        → 0.6   (15:00–15:30, spreads widen, theta decay accelerates)

Minimum confidence gate: signals below MIN_RAW_CONFIDENCE are suppressed
entirely regardless of session multiplier.
"""

from __future__ import annotations

from datetime import datetime, time

from zoneinfo import ZoneInfo

from data.models import BuyerSignal, MarketPhase
from config.settings import SessionBiasSettings

IST = ZoneInfo("Asia/Kolkata")

# Phase boundaries (IST)
_OPENING_START    = time(9,  15)
_OPENING_END      = time(9,  45)
_LATE_EXP_START   = time(14,  0)
_CLOSING_START    = time(15,  0)
_SESSION_END      = time(15, 30)

# Phase multipliers — derived from seller panel feedback
# Defaults — overridden by SessionBiasSettings passed to apply()
_DEFAULT_MULTIPLIERS = {
    MarketPhase.PRE_OPEN:       0.0,
    MarketPhase.OPENING:        0.7,
    MarketPhase.NORMAL:         1.0,
    MarketPhase.LATE_EXPANSION: 1.4,
    MarketPhase.CLOSING:        0.6,
}
_DEFAULT_MIN_RAW_CONFIDENCE = 0.35


class SessionBiasFilter:
    """
    Stateless helper — call apply() on any BuyerSignal before publishing.
    Mutates signal.session_multiplier and signal.final_confidence in place.
    Returns True if the signal passes the gate (should be published).
    """

    @staticmethod
    def current_phase() -> MarketPhase:
        """Derive the current market phase from wall-clock time (IST)."""
        now = datetime.now(IST).time()
        if now < _OPENING_START or now >= _SESSION_END:
            return MarketPhase.PRE_OPEN
        if now < _OPENING_END:
            return MarketPhase.OPENING
        if now < _LATE_EXP_START:
            return MarketPhase.NORMAL
        if now < _CLOSING_START:
            return MarketPhase.LATE_EXPANSION
        return MarketPhase.CLOSING

    @staticmethod
    def apply(signal: BuyerSignal, cfg: SessionBiasSettings = None) -> bool:
        """
        Compute and attach session_multiplier and final_confidence.
        Returns False if the signal should be suppressed.

        cfg: optional SessionBiasSettings — uses defaults if not provided.
        """
        min_conf = cfg.min_raw_confidence if cfg else _DEFAULT_MIN_RAW_CONFIDENCE
        if signal.raw_confidence < min_conf:
            return False

        phase = SessionBiasFilter.current_phase()

        # Build multiplier map from settings or defaults
        if cfg:
            # Settings stores phase values as strings (enum .value)
            multiplier = cfg.phase_multipliers.get(phase.value, 1.0)
        else:
            multiplier = _DEFAULT_MULTIPLIERS.get(phase, 1.0)

        signal.phase              = phase
        signal.session_multiplier = multiplier
        signal.final_confidence   = min(signal.raw_confidence * multiplier, 1.0)

        return multiplier > 0.0

    @staticmethod
    def multiplier_for(phase: MarketPhase, cfg: SessionBiasSettings = None) -> float:
        if cfg:
            return cfg.phase_multipliers.get(phase.value, 1.0)
        return _DEFAULT_MULTIPLIERS.get(phase, 1.0)
